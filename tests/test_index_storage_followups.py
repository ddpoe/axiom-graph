"""Checkpoint readers before an upgrade, the check path's compact notice, rename SHAs and the storage commands' connections."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from axiom_annotations import workflow
from click.testing import CliRunner

from axiom_graph.cli import main
from axiom_graph.db import history, migrations, storage
from axiom_graph.index import db
from axiom_graph.lifecycle import api
from axiom_graph.lifecycle.mcp_tools import axiom_graph_check
from tests.test_schema_v6_storage import _git_repo, _v5_project


def _counting_connections(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    opened = [0]
    real_connect = sqlite3.connect

    def counting_connect(*args, **kwargs):
        opened[0] += 1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    return opened


def _history_row(conn: sqlite3.Connection, node_id: str, ts: str, sha: str | None) -> None:
    conn.execute(
        "INSERT INTO node_history (node_id, scanned_at, change_type, git_sha, meta, preserved) "
        "VALUES (?, ?, 'CONTENT_ONLY', ?, NULL, 0)",
        (node_id, ts, sha),
    )


def _ts(day: int) -> str:
    return f"2026-04-{day:02d}T10:00:00.000000+00:00"


def test_latest_git_shas_take_a_newer_checkpoint_inside_the_node_lifetime(tmp_path: Path) -> None:
    """A checkpoint newer than a node's last SHA row gives its SHA; a node created after it, or one with a newer row, does not."""
    db_path = tmp_path / "graph.db"
    db.init_db(db_path)
    with db._connect(db_path) as conn:
        _history_row(conn, "p::m::old", _ts(1), "a" * 40)
        _history_row(conn, "p::m::newer_row", _ts(1), "b" * 40)
        _history_row(conn, "p::m::newer_row", _ts(5), "c" * 40)
        _history_row(conn, "p::m::born_after", _ts(4), "d" * 40)
        _history_row(conn, "p::m::no_sha", _ts(1), None)
        history.insert_checkpoint_conn(conn, "e" * 40, created_at=_ts(2))
        history.insert_checkpoint_conn(conn, "f" * 40, created_at=_ts(3))
        history.insert_checkpoint_conn(conn, None, created_at=_ts(3) + "x")  # no SHA: never the answer
        shas = history.latest_git_shas_conn(conn, ["p::m::old", "p::m::newer_row", "p::m::born_after", "p::m::no_sha"])
    assert shas == {
        "p::m::old": "f" * 40,
        "p::m::newer_row": "c" * 40,
        "p::m::born_after": "d" * 40,
        "p::m::no_sha": "f" * 40,
    }


@workflow(
    purpose="Before the first build or check after an upgrade, report (since-sha and default), history and the "
    "reference points read a v5 index as having no checkpoints, and history checkpoint upgrades it first"
)
def test_checkpoint_readers_and_history_checkpoint_on_a_v5_index(tmp_path: Path) -> None:
    db_path, first, second, node_ids = _v5_project(tmp_path)

    by_sha = api.compute_report(db_path, project_root=tmp_path, since_sha=second)
    assert by_sha.resolution.resolved
    default = api.compute_report(db_path, project_root=tmp_path)
    assert default.resolution.source != db.SOURCE_DEFAULT_CHECKPOINT
    assert api.fetch_history(db_path, node_ids[0]).total > 0
    assert all(r.type == "build" for r in api.list_reference_points(db_path))

    result = CliRunner().invoke(main, ["history", "checkpoint", str(tmp_path), "-m", "after upgrade"])
    assert result.exit_code == 0, result.output
    with db._connect(db_path) as conn:
        assert migrations.get_user_version(conn) == 6
        rows = [tuple(r) for r in conn.execute("SELECT git_sha, message FROM checkpoints ORDER BY id")]
    assert len(rows) == 7 and rows[-1] == (second, "after upgrade")


@workflow(
    purpose="When check is the first command after an upgrade and the post-upgrade VACUUM is skipped, the CLI and "
    "MCP check output name axiom-graph db compact --apply, as build does"
)
def test_check_triggered_upgrade_shows_the_compact_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage, "_free_disk_bytes", lambda _directory: 0)
    cli_root, mcp_root = tmp_path / "cli", tmp_path / "mcp"
    for root in (cli_root, mcp_root):
        root.mkdir()
        _v5_project(root)

    result = CliRunner().invoke(main, ["check", str(cli_root)])
    assert result.exit_code == 0, result.output
    assert "axiom-graph db compact --apply" in result.output
    assert "not enough free disk" in result.output

    text = axiom_graph_check(str(mcp_root))
    assert "axiom-graph db compact --apply" in text
    for root in (cli_root, mcp_root):
        with db._connect(root / ".axiom_graph" / "graph.db") as conn:
            assert migrations.get_user_version(conn) == 6

    again = CliRunner().invoke(main, ["check", str(cli_root)])
    assert "db compact" not in again.output, "the notice comes with the upgrade only"


def _built(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git_repo(root)
    db_path = root / ".axiom_graph" / "graph.db"
    api.build_index(db_path, root)
    return db_path


@workflow(purpose="db compact opens one connection for a dry run and two for --apply (the lock probe's own)")
def test_compact_opens_one_operation_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = _built(tmp_path / "proj")
    with monkeypatch.context() as m:
        opened = _counting_connections(m)
        dry = api.compact_db(db_path)
    assert not dry.applied and opened[0] == 1
    with monkeypatch.context() as m:
        opened = _counting_connections(m)
        applied = api.compact_db(db_path, apply=True)
    assert applied.applied and applied.refused_reason is None
    assert opened[0] == 2


def test_compact_refuses_a_writer_that_locks_after_the_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A write lock taken between the probe and the optimize gives the refusal result, not a traceback."""
    db_path = _built(tmp_path / "proj")
    blockers: list[sqlite3.Connection] = []
    real_probe = api.db.write_lock_held

    def probe_then_lock(path):
        held = real_probe(path)
        blocker = db.open_connection(path)
        blocker.execute("BEGIN IMMEDIATE")
        blockers.append(blocker)
        return held

    monkeypatch.setattr(api.db, "write_lock_held", probe_then_lock)
    monkeypatch.setattr(storage, "VACUUM_BUSY_TIMEOUT_MS", 50)
    try:
        result = api.compact_db(db_path, apply=True)
    finally:
        for blocker in blockers:
            blocker.rollback()
            blocker.close()
    assert not result.applied
    assert result.refused_reason and "write transaction" in result.refused_reason
    assert result.fts_rows_after == result.fts_rows_before


@workflow(
    purpose="The viz commit picker reads the checkpoint and indexed SHAs on one connection and normalises each set "
    "once per request, whatever the commit count"
)
def test_recent_shas_opens_one_connection_and_builds_each_set_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from axiom_graph.viz import nodes as viz_nodes
    from axiom_graph.viz import server

    root = tmp_path / "proj"
    root.mkdir()
    first, second = _git_repo(root)
    db_path = root / ".axiom_graph" / "graph.db"
    api.build_index(db_path, root)
    api.record_checkpoint(db_path, first, message="cp")
    server._PROJECT_ROOT = root
    server._DB_PATH = db_path
    server._DFLOW_DB_PATH = None
    server._TEST_PATHS = []
    server._EXCLUDE_DIRS = []
    client = TestClient(server.app)

    lookups = [0]
    real_lookup = viz_nodes.db.sha_lookup

    def counting_lookup(stored):
        lookups[0] += 1
        return real_lookup(stored)

    with monkeypatch.context() as m:
        m.setattr(viz_nodes.db, "sha_lookup", counting_lookup)
        opened = _counting_connections(m)
        response = client.get("/api/history/recent-shas")
    assert response.status_code == 200
    entries = {e["sha"]: e for e in response.json()["shas"]}
    assert entries[first]["is_checkpoint"] and not entries[second]["is_checkpoint"]
    assert entries[second]["indexed"]
    assert opened[0] == 1
    assert lookups[0] == 2
