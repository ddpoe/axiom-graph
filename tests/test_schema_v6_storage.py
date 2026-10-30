"""Schema v6: checkpoints move to their own table, dead tables go, and the file is compacted on upgrade."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from axiom_annotations import Step, workflow

from axiom_graph.db import migrations, storage
from axiom_graph.index import db
from axiom_graph.lifecycle.api import build_index
from tests.conftest import _git

PROJ_TOML = '[axiom_graph]\nproject_id = "proj"\n'


def _head(root: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()


def _git_repo(root: Path) -> tuple[str, str]:
    """Make *root* a git repo with two commits of a small module; return both SHAs."""
    _git(root, "init", "--template=")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "T")
    (root / "axiom-graph.toml").write_text(PROJ_TOML, encoding="utf-8")
    funcs = "".join(f"def f{i}():\n    return {i}\n\n\n" for i in range(6))
    (root / "mod.py").write_text(funcs, encoding="utf-8")
    _git(root, "add", "axiom-graph.toml", "mod.py")
    _git(root, "commit", "-m", "one")
    first = _head(root)
    (root / "notes.txt").write_text("two\n", encoding="utf-8")
    _git(root, "add", "notes.txt")
    _git(root, "commit", "-m", "two")
    return first, _head(root)


def _seed_checkpoint(conn: sqlite3.Connection, node_ids: list[str], start: str, sha: str | None, message: str | None):
    """Write one legacy checkpoint: a CHECKPOINT row per node, a millisecond apart."""
    meta = json.dumps({"message": message}) if message else None
    conn.executemany(
        "INSERT INTO node_history (node_id, scanned_at, change_type, git_sha, meta, preserved) "
        "VALUES (?, ?, 'CHECKPOINT', ?, ?, 1)",
        [(nid, f"{start}.{i:03d}000+00:00", sha, meta) for i, nid in enumerate(node_ids)],
    )


def _make_v5_state(conn: sqlite3.Connection) -> None:
    """Put an index back on the v5 shape: no checkpoints table, user_version 5."""
    conn.execute("DROP TABLE IF EXISTS checkpoints")
    conn.execute("PRAGMA user_version = 5")


def _seed_dead_tables(conn: sqlite3.Connection) -> None:
    """Leave the retired semantic-search tables behind, the vec0 one without its module."""
    conn.execute("CREATE TABLE embedding_hashes (node_id TEXT PRIMARY KEY, hash TEXT)")
    conn.executemany("INSERT INTO embedding_hashes VALUES (?, ?)", [(f"n{i}", "x" * 400) for i in range(3000)])
    conn.execute("CREATE TABLE vec_embeddings_chunks (chunk_id INTEGER PRIMARY KEY, vectors BLOB)")
    conn.execute("CREATE TABLE vec_embeddings_rowids (rowid INTEGER PRIMARY KEY, id TEXT)")
    conn.executemany("INSERT INTO vec_embeddings_chunks (vectors) VALUES (?)", [(b"\0" * 512,) for _ in range(200)])
    conn.execute("PRAGMA writable_schema = ON")
    conn.execute(
        "INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql) VALUES ('table', 'vec_embeddings', "
        "'vec_embeddings', 0, 'CREATE VIRTUAL TABLE vec_embeddings USING vec0(embedding float[4])')"
    )
    conn.execute("PRAGMA writable_schema = OFF")


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _v5_project(root: Path) -> tuple[Path, str, str, list[str]]:
    """Build a git project, then rewind its index to v5 with legacy checkpoints and dead tables."""
    first, second = _git_repo(root)
    db_path = root / ".axiom_graph" / "graph.db"
    build_index(db_path, root)
    with db._connect(db_path) as conn:
        node_ids = [r[0] for r in conn.execute("SELECT id FROM nodes WHERE node_type = 'atomic_process' ORDER BY id")]
        _make_v5_state(conn)
        _seed_checkpoint(conn, node_ids, "2026-03-01T10:00:00", first, "first")
        _seed_checkpoint(conn, node_ids, "2026-03-02T10:00:00", second[:12], None)
        _seed_checkpoint(conn, node_ids, "2026-03-03T10:00:00", None, None)
        _seed_checkpoint(conn, node_ids, "2026-03-04T10:00:00", first, "second")
        # The same commit as the 12-char one, stored in full, and a second run of the first checkpoint: each run
        # stays its own checkpoint.
        _seed_checkpoint(conn, node_ids, "2026-03-05T10:00:00", second, None)
        _seed_checkpoint(conn, node_ids, "2026-03-06T10:00:00", first, "first")
        _seed_dead_tables(conn)
    return db_path, first, second, node_ids


@workflow(
    purpose="A v5 index with per-node checkpoint rows and leftover semantic-search tables upgrades on a normal "
    "build: one checkpoint row per checkpoint, no CHECKPOINT history rows, dead tables gone, integrity ok, "
    "no free pages and a smaller file"
)
def test_v5_index_upgrades_on_build_and_reclaims_space(tmp_path: Path) -> None:
    口 = Step(
        step_num=1,
        name="Create a v5 index",
        purpose="Six legacy checkpoints over every function (full, 12-char, NULL SHA, two messages at one SHA, "
        "a full SHA repeating a 12-char one, a repeat run of the first) plus embedding_hashes and a vec0 table "
        "with no module",
    )
    db_path, first, second, node_ids = _v5_project(tmp_path)
    with db._connect(db_path) as conn:
        kept = [tuple(r) for r in conn.execute("SELECT * FROM node_history WHERE change_type != 'CHECKPOINT'")]
    size_before = db_path.stat().st_size

    口 = Step(step_num=2, name="Run a normal build", purpose="The upgrade, its optimize and its vacuum run inside it")
    summary = build_index(db_path, tmp_path)

    口 = Step(
        step_num=3,
        name="Verify the upgraded index",
        purpose="Checkpoints table holds one row per checkpoint run at its earliest time; no CHECKPOINT history rows; "
        "other history kept; dead tables gone; integrity ok; free list empty; file smaller; FTS baseline recorded",
    )
    assert not [w for w in summary.warnings if "db compact" in w]
    with db._connect(db_path) as conn:
        assert migrations.get_user_version(conn) == 6
        checkpoints = [
            tuple(r) for r in conn.execute("SELECT created_at, git_sha, message FROM checkpoints ORDER BY id")
        ]
        assert conn.execute("SELECT COUNT(*) FROM node_history WHERE change_type = 'CHECKPOINT'").fetchone()[0] == 0
        history = {tuple(r) for r in conn.execute("SELECT * FROM node_history")}
        tables = _tables(conn)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
        baseline = conn.execute(
            "SELECT value FROM index_meta WHERE key = ?", (storage.FTS_OPTIMIZED_ROWS_META_KEY,)
        ).fetchone()
    assert checkpoints == [
        ("2026-03-01T10:00:00.000000+00:00", first, "first"),
        ("2026-03-02T10:00:00.000000+00:00", second, None),
        ("2026-03-03T10:00:00.000000+00:00", None, None),
        ("2026-03-04T10:00:00.000000+00:00", first, "second"),
        ("2026-03-05T10:00:00.000000+00:00", second, None),
        ("2026-03-06T10:00:00.000000+00:00", first, "first"),
    ]
    assert set(kept) <= history
    assert not {"embedding_hashes", "vec_embeddings", "vec_embeddings_chunks", "vec_embeddings_rowids"} & tables
    assert baseline is not None and int(baseline[0]) > 0
    assert db_path.stat().st_size < size_before
    assert db_path.with_name("graph.db.pre-v6.bak").exists()

    口 = Step(step_num=4, name="Second build is a no-op", purpose="The upgrade never re-runs")
    assert migrations.run_migrations(db_path, tmp_path) == []


@pytest.mark.parametrize("cause", ["disk", "busy"])
@workflow(
    purpose="A short disk or a busy index skips only the post-upgrade vacuum: the v6 upgrade stays applied and the "
    "build warns once to run axiom-graph db compact --apply"
)
def test_skipped_vacuum_leaves_the_upgrade_applied_and_names_compact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """A short disk or a busy index skips only the vacuum; the build says to run `db compact --apply`."""
    db_path, _, _, _ = _v5_project(tmp_path)
    vacuums: list[storage.VacuumOutcome] = []
    real_vacuum = storage.vacuum_conn

    def watched_vacuum(conn, path, **kwargs):
        if cause == "disk":
            outcome = real_vacuum(conn, path, **kwargs)
        else:
            blocker = db.open_connection(path)
            blocker.execute("BEGIN IMMEDIATE")
            try:
                outcome = real_vacuum(conn, path, busy_timeout_ms=50)
            finally:
                blocker.rollback()
                blocker.close()
        vacuums.append(outcome)
        return outcome

    if cause == "disk":
        monkeypatch.setattr(storage, "_free_disk_bytes", lambda _directory: 0)
    monkeypatch.setattr(storage, "vacuum_conn", watched_vacuum)

    summary = build_index(db_path, tmp_path)

    assert [v.ran for v in vacuums] == [False]
    expected = "not enough free disk" if cause == "disk" else "busy"
    notices = [w for w in summary.warnings if "axiom-graph db compact --apply" in w]
    assert len(notices) == 1 and expected in notices[0]
    with db._connect(db_path) as conn:
        assert migrations.get_user_version(conn) == 6
        assert conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM node_history WHERE change_type = 'CHECKPOINT'").fetchone()[0] == 0
        assert "embedding_hashes" not in _tables(conn)
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 0, "the space is left for db compact"


@pytest.mark.parametrize("root_kind", ["git", "none", "not-git"])
@workflow(
    purpose="The v6 upgrade stores a legacy 12-char checkpoint SHA in full only when given a git project root that "
    "knows the commit; with no root, a non-git root or an unknown prefix it stays as stored"
)
def test_short_checkpoint_sha_expands_only_with_a_git_root(tmp_path: Path, root_kind: str) -> None:
    """With a git project root a 12-char checkpoint SHA is stored in full; otherwise, or when unknown, it stays."""
    repo = tmp_path / "repo"
    repo.mkdir()
    first, _ = _git_repo(repo)
    db_path = tmp_path / "idx" / "graph.db"
    db.init_db(db_path)
    unknown = "0123456789ab"
    with db._connect(db_path) as conn:
        _make_v5_state(conn)
        _seed_checkpoint(conn, ["proj::mod::f0"], "2026-03-01T10:00:00", first[:12], None)
        _seed_checkpoint(conn, ["proj::mod::f0"], "2026-03-02T10:00:00", unknown, None)
    plain = tmp_path / "plain"
    plain.mkdir()
    root = {"git": repo, "none": None, "not-git": plain}[root_kind]

    assert migrations.run_migrations(db_path, root) == [6]

    with db._connect(db_path) as conn:
        shas = [r[0] for r in conn.execute("SELECT git_sha FROM checkpoints ORDER BY id")]
    assert shas == [first if root_kind == "git" else first[:12], unknown]


def test_v6_without_dead_tables_or_checkpoints_is_a_no_op_on_history(tmp_path: Path) -> None:
    """An index with neither checkpoints nor retired tables upgrades with its history rows untouched."""
    (tmp_path / "axiom-graph.toml").write_text(PROJ_TOML, encoding="utf-8")
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    db_path = tmp_path / ".axiom_graph" / "graph.db"
    build_index(db_path, tmp_path)
    with db._connect(db_path) as conn:
        _make_v5_state(conn)
        history = [tuple(r) for r in conn.execute("SELECT * FROM node_history ORDER BY id")]
    assert migrations.run_migrations(db_path) == [6]
    with db._connect(db_path) as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM node_history ORDER BY id")] == history
        assert conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0] == 0
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
