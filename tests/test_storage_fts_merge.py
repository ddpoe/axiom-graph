"""The end-of-build full-text segment merge: it runs past the growth threshold and the floor, and only then."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from axiom_annotations import workflow

from axiom_graph.db import storage
from axiom_graph.index import db
from axiom_graph.lifecycle.api import build_index

_QUERIES = ["parse", "render", "ledger", "summary*", '"alpha beta"', "widget"]


def _project(root: Path) -> Path:
    """Write a small Python project and return its DB path (not built yet)."""
    pkg = root / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    for i in range(8):
        body = [f'"""Module {i}: widget helpers for the ledger."""\n']
        for j in range(6):
            body.append(
                f"\n\ndef fn_{i}_{j}(x):\n"
                f'    """Parse and render item {j} of module {i}.\n\n'
                f"    Longer summary alpha beta for widget {i}-{j}, with ledger words {' '.join(f'w{i}x{j}x{k}' for k in range(40))}.\n"
                '    """\n'
                "    return x\n"
            )
        (pkg / f"mod_{i}.py").write_text("".join(body), encoding="utf-8")
    return root / ".axiom_graph" / "graph.db"


def _segment_rows(db_path: Path) -> int:
    with db._connect(db_path) as conn:
        return storage.fts_segment_rows_conn(conn)


def _baseline(db_path: Path) -> int | None:
    value = db.get_index_meta(db_path, storage.FTS_OPTIMIZED_ROWS_META_KEY)
    return None if value is None else int(value)


def _set_baseline(db_path: Path, rows: int | None) -> None:
    with db._connect(db_path) as conn:
        if rows is None:
            conn.execute("DELETE FROM index_meta WHERE key = ?", (storage.FTS_OPTIMIZED_ROWS_META_KEY,))
        else:
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                (storage.FTS_OPTIMIZED_ROWS_META_KEY, str(rows)),
            )


def _churn(db_path: Path, past_rows: int) -> int:
    """Rewrite every FTS row with its own text, one transaction per row, until the segment table passes *past_rows*.

    This is what repeated builds do to ``node_fts``: a delete then an insert per rewritten node.
    """
    for _ in range(200):
        with db._connect(db_path) as conn:
            rows = [tuple(r) for r in conn.execute("SELECT id, level_1, level_2 FROM node_fts")]
        for row in rows:
            with db._connect(db_path) as conn:
                conn.execute("DELETE FROM node_fts WHERE id = ?", (row[0],))
                conn.execute("INSERT INTO node_fts (id, level_1, level_2) VALUES (?, ?, ?)", row)
            segment_rows = _segment_rows(db_path)
            if segment_rows > past_rows:
                return segment_rows
    raise AssertionError(f"churn never pushed node_fts_data past {past_rows} rows")


def _search(db_path: Path) -> list[tuple[str, list[str], str, int]]:
    answers = []
    for query in _QUERIES:
        nodes, stage, total = db.fts_search(db_path, query, max_results=50)
        answers.append((query, [n.id for n in nodes], stage, total))
    return answers


def _count_optimizes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    real = storage.optimize_fts_conn

    def counting(conn: sqlite3.Connection) -> int:
        calls.append(1)
        return real(conn)

    monkeypatch.setattr(storage, "optimize_fts_conn", counting)
    return calls


@workflow(
    purpose="Repeated rewrites push the full-text segment table past 3x its post-optimize size and over the floor; "
    "the next build merges it back, records the new baseline, and every search answers as before"
)
def test_build_merges_a_churned_fts_and_search_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A compact segment table with its baseline recorded, as after an upgrade or a db compact.
    db_path = _project(tmp_path)
    build_index(db_path, tmp_path)
    with db._connect(db_path) as conn:
        compact = storage.optimize_fts_conn(conn)

    # Same-text rewrites, one per transaction, past FTS_MERGE_RATIO x the baseline; the floor is lowered to
    # this fixture's scale.
    churned = _churn(db_path, int(compact * storage.FTS_MERGE_RATIO))
    monkeypatch.setattr(storage, "FTS_MERGE_MIN_ROWS", compact + 1)
    before = _search(db_path)
    calls = _count_optimizes(monkeypatch)

    # Nothing changed on disk; only the merge step has work.
    summary = build_index(db_path, tmp_path)

    after_rows = _segment_rows(db_path)
    assert len(calls) == 1
    assert after_rows < churned
    assert _baseline(db_path) == after_rows
    assert _search(db_path) == before
    assert not [w for w in summary.warnings if "full-text" in w]


@pytest.mark.parametrize(
    ("baseline_divisor", "floor_offset"),
    [
        # Grown past 3x the baseline, but the table is under the floor.
        pytest.param(4, 1, id="under-floor"),
        # Over the floor, but not past 3x the baseline.
        pytest.param(1, -1, id="under-ratio"),
    ],
)
def test_no_merge_below_the_ratio_or_the_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, baseline_divisor: int, floor_offset: int
) -> None:
    db_path = _project(tmp_path)
    build_index(db_path, tmp_path)
    rows = _segment_rows(db_path)
    recorded = rows // baseline_divisor
    _set_baseline(db_path, recorded)
    monkeypatch.setattr(storage, "FTS_MERGE_MIN_ROWS", rows + floor_offset)
    calls = _count_optimizes(monkeypatch)

    build_index(db_path, tmp_path)

    assert calls == []
    assert _segment_rows(db_path) == rows
    assert _baseline(db_path) == recorded


def test_no_baseline_under_the_floor_records_one_without_merging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _project(tmp_path)
    build_index(db_path, tmp_path)
    _set_baseline(db_path, None)
    rows = _segment_rows(db_path)
    monkeypatch.setattr(storage, "FTS_MERGE_MIN_ROWS", rows + 1)
    calls = _count_optimizes(monkeypatch)

    build_index(db_path, tmp_path)

    assert calls == []
    assert _baseline(db_path) == rows


def test_a_failed_merge_is_a_build_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = _project(tmp_path)
    build_index(db_path, tmp_path)

    def broken(conn: sqlite3.Connection, **_: object) -> storage.FtsMergeOutcome:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "merge_fts_if_needed_conn", broken)
    summary = build_index(db_path, tmp_path)

    assert [w for w in summary.warnings if "full-text" in w and "disk I/O error" in w]
