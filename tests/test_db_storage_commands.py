"""``axiom-graph db stats`` and ``db compact``: what the index file holds, and reclaiming it safely."""

from __future__ import annotations

from pathlib import Path

from axiom_annotations import Step, workflow
from click.testing import CliRunner

from axiom_graph.cli import main
from axiom_graph.index import db
from axiom_graph.lifecycle import api


def _project(root: Path) -> Path:
    """Build a small project with one checkpoint and a backup beside its index; return the DB path."""
    pkg = root / "pkg"
    pkg.mkdir()
    for i in range(4):
        (pkg / f"mod_{i}.py").write_text(
            "".join(f'\n\ndef fn_{i}_{j}(x):\n    """Return x for item {j}."""\n    return x\n' for j in range(5)),
            encoding="utf-8",
        )
    db_path = root / ".axiom_graph" / "graph.db"
    api.build_index(db_path, root)
    api.record_checkpoint(db_path, None, "first")
    (db_path.with_name(f"{db_path.name}.pre-v6.bak")).write_bytes(b"x" * 5000)
    return db_path


def _free_some_pages(db_path: Path) -> None:
    """Write then delete filler rows, leaving their pages on the free list."""
    with db._connect(db_path) as conn:
        for i in range(300):
            conn.execute("INSERT INTO index_meta (key, value) VALUES (?, ?)", (f"filler-{i}", "y" * 4000))
    with db._connect(db_path) as conn:
        conn.execute("DELETE FROM index_meta WHERE key LIKE 'filler-%'")
    with db._connect(db_path) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _pragma(db_path: Path, name: str) -> int:
    with db._connect(db_path) as conn:
        return int(conn.execute(f"PRAGMA {name}").fetchone()[0])


def _file_state(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


@workflow(
    purpose="db stats reports page and free counts that match SQLite's own, the checkpoint count, history rows "
    "by type, table sizes and the .pre-*.bak backups beside the index"
)
def test_stats_match_sqlite_and_list_backups(tmp_path: Path) -> None:
    db_path = _project(tmp_path)
    _free_some_pages(db_path)

    stats = api.db_stats(db_path)

    assert stats.page_count == _pragma(db_path, "page_count")
    assert stats.free_pages == _pragma(db_path, "freelist_count") > 0
    assert stats.page_size == _pragma(db_path, "page_size")
    assert stats.checkpoints == 1
    assert stats.history_by_type and all(n > 0 for n in stats.history_by_type.values())
    with db._connect(db_path) as conn:
        node_rows = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    assert {t.name: t.rows for t in stats.tables}["nodes"] == node_rows
    assert [(p.name, size) for p, size in stats.backups] == [("graph.db.pre-v6.bak", 5000)]

    result = CliRunner().invoke(main, ["db", "stats", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "graph.db.pre-v6.bak" in result.output
    assert f"{stats.free_pages:,} free" in result.output


@workflow(
    purpose="After rows are deleted, db compact without --apply changes nothing and says what it would do; "
    "with --apply the file shrinks to zero free pages and the backups beside it are untouched"
)
def test_compact_dry_run_changes_nothing_and_apply_reclaims(tmp_path: Path) -> None:
    口 = Step(step_num=1, name="Leave free pages in an index", purpose="A built project, filler rows deleted")
    db_path = _project(tmp_path)
    _free_some_pages(db_path)
    backup = db_path.with_name(f"{db_path.name}.pre-v6.bak")
    db_before, backup_before = _file_state(db_path), _file_state(backup)

    口 = Step(step_num=2, name="Dry run", purpose="db compact without --apply reports and writes nothing")
    dry = CliRunner().invoke(main, ["db", "compact", str(tmp_path)])
    assert dry.exit_code == 0, dry.output
    assert "--apply" in dry.output
    assert _file_state(db_path) == db_before
    assert _pragma(db_path, "freelist_count") > 0

    口 = Step(step_num=3, name="Apply", purpose="db compact --apply optimizes the full-text index and vacuums")
    applied = CliRunner().invoke(main, ["db", "compact", str(tmp_path), "--apply"])
    assert applied.exit_code == 0, applied.output

    口 = Step(step_num=4, name="Verify", purpose="Smaller file, no free pages, backups untouched and still listed")
    assert db_path.stat().st_size < db_before[0]
    assert _pragma(db_path, "freelist_count") == 0
    assert _file_state(backup) == backup_before
    assert [p.name for p, _ in api.db_stats(db_path).backups] == ["graph.db.pre-v6.bak"]


@workflow(
    purpose="While another connection holds BEGIN IMMEDIATE, db compact --apply refuses with a message naming "
    "the write transaction and changes nothing"
)
def test_compact_apply_refuses_while_a_write_transaction_is_held(tmp_path: Path) -> None:
    db_path = _project(tmp_path)
    _free_some_pages(db_path)
    free_before = _pragma(db_path, "freelist_count")
    blocker = db.open_connection(db_path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        result = CliRunner().invoke(main, ["db", "compact", str(tmp_path), "--apply"])
    finally:
        blocker.rollback()
        blocker.close()

    assert result.exit_code == 1
    assert "write transaction" in result.output
    assert _pragma(db_path, "freelist_count") == free_before
