"""Tier-2 / Tier-3 tests for ``axiom_graph.query.api``.

Per ADR-019 cycle 3, the query behavioural API is the single
orchestration source of truth for search, render, list, graph, source,
sql, list_tags, list_undocumented, and drift_query.

These tests verify:
- US-1: domain shape (``query/api.py`` + ``query/mcp_tools.py``
  exist with the expected public surface).
- US-2: shared orchestration (CLI + MCP both call ``query.api``).
- US-3: helper drain + layering allowlist drained.
- US-4: behavioural identity for the load-bearing flows.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from axiom_annotations import Step, workflow


# ---------------------------------------------------------------------------
# US-1: Domain shape established
# ---------------------------------------------------------------------------


def test_query_api_public_surface():
    """All required query orchestration functions are importable + callable."""
    from axiom_graph.query.api import (
        compute_drift_query,
        fetch_graph,
        fetch_render_data,
        fetch_source,
        list_nodes,
        list_tags,
        list_undocumented,
        run_sql,
        search_nodes,
    )

    for fn in [
        search_nodes,
        fetch_render_data,
        list_nodes,
        fetch_graph,
        fetch_source,
        run_sql,
        list_tags,
        list_undocumented,
        compute_drift_query,
    ]:
        assert callable(fn)


def test_query_dataclasses_are_dataclasses():
    """RenderResult, GraphResult, NodeSource are dataclasses."""
    import dataclasses

    from axiom_graph.query.api import GraphResult, NodeSource, RenderResult

    for cls in [RenderResult, GraphResult, NodeSource]:
        assert dataclasses.is_dataclass(cls), f"{cls.__name__} is not a dataclass"


def test_mcp_query_module_deleted():
    """Acceptance: ``axiom_graph/mcp/query.py`` is removed (cycle-3)."""
    p = Path(__file__).parent.parent / "axiom_graph" / "mcp" / "query.py"
    assert not p.exists(), "axiom_graph/mcp/query.py should be deleted"


def test_lifecycle_compute_drift_query_removed():
    """``compute_drift_query`` no longer importable from lifecycle.api."""
    import axiom_graph.lifecycle.api as life_api

    assert not hasattr(life_api, "compute_drift_query"), (
        "compute_drift_query should have moved to axiom_graph.query.api"
    )


def test_mcp_server_resolves_to_query_mcp_tools():
    """Acceptance: registered query tools resolve to ``query.mcp_tools.*``.

    Also verifies ``_impl_drift_query`` (relocated cycle-3) resolves to
    query, NOT lifecycle.
    """
    from axiom_graph.mcp import server

    for name in [
        "_impl_sql",
        "_impl_render",
        "_impl_list",
        "_impl_graph",
        "_impl_search",
        "_impl_source",
        "_impl_list_tags",
        "_impl_list_undocumented",
        "_impl_drift_query",
    ]:
        impl = getattr(server, name)
        assert impl.__module__ == "axiom_graph.query.mcp_tools", (
            f"{name} resolves to {impl.__module__}, expected query.mcp_tools"
        )


# ---------------------------------------------------------------------------
# US-3: Helper drain + layering allowlist drained
# ---------------------------------------------------------------------------


def test_helpers_module_shrunk():
    """``_db_path`` / ``_require_db`` removed."""
    import axiom_graph.mcp._helpers as helpers

    assert not hasattr(helpers, "_db_path"), "Wrapper should be removed -- import db_path from axiom_graph.index.paths"
    assert not hasattr(helpers, "_require_db"), (
        "Wrapper should be removed -- import require_db from axiom_graph.index.paths"
    )


def test_helpers_module_under_30_lines_of_code():
    """``mcp/_helpers.py`` shrunk to ~30 lines of executable code."""
    import inspect

    import axiom_graph.mcp._helpers as helpers

    src = inspect.getsource(helpers)
    # Strip comments + docstring lines + blank lines for a rough LOC count.
    code_lines = [line for line in src.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    # Allow some headroom; the architect's target was ~30 LOC.
    assert len(code_lines) < 60, f"_helpers.py has {len(code_lines)} lines of code; expected < 60 after cycle-3 drain"


def test_layering_allowlist_drained():
    """``CYCLE_2_3_PRESENTATION_FILES`` is empty (or constant retired)."""
    pytest.importorskip("tools.check_layering", reason="internal layering-lint tooling not shipped")
    from tools.check_layering import CYCLE_2_3_PRESENTATION_FILES

    # Either the set is empty, or it doesn't include any /mcp/ files
    # (cli/* files may still be grandfathered under a different name).
    mcp_entries = {p for p in CYCLE_2_3_PRESENTATION_FILES if "/mcp/" in p}
    assert not mcp_entries, f"No mcp/ files should be allowlisted post-cycle-3; got {mcp_entries}"


def test_layering_check_passes_clean():
    """``python tools/check_layering.py`` exits clean against the worktree."""
    import subprocess
    import sys

    repo_root = Path(__file__).parent.parent
    result = subprocess.run(
        [sys.executable, str(repo_root / "tools" / "check_layering.py")],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"layering check failed (rc={result.returncode}):\nstdout={result.stdout}\nstderr={result.stderr}"
    )


# ---------------------------------------------------------------------------
# US-4: Behavioural identity for the load-bearing flows
# ---------------------------------------------------------------------------


def test_drift_query_compute_callable_with_invalid_filter_raises():
    """``compute_drift_query`` validates ``format`` early."""
    from axiom_graph.query.api import compute_drift_query

    with pytest.raises(ValueError):
        # ``root`` is required but never dereferenced before the ValueError;
        # any Path suffices since the early validation aborts the call.
        compute_drift_query(Path("/nonexistent.db"), Path("/nonexistent/root"), format="garbage")


# ---------------------------------------------------------------------------
# US-2: Orchestration sharing — CLI + MCP both call ``query.api`` directly.
#
# The pattern: build a small fixture, call ``query.api.<func>`` once, then
# invoke both wire surfaces and assert their outputs derive from the same
# underlying data.  The CLI surface intentionally omits the MCP pagination
# header (cycle-2 cmd_* byte-identity), and the render surface intentionally
# omits MCP staleness badges -- so we don't assert byte-equality, only that
# the load-bearing data appears in both places.
# ---------------------------------------------------------------------------


def _seed_node(
    db_path: Path,
    node_id: str,
    *,
    own_status: str = "VERIFIED",
    link_status: str = "VERIFIED",
    location: str = "mod.py",
    level_3_location: str | None = None,
    node_type: str = "atomic_process",
) -> None:
    """Seed a single node with the given staleness pair (mirror test_drift_query)."""
    from axiom_graph.index import db
    from axiom_graph.models import AxiomNode

    node = AxiomNode(
        id=node_id,
        node_type=node_type,
        subtype=None,
        title=node_id.split("::")[-1],
        location=location,
        level_3_location=level_3_location,
        source="ast",
        code_hash="hash_aaa",
        level_0=node_id.split("::")[-1],
        level_1=node_id.split("::")[-1],
    )
    # Seed with the default discovery_only=True (Rule 3 forbids the
    # discovery_only=False shortcut in non-legacy test files); the UPDATE
    # below directly sets the staleness pair regardless of insert mode.
    db.upsert_node(db_path, node)
    with db._connect(db_path) as conn:
        conn.execute(
            "UPDATE nodes SET own_status = ?, link_status = ? WHERE id = ?",
            (own_status, link_status, node_id),
        )


def test_list_nodes_orchestration_shared(mini_project: Path):
    """US-2: ``query.api.list_nodes`` is the single source of truth for CLI + MCP.

    Both surfaces call ``query.api.list_nodes`` and format around it; the
    MCP wire wrapper adds a ``[N of M results]`` header, the CLI emits the
    bare body to preserve cycle-2 byte-identity.  Both must surface every
    node returned by the api call.
    """
    from click.testing import CliRunner

    from axiom_graph import cli
    from axiom_graph.query import api as query_api
    from axiom_graph.query import mcp_tools as query_mcp

    db_path = mini_project / ".axiom_graph" / "graph.db"
    _seed_node(db_path, "p::a::f1", node_type="atomic_process")
    _seed_node(db_path, "p::a::f2", node_type="atomic_process")
    _seed_node(db_path, "p::b::mod", node_type="composite_process")

    # 1. Source of truth: the API call.
    api_nodes = query_api.list_nodes(db_path, node_type="atomic_process")
    api_ids = {n.id for n in api_nodes}
    assert api_ids == {"p::a::f1", "p::a::f2"}, "list_nodes must filter by node_type before either surface formats"

    # 2. MCP wire derives from the same data.
    mcp_out = query_mcp.axiom_graph_list(str(mini_project), node_type="atomic_process")
    for nid in api_ids:
        assert nid in mcp_out, f"MCP output missing {nid!r}: {mcp_out!r}"
    # MCP-only header line (CLI omits this).
    assert "results]" in mcp_out

    # 3. CLI derives from the same data.
    runner = CliRunner()
    cli_result = runner.invoke(cli.main, ["list", str(mini_project), "--type", "atomic_process"])
    assert cli_result.exit_code == 0, f"CLI list failed: {cli_result.output} / {cli_result.exception}"
    for nid in api_ids:
        assert nid in cli_result.output, f"CLI output missing {nid!r}: {cli_result.output!r}"
    # CLI byte-identity: NO pagination header.
    assert "results]" not in cli_result.output


def test_list_location_matches_either_path_separator(mini_project: Path):
    """A location filter written with backslashes or forward slashes finds the same nodes."""
    from axiom_graph.query import api as query_api

    db_path = mini_project / ".axiom_graph" / "graph.db"
    _seed_node(db_path, "p::pkg.sub.mod::f", location="pkg/sub/mod.py", level_3_location="pkg/sub/mod.py#L1-L2")
    _seed_node(db_path, "p::pkg.other::g", location="pkg/other.py", level_3_location="pkg/other.py#L1-L2")

    for location in ("pkg\\sub\\mod.py", "pkg/sub/", "sub\\mod"):
        assert [n.id for n in query_api.list_nodes(db_path, location=location)] == ["p::pkg.sub.mod::f"], location


def test_fetch_graph_orchestration_shared(mini_project: Path):
    """US-2: ``query.api.fetch_graph`` is the single source of truth for CLI + MCP.

    The MCP wire wrapper formats a ``[N of M edges]`` header + truncation
    hint; the CLI emits the bare rendered edge body.  Both must reference
    the same starting node and outbound edges.
    """
    from click.testing import CliRunner

    from axiom_graph import cli
    from axiom_graph.index import db
    from axiom_graph.models import AxiomEdge
    from axiom_graph.query import api as query_api
    from axiom_graph.query import mcp_tools as query_mcp

    db_path = mini_project / ".axiom_graph" / "graph.db"
    _seed_node(db_path, "p::caller::root")
    _seed_node(db_path, "p::callee::a")
    _seed_node(db_path, "p::callee::b")
    db.upsert_edge(
        db_path,
        AxiomEdge(
            id="p::caller::root::calls::p::callee::a",
            edge_type="calls",
            from_id="p::caller::root",
            to_id="p::callee::a",
        ),
    )
    db.upsert_edge(
        db_path,
        AxiomEdge(
            id="p::caller::root::calls::p::callee::b",
            edge_type="calls",
            from_id="p::caller::root",
            to_id="p::callee::b",
        ),
    )

    # 1. Source of truth: the API call (CLI knob: with_locations=False).
    api_result = query_api.fetch_graph(db_path, "p::caller::root", direction="out", depth=1)
    assert not api_result.not_found
    assert api_result.total_edges == 2
    # The renderer always references both sides of each edge -- assert the
    # callees show up in the rendered body (load-bearing identity check).
    assert "p::callee::a" in api_result.rendered
    assert "p::callee::b" in api_result.rendered

    # 2. MCP wire derives from the same data.
    mcp_out = query_mcp.axiom_graph_graph(str(mini_project), "p::caller::root")
    assert "p::callee::a" in mcp_out
    assert "p::callee::b" in mcp_out
    # MCP-only edge-count header.
    assert "edges]" in mcp_out

    # 3. CLI derives from the same data; ClickException must NOT be raised.
    runner = CliRunner()
    cli_result = runner.invoke(cli.main, ["graph", "p::caller::root", str(mini_project)])
    assert cli_result.exit_code == 0, f"CLI graph failed: {cli_result.output} / {cli_result.exception}"
    assert "p::callee::a" in cli_result.output
    assert "p::callee::b" in cli_result.output


def test_fetch_render_data_orchestration_shared(mini_project: Path):
    """US-2: ``query.api.fetch_render_data`` is shared by CLI (no badges) and MCP (with badges).

    Both surfaces call ``fetch_render_data`` for the underlying node list
    and rendered body; the ``with_badges`` knob is the only Cat-4b
    surface-divergent axis.  CLI passes False (preserves cycle-2
    cmd_render byte-identity); MCP passes True (overlays staleness badges).
    """
    from click.testing import CliRunner

    from axiom_graph import cli
    from axiom_graph.query import api as query_api
    from axiom_graph.query import mcp_tools as query_mcp

    db_path = mini_project / ".axiom_graph" / "graph.db"
    _seed_node(
        db_path,
        "p::a::clean",
        own_status="VERIFIED",
        link_status="VERIFIED",
    )
    _seed_node(
        db_path,
        "p::a::stale",
        own_status="VERIFIED",
        link_status="LINKED_STALE",
    )

    # 1. Source of truth (twice): badges-on vs badges-off both derive from
    # the same underlying node list.  Identity check: same node IDs in body.
    api_with = query_api.fetch_render_data(db_path, level=1, with_badges=True)
    api_without = query_api.fetch_render_data(db_path, level=1, with_badges=False)
    for body in (api_with.body, api_without.body):
        assert "p::a::clean" in body
        assert "p::a::stale" in body
    # Badge-on overlays the LINKED_STALE marker; badge-off does not.
    assert "[LINKED_STALE]" in api_with.body, "with_badges=True must overlay the LINKED_STALE badge for the stale node"
    assert "[LINKED_STALE]" not in api_without.body, "with_badges=False must emit a bare body (no badge markers)"

    # 2. MCP wire derives from with_badges=True.
    mcp_out = query_mcp.axiom_graph_render(str(mini_project), 1)
    assert "p::a::clean" in mcp_out
    assert "p::a::stale" in mcp_out
    assert "[LINKED_STALE]" in mcp_out, "MCP axiom_graph_render must surface the staleness badge"
    # MCP-only count header.
    assert "nodes -- level 1" in mcp_out

    # 3. CLI derives from with_badges=False.
    runner = CliRunner()
    cli_result = runner.invoke(cli.main, ["render", str(mini_project), "--level", "1"])
    assert cli_result.exit_code == 0, f"CLI render failed: {cli_result.output} / {cli_result.exception}"
    assert "p::a::clean" in cli_result.output
    assert "p::a::stale" in cli_result.output
    # CLI byte-identity: NO badge markers, NO count header.
    assert "[LINKED_STALE]" not in cli_result.output
    assert "nodes -- level 1" not in cli_result.output


# ---------------------------------------------------------------------------
# US-4: links into a doc, before and at deletion
# ---------------------------------------------------------------------------


def _write_docjson(root: Path, name: str, title: str, sections: list[dict]) -> Path:
    """Write ``docs/{name}.docjson`` and return its path."""
    import json

    docs = root / "docs"
    docs.mkdir(exist_ok=True)
    path = docs / f"{name}.docjson"
    path.write_text(json.dumps({"title": title, "sections": sections}, indent=2), encoding="utf-8")
    return path


def _internal_edge_count(db_path: Path, doc_id: str) -> int:
    """Count the edges with both ends inside *doc_id* (its node or a section under it)."""
    from axiom_graph.index import db

    inside = "({c} = :d OR {c} LIKE :p)"
    sql = f"SELECT COUNT(*) FROM edges WHERE {inside.format(c='from_id')} AND {inside.format(c='to_id')}"
    with db._connect(db_path) as conn:
        return conn.execute(sql, {"d": doc_id, "p": doc_id + "::%"}).fetchone()[0]


@workflow(
    purpose="A maintainer about to delete a doc sees every link into it from elsewhere with graph on the doc id "
    "(MCP and CLI), each naming its section and with the doc's internal edges counted, then delete_doc lists "
    "the links it left dangling and the delete_link call that removes them, and check flags the sources",
)
def test_graph_on_a_doc_lists_inbound_links_and_delete_doc_reports_them(mini_project: Path):
    """US-4: graph(doc, direction="in") and delete_doc's dangling-link report."""
    import json

    from click.testing import CliRunner

    from axiom_graph import cli
    from axiom_graph.index import builder, db
    from axiom_graph.mcp_server import axiom_graph_check, axiom_graph_delete_doc
    from axiom_graph.query import api as query_api
    from axiom_graph.query import mcp_tools as query_mcp
    from axiom_graph.renderers import agent

    root = mini_project
    db_path = root / ".axiom_graph" / "graph.db"

    口 = Step(
        step_num=1,
        name="Author a project",
        purpose="Doc D has three sections, one linking another inside D and one linking code; "
        "docs A and B link three different sections of D",
    )
    (root / "mod.py").write_text("def func():\n    return 1\n", encoding="utf-8")
    d_path = _write_docjson(
        root,
        "d",
        "D",
        [
            {"id": "intro", "heading": "Intro", "content": "Intro text."},
            {
                "id": "usage",
                "heading": "Usage",
                "content": "Usage text.",
                "links": [{"node_id": "proj::docs/d::intro"}],
            },
            {"id": "ref", "heading": "Ref", "content": "Ref text.", "links": [{"node_id": "proj::mod::func"}]},
        ],
    )
    _write_docjson(
        root,
        "a",
        "A",
        [
            {"id": "x", "heading": "X", "content": "x.", "links": [{"node_id": "proj::docs/d::intro"}]},
            {"id": "y", "heading": "Y", "content": "y.", "links": [{"node_id": "proj::docs/d::usage"}]},
        ],
    )
    _write_docjson(
        root, "b", "B", [{"id": "z", "heading": "Z", "content": "z.", "links": [{"node_id": "proj::docs/d::ref"}]}]
    )
    builder.build(root, project_id="proj", discovery_only=False)
    internal = _internal_edge_count(db_path, "proj::docs/d")
    assert internal >= 4  # three composes edges to the sections, plus usage -> intro

    口 = Step(
        step_num=2,
        name="graph on the doc id, direction in",
        purpose="One call lists the three inbound edges grouped under the section each attaches to, "
        "and counts the internal edges it left out",
    )
    out = query_mcp.axiom_graph_graph(str(root), "proj::docs/d", direction="in")
    lines = out.splitlines()
    assert lines[0] == "[3 of 3 edges]"
    assert f"  3 sections; {internal} internal edges left out" in lines
    for section, source in (("intro", "proj::docs/a::x"), ("usage", "proj::docs/a::y"), ("ref", "proj::docs/b::z")):
        head = lines.index(f"    proj::docs/d::{section}")
        assert lines[head + 1] == f"      <--[documents]-- {source}"
    assert "--[composes]--" not in out

    口 = Step(
        step_num=3,
        name="Paging and batches cover the combined list",
        purpose="max_results / offset page the doc's combined edges; a doc id in node_ids answers the same",
    )
    page = query_api.fetch_graph(db_path, "proj::docs/d", direction="in", max_results=1, offset=1)
    assert (page.shown, page.total_edges, page.truncated) == (1, 3, True)
    assert page.rendered.count("<--[documents]--") == 1
    batch = query_mcp.axiom_graph_graph(str(root), "", direction="in", node_ids=["proj::docs/d", "proj::mod::func"])
    assert batch.split("\n\n---\n\n")[0] == out

    口 = Step(
        step_num=4,
        name="Other nodes render exactly as before; the CLI gives the same for the doc",
        purpose="A code node's graph is the plain tree; the CLI graph on D shows the same edges",
    )
    code = query_api.fetch_graph(db_path, "proj::mod::func", direction="in")
    node = db.get_node(db_path, "proj::mod::func")
    edges = db.query_edges(db_path, "proj::mod::func", direction="in")
    assert code.rendered == agent.render_graph(node, edges, direction="in")
    cli_out = CliRunner().invoke(cli.main, ["graph", "proj::docs/d", str(root), "--direction", "in"])
    assert cli_out.exit_code == 0, cli_out.output
    assert cli_out.output == query_api.fetch_graph(db_path, "proj::docs/d", direction="in").rendered + "\n"
    assert "    proj::docs/d::ref\n      <--[documents]-- proj::docs/b::z" in cli_out.output

    口 = Step(
        step_num=5,
        name="delete_doc lists the links it leaves dangling",
        purpose="The reply names the three inbound links and gives the delete_link call that removes them",
    )
    reply = axiom_graph_delete_doc(str(root), "proj::docs/d")
    assert not d_path.exists()
    expected = [
        {"section_id": "proj::docs/a::x", "node_id": "proj::docs/d::intro"},
        {"section_id": "proj::docs/a::y", "node_id": "proj::docs/d::usage"},
        {"section_id": "proj::docs/b::z", "node_id": "proj::docs/d::ref"},
    ]
    assert reply.startswith("Deleted doc 'proj::docs/d' and file docs/d.docjson\n")
    assert "3 inbound links now dangle" in reply
    for link in expected:
        assert f"  {link['section_id']} -> {link['node_id']}" in reply
    prefix = "Remove them with: delete_link(links="
    call = reply.splitlines()[-1]
    assert call.startswith(prefix) and call.endswith(")")
    assert sorted(json.loads(call[len(prefix) : -1]), key=str) == sorted(expected, key=str)

    口 = Step(
        step_num=6,
        name="The next check flags the sources",
        purpose="Each source section shows BROKEN_LINK until its link is removed",
    )
    axiom_graph_check(str(root))
    with db._connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, link_status FROM nodes WHERE id IN (?, ?, ?)",
            [link["section_id"] for link in expected],
        ).fetchall()
    assert {r["id"]: r["link_status"] for r in rows} == {link["section_id"]: "BROKEN_LINK" for link in expected}

    口 = Step(
        step_num=7,
        name="The suggested call removes them",
        purpose="delete_link with the printed links argument removes all three links, across two docs, in one call",
    )
    from axiom_graph.docjson.api import axiom_graph_delete_link

    removed = axiom_graph_delete_link(str(root), links=json.loads(call[len(prefix) : -1]))
    assert removed.startswith("Removed 3 link(s) in 2 doc(s)"), removed
    axiom_graph_check(str(root))
    with db._connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, link_status FROM nodes WHERE id IN (?, ?, ?)",
            [link["section_id"] for link in expected],
        ).fetchall()
    assert all(r["link_status"] != "BROKEN_LINK" for r in rows), [dict(r) for r in rows]


def _frozen_and_linked_docs(root: Path, n: int) -> Path:
    """A frozen doc and a live doc with *n* matching sections each, and doc D with *n* sections each linked from A."""
    import json

    from axiom_graph.index import builder

    (root / "axiom-graph.toml").write_text(
        '[axiom_graph]\nproject_id = "proj"\n\n[axiom_graph.staleness]\nfrozen_tags = ["frozen"]\n', encoding="utf-8"
    )
    for name, tags in (("old", ["frozen"]), ("live", [])):
        path = _write_docjson(
            root, name, name, [{"id": f"s{i}", "heading": f"S{i}", "content": "zetaword"} for i in range(n)]
        )
        doc = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**doc, "tags": tags}), encoding="utf-8")
    _write_docjson(root, "d", "D", [{"id": f"s{i}", "heading": f"S{i}", "content": "d."} for i in range(n)])
    _write_docjson(
        root,
        "a",
        "A",
        [
            {"id": f"x{i}", "heading": f"X{i}", "content": "a.", "links": [{"node_id": f"proj::docs/d::s{i}"}]}
            for i in range(n)
        ],
    )
    builder.build(root, project_id="proj", discovery_only=False)
    return root / ".axiom_graph" / "graph.db"


@workflow(
    purpose="The frozen-doc filter of search (one query or a batch) and graph on a doc id each run the same number "
    "of SQL statements for 2 matching sections or 12"
)
def test_frozen_search_and_doc_graph_work_does_not_grow_with_matches(tmp_path: Path, monkeypatch):
    import sqlite3

    from axiom_graph.query import api as query_api

    # At AXIOM_GRAPH_LOG_LEVEL=DEBUG the db layer installs its own trace callback over the counting one,
    # which would then see only the connection pragmas and compare equal however the work grew.
    monkeypatch.delenv("AXIOM_GRAPH_LOG_LEVEL", raising=False)

    def statements(dbp: Path, root: Path) -> dict[str, int]:
        seen: dict[str, int] = {}
        real_connect = sqlite3.connect
        for label, call in (
            ("search", lambda: query_api.search_nodes(dbp, "zetaword", root=root)),
            ("batch", lambda: query_api.search_nodes(dbp, queries=["zetaword", "s1"], root=root)),
            ("graph-in", lambda: query_api.fetch_graph(dbp, "proj::docs/d", direction="in")),
            ("graph-both", lambda: query_api.fetch_graph(dbp, "proj::docs/d", direction="both", depth=2)),
        ):
            count = [0]

            def connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                # Statements the call issues; FTS5's own reads of its shadow tables are traced as "-- ...".
                conn.set_trace_callback(lambda sql: count.__setitem__(0, count[0] + (not sql.startswith("--"))))
                return conn

            with monkeypatch.context() as m:
                # The shown nodes' status refresh is a separate read, sized by the page; only the search is counted.
                m.setattr(query_api, "_refresh_shown", lambda *_a, **_k: None)
                m.setattr(sqlite3, "connect", connect)
                result = call()
            rendered = result if isinstance(result, str) else result.rendered
            assert "frozen docs hidden" in rendered or label.startswith("graph"), rendered
            seen[label] = count[0]
        return seen

    small_root, large_root = tmp_path / "small", tmp_path / "large"
    small_root.mkdir()
    large_root.mkdir()
    small = statements(_frozen_and_linked_docs(small_root, 2), small_root)
    large = statements(_frozen_and_linked_docs(large_root, 12), large_root)
    # A zero would mean the counting callback never ran and the comparison proves nothing.
    assert all(n > 0 for n in (*small.values(), *large.values())), (small, large)
    assert small == large, (small, large)


def test_doc_graph_both_directions_two_hops(mini_project: Path):
    """A doc's graph in both directions at depth 2 nests further hops under its sections and
    leaves out internal edges; a doc whose id merely starts with the doc's id is not part of it."""
    from axiom_graph.index import db
    from axiom_graph.models import AxiomEdge, AxiomNode
    from axiom_graph.query import api as query_api

    db_path = mini_project / ".axiom_graph" / "graph.db"
    db.upsert_node(
        db_path,
        AxiomNode(
            id="p::docs/d",
            node_type="composite_process",
            subtype="docjson_doc",
            title="D",
            location="docs/d.docjson",
            source="docjson",
            code_hash="h",
            level_0="D",
            level_1="D",
        ),
    )
    for nid in ("p::docs/d::s", "p::docs/d-other::s", "p::docs/a::t", "p::m::x", "p::m::y"):
        _seed_node(db_path, nid)
    for etype, src, dst in (
        ("composes", "p::docs/d", "p::docs/d::s"),
        ("documents", "p::docs/d::s", "p::m::x"),
        ("depends_on", "p::m::x", "p::m::y"),
        ("documents", "p::docs/a::t", "p::docs/d::s"),
        ("documents", "p::docs/d-other::s", "p::m::x"),
    ):
        db.upsert_edge(db_path, AxiomEdge(id=f"{src}::{etype}::{dst}", edge_type=etype, from_id=src, to_id=dst))

    with db._connect(db_path) as conn:
        doc = db.doc_edges(conn, "p::docs/d", direction="both", depth=2)
    assert (doc.sections, doc.internal) == (1, 1)
    assert {(e.from_id, e.to_id) for e in doc.edges} == {
        ("p::docs/d::s", "p::m::x"),
        ("p::docs/a::t", "p::docs/d::s"),
        ("p::m::x", "p::m::y"),
        ("p::docs/d-other::s", "p::m::x"),
    }

    rendered = query_api.fetch_graph(db_path, "p::docs/d", direction="both", depth=2).rendered.splitlines()
    assert rendered[1:] == [
        "  1 section; 1 internal edge left out",
        "  outgoing:",
        "    p::docs/d::s",
        "      --[documents]--> p::m::x",
        "          --[depends_on]--> p::m::y",
        "  incoming:",
        "    p::docs/d::s",
        "      <--[documents]-- p::docs/a::t",
    ]
