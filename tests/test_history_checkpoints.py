"""A node's history and diff baseline read its real rows first, then the checkpoints of its lifetime."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from axiom_annotations import Step, workflow

from axiom_graph.db import migrations
from axiom_graph.index import db
from axiom_graph.lifecycle.api import _default_baseline_row, build_index, fetch_history, get_node_diff
from tests.test_schema_v6_storage import _git_repo, _make_v5_state, _seed_checkpoint

_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _ts(minute: int) -> str:
    """Return the ISO time *minute* minutes after the fixture epoch, in the stored format."""
    return (_EPOCH + timedelta(minutes=minute)).isoformat(timespec="microseconds")


def _insert_rows(db_path: Path, node_id: str, minutes: list[int]) -> None:
    """Insert one CONTENT_ONLY history row for *node_id* at each minute, oldest first."""
    with db._connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO node_history (node_id, scanned_at, change_type, git_sha, meta, preserved) "
            "VALUES (?, ?, 'CONTENT_ONLY', 'abc', NULL, 0)",
            [(node_id, _ts(m)) for m in minutes],
        )


@workflow(
    purpose="A node with more than 100 real rows and many checkpoints shows its newest 100 real rows with "
    "every checkpoint of its lifetime interleaved by time; paging reaches exactly the total"
)
def test_history_shows_newest_real_rows_with_checkpoints_interleaved(db_path: Path) -> None:
    口 = Step(step_num=1, name="Seed", purpose="130 real rows two minutes apart; 60 checkpoints between them")
    node = "proj::mod::busy"
    _insert_rows(db_path, node, [2 * i for i in range(130)])
    for j in range(60):
        db.insert_checkpoint(db_path, f"{j:040x}", f"cp {j}", created_at=_ts(4 * j + 1))

    口 = Step(step_num=2, name="Read the whole history", purpose="One page large enough for every entry")
    result = fetch_history(db_path, node, max_results=500)

    口 = Step(step_num=3, name="Verify", purpose="Newest 100 real rows, all 60 checkpoints, newest first, total")
    real = [r.scanned_at for r in result.rows if r.change_type != "CHECKPOINT"]
    checkpoints = [r for r in result.rows if r.change_type == "CHECKPOINT"]
    assert real == [_ts(2 * i) for i in reversed(range(30, 130))]
    assert len(checkpoints) == 60
    assert [r.scanned_at for r in result.rows] == sorted((r.scanned_at for r in result.rows), reverse=True)
    assert result.total == len(result.rows) == 160
    pages = [fetch_history(db_path, node, max_results=7, offset=o).rows for o in range(0, result.total, 7)]
    assert [r for page in pages for r in page] == result.rows
    assert fetch_history(db_path, node, max_results=7, offset=result.total).rows == []


@workflow(purpose="A node created after a checkpoint never shows it in its history")
def test_history_omits_checkpoints_older_than_the_node(db_path: Path) -> None:
    old = "proj::mod::old"
    new = "proj::mod::new"
    _insert_rows(db_path, old, [0, 50])
    db.insert_checkpoint(db_path, "a" * 40, "before", created_at=_ts(10))
    _insert_rows(db_path, new, [20, 40])
    db.insert_checkpoint(db_path, "b" * 40, "after", created_at=_ts(30))

    new_rows = fetch_history(db_path, new, max_results=50)
    old_rows = fetch_history(db_path, old, max_results=50)

    assert [(r.change_type, r.git_sha) for r in new_rows.rows] == [
        ("CONTENT_ONLY", "abc"),
        ("CHECKPOINT", "b" * 40),
        ("CONTENT_ONLY", "abc"),
    ]
    assert [r.change_type for r in old_rows.rows] == ["CONTENT_ONLY", "CHECKPOINT", "CHECKPOINT", "CONTENT_ONLY"]
    assert new_rows.total == 3 and old_rows.total == 4


def _legacy_diff_project(root: Path) -> tuple[Path, str, str]:
    """Build a git project, then rewind it to v5 with a realistic per-node checkpoint history.

    Times rise with insertion order.  f0-f4 exist from the start; f5 is
    created after three checkpoints.  f1 goes stale between the second and
    the third checkpoint.  The third checkpoint repeats the first's commit
    and (empty) message, and the second is a legacy 12-char SHA.
    """
    first, second = _git_repo(root)
    db_path = root / ".axiom_graph" / "graph.db"
    build_index(db_path, root)
    fs = [f"proj::mod::f{i}" for i in range(6)]
    with db._connect(db_path) as conn:
        _make_v5_state(conn)
        conn.execute("DELETE FROM node_history WHERE node_id NOT IN (" + ",".join("?" * 5) + ")", fs[:5])
        conn.execute("UPDATE node_history SET scanned_at = ?", (_ts(0),))
        _seed_checkpoint(conn, fs[:5], "2026-03-01T10:00:00", first, None)
        _seed_checkpoint(conn, fs[:5], "2026-03-02T10:00:00", second[:12], None)
        conn.execute(
            "INSERT INTO node_history (node_id, scanned_at, change_type, git_sha, meta, preserved) "
            "VALUES (?, '2026-03-03T10:00:00.000000+00:00', 'BECAME_CONTENT_UPDATED', ?, '{\"from\": \"VERIFIED\"}', 1)",
            (fs[1], second),
        )
        _seed_checkpoint(conn, fs[:5], "2026-03-04T10:00:00", first, None)
        # f5 first appears after three checkpoints.
        conn.execute(
            "INSERT INTO node_history (node_id, scanned_at, change_type, git_sha, meta, preserved) "
            "VALUES (?, '2026-03-10T00:00:00.000000+00:00', 'INITIAL', ?, NULL, 0)",
            (fs[5], second),
        )
        _seed_checkpoint(conn, fs, "2026-03-11T10:00:00", None, None)
    return db_path, first, second


@workflow(
    purpose="The default diff baseline of a node that existed at the checkpoints (stale and not stale) and of a "
    "node created after them names the same commit, for the same reason, before and after the v6 migration"
)
def test_default_diff_baseline_is_unchanged_by_the_checkpoint_move(tmp_path: Path) -> None:
    口 = Step(step_num=1, name="Create a v5 index", purpose="Per-node checkpoint rows, times rising with ids")
    db_path, first, second = _legacy_diff_project(tmp_path)
    nodes = ["proj::mod::f0", "proj::mod::f1", "proj::mod::f5"]

    口 = Step(step_num=2, name="Baselines before", purpose="The pre-v6 rule: the node's newest 100 history rows")
    before = {}
    for nid in nodes:
        口 = Step(step_num=2.1, name="Legacy baseline", purpose="_default_baseline_row over get_history(limit=100)")
        row, reason, failure = _default_baseline_row(db.get_history(db_path, nid, limit=100))
        assert row is not None, failure
        before[nid] = (row["git_sha"], reason)
    history_f5 = {r["change_type"] for r in db.get_history(db_path, "proj::mod::f5", limit=100)}

    口 = Step(step_num=3, name="Migrate", purpose="Run the v6 step with the git root, as a build would")
    assert migrations.run_migrations(db_path, tmp_path) == [6]

    口 = Step(step_num=4, name="Baselines after", purpose="get_node_diff over the merged history")
    for nid in nodes:
        口 = Step(step_num=4.1, name="Compare", purpose="Same commit (a legacy 12-char SHA is now full), same reason")
        diff = get_node_diff(db_path, tmp_path, nid)
        assert "error" not in diff, diff
        old_sha, old_reason = before[nid]
        assert db.sha_prefix_matches(diff["baseline_sha"], old_sha), (nid, old_sha, diff["baseline_sha"])
        assert diff["baseline_reason"] == old_reason
    assert before["proj::mod::f0"][0] == first
    assert before["proj::mod::f1"][0] == second[:12]
    assert get_node_diff(db_path, tmp_path, "proj::mod::f1")["baseline_sha"] == second
    assert before["proj::mod::f5"][0] == second and "CHECKPOINT" in history_f5
    assert all(r.scanned_at >= "2026-03-10" for r in fetch_history(db_path, "proj::mod::f5", max_results=50).rows)
