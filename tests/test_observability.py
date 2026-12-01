"""Tests for MCP server and build observability: structured logging,
subprocess timeouts, silent exception upgrades, phase timing and the tool
watchdog.
"""

from __future__ import annotations

import ast
import io
import logging
import os
import re
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from axiom_annotations import workflow


@pytest.fixture
def root_logging():
    """The root logger, its handlers and level put back after the test reconfigures it."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    yield root
    for handler in root.handlers[:]:
        if handler not in saved_handlers:
            root.removeHandler(handler)
            handler.close()
    for handler in saved_handlers:
        if handler not in root.handlers:
            root.addHandler(handler)
    root.setLevel(saved_level)


def _mcpserver_import_state(root: logging.Logger) -> None:
    """Leave root as constructing MCPServer at server import does: only its own handler, bare format."""
    from mcp.server.mcpserver.utilities.logging import configure_logging

    for handler in root.handlers[:]:
        root.removeHandler(handler)
    configure_logging("INFO")
    assert [h.formatter._fmt for h in root.handlers] == ["%(message)s"]


def _run_server(mod) -> None:
    with patch.object(mod, "mcp") as mock_mcp:
        mock_mcp.run = MagicMock()
        mod.run()
        mock_mcp.run.assert_called_once_with(transport="stdio")


class TestMCPServerLogging:
    """MCP server logging setup acts on the real root handlers MCPServer left behind."""

    @workflow(
        purpose="After the server module is imported, either run entry point puts the pid-carrying MCP format on the "
        "root's stderr handler and on the rotating log file, replacing MCPServer's bare handler, and a second "
        "setup adds no handlers"
    )
    def test_both_entry_points_put_the_mcp_format_on_the_real_stderr_and_file_handlers(
        self, root_logging, tmp_path, monkeypatch
    ):
        import axiom_graph.mcp.server as server_mod
        import axiom_graph.mcp_server as shim_mod
        from axiom_graph.mcp.log_setup import MCP_LOG_FORMAT

        log_file = tmp_path / "logs" / "mcp.log"
        monkeypatch.setenv("AXIOM_GRAPH_LOG_FILE", str(log_file))
        monkeypatch.delenv("AXIOM_GRAPH_LOG_LEVEL", raising=False)
        for mod in (server_mod, shim_mod):
            fake_stderr = io.StringIO()
            monkeypatch.setattr(sys, "stderr", fake_stderr)
            _mcpserver_import_state(root_logging)
            _run_server(mod)

            handlers = root_logging.handlers
            assert not [h for h in handlers if type(h).__name__ == "RichHandler"]
            assert [type(h) for h in handlers] == [logging.StreamHandler, logging.handlers.RotatingFileHandler]
            assert handlers[0].stream is fake_stderr
            assert {h.formatter._fmt for h in handlers} == {MCP_LOG_FORMAT}
            assert root_logging.level == logging.INFO

            logging.getLogger("axiom_graph.probe").info("probe from %s", mod.__name__)
            line = fake_stderr.getvalue().strip().splitlines()[-1]
            assert line.endswith(f" {os.getpid()} axiom_graph.probe INFO probe from {mod.__name__}")

        _run_server(shim_mod)
        assert len(root_logging.handlers) == 2, "a second setup replaces its own handlers"
        root_logging.handlers[1].flush()
        assert f" {os.getpid()} axiom_graph.probe INFO probe from" in log_file.read_text(encoding="utf-8")

    def test_the_log_level_env_var_sets_the_real_root_level(self, root_logging, monkeypatch):
        import axiom_graph.mcp.server as server_mod

        fake_stderr = io.StringIO()
        monkeypatch.setattr(sys, "stderr", fake_stderr)
        monkeypatch.delenv("AXIOM_GRAPH_LOG_FILE", raising=False)
        monkeypatch.setenv("AXIOM_GRAPH_LOG_LEVEL", "WARNING")
        _mcpserver_import_state(root_logging)
        _run_server(server_mod)

        assert root_logging.level == logging.WARNING
        logging.getLogger("axiom_graph.probe").info("quiet line")
        logging.getLogger("axiom_graph.probe").warning("loud line")
        assert "quiet line" not in fake_stderr.getvalue()
        assert "loud line" in fake_stderr.getvalue()


class TestToolTiming:
    """Layer 1: Tool function timing via _timed_tool decorator."""

    def test_timed_tool_emits_start_and_done(self):
        """Verify _timed_tool decorator emits start and done log lines."""
        from axiom_graph.mcp_server import _timed_tool

        logger = logging.getLogger("axiom_graph.mcp._helpers")

        @_timed_tool
        def fake_tool():
            return "ok"

        with patch.object(logger, "info") as mock_info:
            result = fake_tool()
            assert result == "ok"
            calls = [str(c) for c in mock_info.call_args_list]
            call_text = " ".join(calls)
            assert "start" in call_text
            assert "done" in call_text


class TestSubprocessTimeout:
    """Layer 2: Subprocess timeout handling."""

    def test_diff_subprocess_has_timeout(self):
        """Verify all subprocess.run calls in lifecycle/api.py have explicit timeout."""
        diff_path = Path(__file__).parent.parent / "axiom_graph" / "lifecycle" / "api.py"
        source = diff_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "run"
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "subprocess"
                ):
                    kwarg_names = [kw.arg for kw in node.keywords]
                    assert "timeout" in kwarg_names, f"subprocess.run at line {node.lineno} missing timeout"


class TestExceptionLogging:
    """Layer 3: Silent exception upgrades."""

    def test_git_utils_get_git_sha_logs_on_failure(self):
        """Verify get_git_sha logs instead of bare pass on exception."""
        from axiom_graph.index.git_utils import get_git_sha

        logger = logging.getLogger("axiom_graph.index.git_utils")
        with patch.object(logger, "debug") as mock_debug:
            result = get_git_sha(Path("/nonexistent/path/that/should/not/exist"))
            assert result is None
            assert mock_debug.call_count >= 1


class TestTimedToolWarning:
    """_timed_tool logs WARNING with exception message on error."""

    def test_timed_tool_error_uses_warning_level(self):
        """Verify _timed_tool source uses logger.warning (not logger.info) on exception."""
        helpers_path = Path(__file__).parent.parent / "axiom_graph" / "mcp" / "_helpers.py"
        source = helpers_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        # Find the _timed_tool function
        timed_tool_func = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_timed_tool":
                timed_tool_func = node
                break
        assert timed_tool_func is not None, "_timed_tool function not found"

        # Find all logger.warning and logger.info calls within _timed_tool
        warning_calls = []
        info_error_calls = []
        for node in ast.walk(timed_tool_func):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "logger":
                    if node.func.attr == "warning":
                        # Check if the format string contains "error"
                        if node.args and isinstance(node.args[0], ast.Constant):
                            if "error" in str(node.args[0].value):
                                warning_calls.append(node)
                    elif node.func.attr == "info":
                        if node.args and isinstance(node.args[0], ast.Constant):
                            if "error" in str(node.args[0].value):
                                info_error_calls.append(node)

        assert len(warning_calls) >= 1, "Expected at least one logger.warning call with 'error' in _timed_tool"
        assert len(info_error_calls) == 0, "Found logger.info with 'error' in _timed_tool -- should be logger.warning"

    def test_timed_tool_error_includes_exception_message(self):
        """Verify _timed_tool captures exception with 'as exc' and includes it in log."""
        helpers_path = Path(__file__).parent.parent / "axiom_graph" / "mcp" / "_helpers.py"
        source = helpers_path.read_text(encoding="utf-8")
        # The except clause should capture the exception and the log should reference it
        assert "except Exception as exc:" in source, "Expected 'except Exception as exc:' in _timed_tool"
        # The warning log should include the exception variable
        assert 'logger.warning("tool %s: error' in source, "Expected logger.warning with error format in _timed_tool"


class TestBatchInlineLoop:
    """Batch tools use inline loops with per-item error handling."""

    def test_axiom_graph_source_batch_partial_failure(self, tmp_path):
        """Verify axiom_graph_source batch mode returns per-item errors without aborting."""
        from axiom_graph.index import db as db_mod
        from axiom_graph.models import AxiomNode

        db_path = tmp_path / ".axiom_graph" / "graph.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db_mod.init_db(db_path)

        # Create a source file and a node pointing to it
        src = tmp_path / "mod.py"
        src.write_text("x = 1\n", encoding="utf-8")
        node = AxiomNode(
            id="test::mod",
            node_type="composite_process",
            title="mod",
            location="mod.py",
            source="ast",
            code_hash="abc123",
            level_0="mod",
            level_1="mod module",
            level_2="",
            level_3_location="mod.py",
        )
        db_mod.upsert_node(db_path, node)

        from axiom_graph.query.mcp_tools import axiom_graph_source

        result = axiom_graph_source(
            str(tmp_path),
            node_id="ignored",
            node_ids=["test::mod", "test::nonexistent"],
        )
        # Should contain both results separated by ---
        assert "---" in result
        # First should succeed, second should be an error
        parts = result.split("---")
        assert "x = 1" in parts[0]
        assert "ERROR" in parts[1]

    def test_axiom_graph_graph_batch_no_self_recursion_timing(self, tmp_path):
        """Verify batch axiom_graph_graph uses inline loop (no self-recursive calls to _timed_tool)."""
        # This test verifies the structural change by checking that batch
        # mode wraps each item in try/except (the ERROR output pattern)
        from axiom_graph.index import db as db_mod

        db_path = tmp_path / ".axiom_graph" / "graph.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db_mod.init_db(db_path)

        from axiom_graph.query.mcp_tools import axiom_graph_graph

        result = axiom_graph_graph(
            str(tmp_path),
            node_id="ignored",
            node_ids=["nonexistent_a", "nonexistent_b"],
        )
        # Both should produce ERROR, separated by ---
        parts = result.split("---")
        assert len(parts) == 2
        assert "ERROR" in parts[0]
        assert "ERROR" in parts[1]


class TestDirectionValidation:
    """axiom_graph_graph rejects invalid direction values."""

    def test_invalid_direction_returns_error(self):
        """Verify axiom_graph_graph source validates direction before DB access."""
        query_path = Path(__file__).parent.parent / "axiom_graph" / "query" / "mcp_tools.py"
        source = query_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        # Find the axiom_graph_graph function
        graph_func = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "axiom_graph_graph":
                graph_func = node
                break
        assert graph_func is not None, "axiom_graph_graph function not found"

        # Check that there's a direction validation check (comparing against valid_directions)
        source_text = ast.get_source_segment(source, graph_func)
        assert "valid_directions" in source_text, (
            "Expected direction validation using 'valid_directions' set in axiom_graph_graph"
        )
        assert '"out"' in source_text and '"in"' in source_text and '"both"' in source_text, (
            "Expected 'out', 'in', 'both' in direction validation"
        )


class TestHeaderFormat:
    """Response headers use consistent [N of M X] format."""

    def test_axiom_graph_graph_always_has_header(self):
        """Verify axiom_graph_graph source always emits a header (not only on truncation)."""
        query_path = Path(__file__).parent.parent / "axiom_graph" / "query" / "mcp_tools.py"
        source = query_path.read_text(encoding="utf-8")
        # The old code only had header inside "if truncated:" block
        # The new code has an unconditional header assignment
        # Check that the return always includes a header with "edges]"
        assert '"edges]"' in source or "edges]" in source, "Expected 'edges]' format string in axiom_graph_graph"
        # Verify the header is NOT only inside an if-truncated block
        # by checking there's a header variable assigned unconditionally
        tree = ast.parse(source)
        graph_func = None
        # The header is built by ``_format_graph``, which axiom_graph_graph calls
        # for every result, single or batch.
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_format_graph":
                graph_func = node
                break
        assert graph_func is not None
        func_source = ast.get_source_segment(source, graph_func)
        # Should have an unconditional header line that always includes "edges]"
        # The api returns shown/total_edges on a GraphResult dataclass and the
        # wire wrapper interpolates them; either literal form is acceptable.
        ok = (
            'f"[{shown} of {total_edges} edges]"' in func_source
            or 'f"[{result.shown} of {result.total_edges} edges]"' in func_source
        )
        assert ok, "Expected unconditional header with [N of M edges] format"

    def test_axiom_graph_sql_has_header(self):
        """Verify ``run_sql`` (api layer) emits [N of M rows] header."""
        api_path = Path(__file__).parent.parent / "axiom_graph" / "query" / "api.py"
        source = api_path.read_text(encoding="utf-8")
        assert "rows]" in source, "Expected 'rows]' format in query.api.run_sql"

    def test_axiom_graph_history_bracket_format(self):
        """Verify axiom_graph_history uses [N of M entries] not parenthesized format."""
        lc_path = Path(__file__).parent.parent / "axiom_graph" / "lifecycle" / "mcp_tools.py"
        source = lc_path.read_text(encoding="utf-8")
        assert "entries]" in source, "Expected 'entries]' format in axiom_graph_history"
        # Should NOT have the old parenthesized format
        assert "(showing" not in source, "Old '(showing N of M)' format should be replaced with bracket format"


class TestParamRenameCompat:
    """Parameter rename backward compatibility."""

    def test_axiom_graph_history_has_max_results_param(self):
        """Verify axiom_graph_history uses max_results (not limit) as primary parameter."""
        lc_path = Path(__file__).parent.parent / "axiom_graph" / "lifecycle" / "mcp_tools.py"
        source = lc_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        # Find axiom_graph_history function
        history_func = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "axiom_graph_history":
                history_func = node
                break
        assert history_func is not None, "axiom_graph_history function not found"

        # Check parameter names
        param_names = [arg.arg for arg in history_func.args.args]
        assert "max_results" in param_names, "Expected 'max_results' parameter in axiom_graph_history"

    def test_axiom_graph_history_keeps_limit_alias(self):
        """Verify axiom_graph_history still accepts 'limit' as a deprecated alias."""
        lc_path = Path(__file__).parent.parent / "axiom_graph" / "lifecycle" / "mcp_tools.py"
        source = lc_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        # Find axiom_graph_history function
        history_func = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "axiom_graph_history":
                history_func = node
                break
        assert history_func is not None

        param_names = [arg.arg for arg in history_func.args.args]
        assert "limit" in param_names, "Expected 'limit' parameter as deprecated alias in axiom_graph_history"

    def test_axiom_graph_sql_uses_max_results(self):
        """Verify axiom_graph_sql uses max_results (not max_rows) as primary parameter."""
        query_path = Path(__file__).parent.parent / "axiom_graph" / "query" / "mcp_tools.py"
        source = query_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        sql_func = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "axiom_graph_sql":
                sql_func = node
                break
        assert sql_func is not None

        param_names = [arg.arg for arg in sql_func.args.args]
        assert "max_results" in param_names, "Expected 'max_results' parameter in axiom_graph_sql"


def _build_phase_markers() -> tuple[list[str], list[str]]:
    """The major Step / AutoStep names of ``builder.build``: all of them, and the unconditional ones.

    An unconditional marker is a direct statement of the function body (not
    inside an ``if``, ``try`` or loop), so every build reaches it.
    """
    builder_path = Path(__file__).parent.parent / "axiom_graph" / "index" / "builder.py"
    tree = ast.parse(builder_path.read_text(encoding="utf-8"))
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "build")

    def marker_name(stmt: ast.AST) -> str | None:
        call = stmt.value if isinstance(stmt, ast.Assign) else None
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
            return None
        if call.func.id not in ("Step", "AutoStep"):
            return None
        kw = {k.arg: k.value for k in call.keywords}
        if not isinstance(kw.get("step_num"), ast.Constant) or not isinstance(kw["step_num"].value, int):
            return None  # minor (per-iteration) steps are not phases
        return kw["name"].value

    every = [name for stmt in ast.walk(func) if (name := marker_name(stmt))]
    direct = [name for stmt in func.body if (name := marker_name(stmt))]
    return every, direct


_BUILD_PHASE_LOGGER = "axiom_graph.phases.build"
_PHASE_LINE = re.compile(r"^build: (?P<phase>.+) (?P<what>start|done \(\d+\.\d{3}s\))$")


class TestBuildPhaseTiming:
    """Every build phase logs a start and a done line; the refresh logs a start line."""

    @workflow(
        purpose="A build and its staleness refresh log a start and a done line with a duration for every phase, "
        "named as the workflow's step markers name them, and the refresh logs a start line before its walk"
    )
    def test_build_logs_a_start_and_done_pair_per_phase(self, tmp_path, caplog):
        from axiom_graph.index.paths import db_path as _db_path
        from axiom_graph.lifecycle.api import build_index

        root = tmp_path / "proj"
        (root / "pkg").mkdir(parents=True)
        (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (root / "pkg" / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        db_path = _db_path(str(root))
        every, direct = _build_phase_markers()

        with caplog.at_level(logging.INFO, logger="axiom_graph"):
            build_index(db_path, root)
            # A renamed function sends the second build through the rename pools.
            (root / "pkg" / "mod.py").write_text("def g():\n    return 1\n", encoding="utf-8")
            build_index(db_path, root)

        lines = [r.getMessage() for r in caplog.records if r.name == _BUILD_PHASE_LOGGER]
        phase_lines = [m for line in lines if (m := _PHASE_LINE.match(line))]
        open_phase = None
        started: list[str] = []
        for m in phase_lines:
            if m["what"] == "start":
                assert open_phase is None, f"{m['phase']!r} started while {open_phase!r} was still open"
                open_phase = m["phase"]
                started.append(m["phase"])
            else:
                assert m["phase"] == open_phase, f"done line for {m['phase']!r}, open phase {open_phase!r}"
                open_phase = None
        assert open_phase is None, f"{open_phase!r} never logged its done line"

        assert set(direct) <= set(started), f"phases with no start line: {set(direct) - set(started)}"
        # The rename path ran too, so its conditional markers have phases of their own.
        assert {"Build scope-reduced lost/found pools", "Run matcher + apply renames"} <= set(started)
        assert set(started) <= set(every) | _UNMARKED_BUILD_PHASES

        refresh_lines = [r.getMessage() for r in caplog.records if r.name == "axiom_graph.index.refresh"]
        starts = [i for i, line in enumerate(refresh_lines) if line.startswith("staleness refresh: start")]
        assert len(starts) >= 2, "each build's refresh logs a start line"
        # The start line comes first: before the mode line and the done line.
        assert refresh_lines[0].startswith("staleness refresh: start")
        assert all(any(" done in " in line for line in refresh_lines[i + 1 :]) for i in starts)

    def test_every_build_step_marker_names_a_phase(self):
        """Each major marker of build is the start of a phase of the same name, so log and workflow view agree."""
        builder_path = Path(__file__).parent.parent / "axiom_graph" / "index" / "builder.py"
        source = builder_path.read_text(encoding="utf-8")
        begun = set(re.findall(r'phases\.begin\("([^"]+)"\)', source))
        every, _ = _build_phase_markers()
        assert set(every) <= begun, f"markers with no phase: {set(every) - begun}"
        assert begun - set(every) == _UNMARKED_BUILD_PHASES

    def test_a_failing_phase_logs_its_end_with_the_error(self, tmp_path, caplog, monkeypatch):
        """A phase the build leaves by raising logs a failed line naming the error, and the error propagates."""
        import pytest

        from axiom_graph.index import builder

        root = tmp_path / "proj"
        root.mkdir()
        (root / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")

        def boom(*args, **kwargs):
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(builder, "_purge_stale_entries", boom)
        with caplog.at_level(logging.INFO, logger="axiom_graph"), pytest.raises(RuntimeError, match="disk on fire"):
            builder.build(root)

        failed = [r for r in caplog.records if r.name == _BUILD_PHASE_LOGGER and " failed (" in r.getMessage()]
        assert len(failed) == 1
        assert failed[0].levelno == logging.WARNING
        assert re.fullmatch(
            r"build: Purge stale entries and prune vanished doc sections failed \(\d+\.\d{3}s\): "
            r"RuntimeError: disk on fire",
            failed[0].getMessage(),
        )


# Phases with no Step / AutoStep marker of their own, named for what they do.
_UNMARKED_BUILD_PHASES = {
    "Scan JS/TS files",
    "Report doc-id advisories",
    "Upsert edges",
    "Resolve link targets",
    "Baseline new tests",
    "Check doc stamps",
    "Reconcile documents edges",
    "Flag broken links",
}


class TestMCPLogFormat:
    """Both MCP entry points take one shared log format, which carries the pid."""

    def test_the_mcp_log_format_carries_the_pid(self):
        from axiom_graph.mcp.log_setup import MCP_LOG_FORMAT

        assert "%(process)d" in MCP_LOG_FORMAT
        record = logging.LogRecord("axiom_graph.x", logging.INFO, __file__, 1, "hello", None, None)
        assert f" {os.getpid()} " in f" {logging.Formatter(MCP_LOG_FORMAT).format(record)} "

    @workflow(
        purpose="A build run from the CLI at its default level prints no per-phase start or done lines on the "
        "terminal, shows them at DEBUG, and a build under the MCP logging setup writes them to its log"
    )
    def test_phase_lines_stay_off_the_cli_terminal_and_in_the_mcp_log(self, root_logging, tmp_path, monkeypatch):
        from click.testing import CliRunner

        import axiom_graph.mcp.server as server_mod
        from axiom_graph.cli import main as cli
        from axiom_graph.lifecycle.api import build_index
        from axiom_graph.index.paths import db_path as _db_path

        root = tmp_path / "proj"
        root.mkdir()
        (root / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        phase_start = re.compile(r"build: .+ start$", re.MULTILINE)

        terminal = {}
        for level in ("INFO", "DEBUG"):
            monkeypatch.setenv("AXIOM_GRAPH_LOG_LEVEL", level)
            for handler in root_logging.handlers[:]:  # a fresh process: the CLI's own handler, nothing else
                root_logging.removeHandler(handler)
            result = CliRunner().invoke(cli, ["build", str(root)])
            assert result.exit_code == 0, result.output
            terminal[level] = result.stderr
        assert "axiom_graph" in terminal["INFO"], "the CLI still logs at INFO"
        assert not phase_start.search(terminal["INFO"])
        assert phase_start.search(terminal["DEBUG"])

        fake_stderr = io.StringIO()
        monkeypatch.setattr(sys, "stderr", fake_stderr)
        monkeypatch.delenv("AXIOM_GRAPH_LOG_FILE", raising=False)
        monkeypatch.setenv("AXIOM_GRAPH_LOG_LEVEL", "INFO")
        _mcpserver_import_state(root_logging)
        _run_server(server_mod)
        (root / "mod.py").write_text("def g():\n    return 2\n", encoding="utf-8")
        build_index(_db_path(str(root)), root)
        assert phase_start.search(fake_stderr.getvalue())

    def test_the_cli_log_format_is_unchanged(self):
        cli_path = Path(__file__).parent.parent / "axiom_graph" / "cli" / "__init__.py"
        assert 'format="%(asctime)s %(name)s %(levelname)s %(message)s"' in cli_path.read_text(encoding="utf-8")


_WATCHDOG_LOGGER = "axiom_graph.mcp.watchdog"
# How long a blocked test tool waits for its release before giving up.  Only a
# broken watchdog ever reaches it; no assert depends on it.
_RELEASE_TIMEOUT = 30.0


class _ReleaseOnDump(logging.Handler):
    """Sets a tool's Event once the watchdog has finished that tool's stack dump."""

    def __init__(self, releases: dict):
        super().__init__(level=logging.INFO)
        self.releases = releases

    def emit(self, record):
        message = record.getMessage()
        for name, event in self.releases.items():
            if message.startswith(f"tool {name}: stack dump written"):
                event.set()


def _watchdog_warnings(caplog, name: str) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == _WATCHDOG_LOGGER
        and r.levelno == logging.WARNING
        and r.getMessage().startswith(f"tool {name}: still running")
    ]


def _blocking_tool(name: str, release):
    """A _timed_tool-wrapped function named *name* that blocks on *release*."""
    from axiom_graph.mcp._helpers import _timed_tool

    def _wait_for_release_from_the_watchdog():
        release.wait(_RELEASE_TIMEOUT)
        return name

    _wait_for_release_from_the_watchdog.__name__ = name
    return _timed_tool(_wait_for_release_from_the_watchdog)


class TestToolWatchdog:
    """A tool call stuck past the watchdog threshold logs a warning and a stack dump."""

    @workflow(
        purpose="A tool call blocked past a shortened watchdog threshold logs one warning naming the tool, "
        "the elapsed time and the pid, and dumps every thread's stack, naming the blocking function, "
        "into the configured log file"
    )
    def test_a_blocked_tool_call_logs_one_warning_and_a_stack_dump_to_the_log_file(self, tmp_path, caplog, monkeypatch):
        import threading

        from axiom_graph.mcp.watchdog import thread_label

        log_file = tmp_path / "logs" / "mcp.log"
        log_file.parent.mkdir()
        monkeypatch.setenv("AXIOM_GRAPH_TOOL_WATCHDOG_SECONDS", "0.2")
        monkeypatch.setenv("AXIOM_GRAPH_LOG_FILE", str(log_file))
        release = threading.Event()
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        releaser = _ReleaseOnDump({"stuck_tool": release})
        root = logging.getLogger()
        watchdog_logger = logging.getLogger(_WATCHDOG_LOGGER)
        root.addHandler(file_handler)
        watchdog_logger.addHandler(releaser)
        try:
            with caplog.at_level(logging.INFO, logger=_WATCHDOG_LOGGER):
                assert _blocking_tool("stuck_tool", release)() == "stuck_tool"
        finally:
            watchdog_logger.removeHandler(releaser)
            root.removeHandler(file_handler)
            file_handler.close()

        assert release.is_set(), "the watchdog never dumped the stuck call"
        warnings = _watchdog_warnings(caplog, "stuck_tool")
        assert len(warnings) == 1
        thread = thread_label(threading.get_ident())
        assert re.fullmatch(
            rf"tool stuck_tool: still running after \d+\.\ds \(pid {os.getpid()}, thread {thread}\); "
            r"dumping all thread stacks to .*mcp\.log",
            warnings[0].getMessage(),
        )
        text = log_file.read_text(encoding="utf-8", errors="replace")
        # The warning names the stuck thread as the dump heads it.
        assert re.search(rf"^(Current t|T)hread {thread} ", text, re.MULTILINE)
        assert "tool stuck_tool: still running after" in text
        assert "_wait_for_release_from_the_watchdog" in text
        assert "most recent call first" in text
        assert text.index("still running after") < text.index("_wait_for_release_from_the_watchdog")

    def test_without_a_log_file_the_dump_goes_to_stderr_not_stdout(self, capfd, caplog, monkeypatch):
        import threading

        monkeypatch.setenv("AXIOM_GRAPH_TOOL_WATCHDOG_SECONDS", "0.2")
        monkeypatch.delenv("AXIOM_GRAPH_LOG_FILE", raising=False)
        release = threading.Event()
        releaser = _ReleaseOnDump({"stderr_tool": release})
        watchdog_logger = logging.getLogger(_WATCHDOG_LOGGER)
        watchdog_logger.addHandler(releaser)
        try:
            with caplog.at_level(logging.INFO, logger=_WATCHDOG_LOGGER):
                _blocking_tool("stderr_tool", release)()
        finally:
            watchdog_logger.removeHandler(releaser)

        out, err = capfd.readouterr()
        assert release.is_set()
        assert len(_watchdog_warnings(caplog, "stderr_tool")) == 1
        assert "_wait_for_release_from_the_watchdog" in err
        assert "_wait_for_release_from_the_watchdog" not in out
        assert "most recent call first" not in out

    def test_a_fast_call_and_a_raising_call_leave_no_watch_and_no_warning(self, caplog, monkeypatch):
        import pytest

        from axiom_graph.mcp import watchdog
        from axiom_graph.mcp._helpers import _timed_tool

        monkeypatch.setenv("AXIOM_GRAPH_TOOL_WATCHDOG_SECONDS", "30")
        seen_inside: list[list[str]] = []

        @_timed_tool
        def quick_tool():
            seen_inside.append(watchdog.in_flight())
            return "ok"

        @_timed_tool
        def failing_tool():
            raise ValueError("nope")

        with caplog.at_level(logging.INFO, logger=_WATCHDOG_LOGGER):
            assert quick_tool() == "ok"
            with pytest.raises(ValueError):
                failing_tool()

        assert "quick_tool" in seen_inside[0], "the call is watched while it runs"
        assert not {"quick_tool", "failing_tool"} & set(watchdog.in_flight()), "the watch ends with the call"
        assert not [r for r in caplog.records if r.name == _WATCHDOG_LOGGER]

    def test_threshold_zero_disables_the_watchdog(self, caplog, monkeypatch):
        from axiom_graph.mcp import watchdog
        from axiom_graph.mcp._helpers import _timed_tool

        monkeypatch.setenv("AXIOM_GRAPH_TOOL_WATCHDOG_SECONDS", "0")
        seen_inside: list[list[str]] = []

        @_timed_tool
        def unwatched_tool():
            seen_inside.append(watchdog.in_flight())
            return "ok"

        assert unwatched_tool() == "ok"
        assert "unwatched_tool" not in seen_inside[0]
        assert watchdog.threshold_seconds() == 0.0
        monkeypatch.delenv("AXIOM_GRAPH_TOOL_WATCHDOG_SECONDS")
        assert watchdog.threshold_seconds() == 60.0

    def test_overlapping_calls_each_get_their_own_warning(self, caplog, monkeypatch):
        """Two calls blocked at once both fire: neither call's watch cancels the other's."""
        import threading

        monkeypatch.setenv("AXIOM_GRAPH_TOOL_WATCHDOG_SECONDS", "0.2")
        monkeypatch.delenv("AXIOM_GRAPH_LOG_FILE", raising=False)
        releases = {"first_tool": threading.Event(), "second_tool": threading.Event()}
        releaser = _ReleaseOnDump(releases)
        watchdog_logger = logging.getLogger(_WATCHDOG_LOGGER)
        watchdog_logger.addHandler(releaser)
        try:
            with caplog.at_level(logging.INFO, logger=_WATCHDOG_LOGGER):
                other = threading.Thread(target=_blocking_tool("first_tool", releases["first_tool"]))
                other.start()
                _blocking_tool("second_tool", releases["second_tool"])()
                other.join(_RELEASE_TIMEOUT)
        finally:
            watchdog_logger.removeHandler(releaser)

        assert all(e.is_set() for e in releases.values())
        assert len(_watchdog_warnings(caplog, "first_tool")) == 1
        assert len(_watchdog_warnings(caplog, "second_tool")) == 1


class TestDBLockTiming:
    """Layer 1/5: DB lock timing."""

    def test_connect_logs_slow_lock(self, tmp_path):
        """Verify _connect logs WARNING when lock acquisition is slow."""
        from axiom_graph.index import db as db_mod

        db_path = tmp_path / "test.db"
        db_mod.init_db(db_path)

        _logger = logging.getLogger("axiom_graph.index.db")
        real_connect = db_mod.sqlite3.connect
        call_count = [0]

        def slow_connect(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                # Simulate slow connect by manipulating monotonic
                pass
            return real_connect(*args, **kwargs)

        # Instead of patching monotonic, patch connect to add delay
        real_monotonic = time.monotonic

        mono_calls = [0]

        def fake_monotonic():
            mono_calls[0] += 1
            if mono_calls[0] % 2 == 1:
                return 0.0  # before connect
            return 0.2  # after connect: 200ms

        with (
            patch.object(db_mod.time, "monotonic", side_effect=fake_monotonic),
            patch.object(_logger, "warning") as mock_warn,
        ):
            with db_mod._connect(db_path) as conn:
                pass
            assert mock_warn.call_count >= 1
            warn_text = str(mock_warn.call_args)
            assert "slow" in warn_text.lower() or "connect" in warn_text.lower()
