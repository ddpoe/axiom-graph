"""Index file storage upkeep: the full-text segment merge and VACUUM.

The index is one SQLite file.  Two things make it larger than its live
data, and this module holds the primitives that give the space back:

- **Full-text segments.**  ``node_fts`` is an FTS5 table, and every rewrite
  of a node's text (a delete then an insert) adds a new segment plus a
  tombstone for the old one to its segment table, ``node_fts_data``.
  Segments are merged only by FTS5's own automerge, so a table that is
  rewritten often grows far past its compact size.  An FTS5 ``optimize``
  merges every segment into one.  The row count of ``node_fts_data`` right
  after each optimize is recorded in ``index_meta`` under
  :data:`FTS_OPTIMIZED_ROWS_META_KEY`, so a later check can tell how far the
  table has grown since, from a row count alone: every build ends with
  :func:`merge_fts_if_needed_conn`, which optimizes once the table passes
  :data:`FTS_MERGE_RATIO` times that count and :data:`FTS_MERGE_MIN_ROWS`.
- **Free pages.**  Deleting rows leaves their pages on SQLite's free list;
  the file never shrinks by itself (``auto_vacuum`` is off).  ``VACUUM``
  rewrites the file without them.  It cannot run inside a transaction, it
  needs room for a copy of the live data, and it fails while another
  connection holds a write transaction, so :func:`vacuum_conn` checks the
  first two and reports the third as a skip rather than an error.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: ``index_meta`` key: the ``node_fts_data`` row count right after the last FTS optimize.
FTS_OPTIMIZED_ROWS_META_KEY = "fts_segment_rows_at_optimize"

#: The end-of-build merge runs once ``node_fts_data`` holds more than this
#: many times the rows recorded right after the last optimize ...
FTS_MERGE_RATIO = 3.0

#: ... and at least this many rows (about 16 MB at FTS5's 4 KB leaf pages),
#: so a small index is never merged for growth that costs nothing.
FTS_MERGE_MIN_ROWS = 4000

#: Free space ``VACUUM`` needs at the DB's directory, as a multiple of the
#: live data (page size x pages in use): one copy for the rebuilt database and
#: one for the write-ahead log it is written through.
VACUUM_HEADROOM = 2.0

#: Milliseconds ``VACUUM`` waits for another connection's write transaction
#: before it is reported as busy.
VACUUM_BUSY_TIMEOUT_MS = 2000


def fts_segment_rows_conn(conn: sqlite3.Connection) -> int:
    """Return the row count of the full-text segment table ``node_fts_data``.

    Args:
        conn: Open connection to the index.

    Returns:
        The number of segment rows (0 when the table does not exist).
    """
    try:
        row = conn.execute("SELECT COUNT(*) FROM node_fts_data").fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row[0]) if row else 0


def optimize_fts_conn(conn: sqlite3.Connection) -> int:
    """Merge every ``node_fts`` segment into one and record the resulting row count.

    Runs FTS5's ``optimize`` command, which also drops the tombstones of
    deleted rows, then stores the ``node_fts_data`` row count in
    ``index_meta`` under :data:`FTS_OPTIMIZED_ROWS_META_KEY`.  Search
    results do not change.

    Args:
        conn: Open connection; the caller owns the transaction.

    Returns:
        The segment row count after the optimize.
    """
    conn.execute("INSERT INTO node_fts (node_fts) VALUES ('optimize')")
    rows = fts_segment_rows_conn(conn)
    _record_fts_baseline_conn(conn, rows)
    return rows


def _is_busy(exc: sqlite3.OperationalError) -> bool:
    """Return whether *exc* is SQLite reporting a lock another connection holds."""
    name = getattr(exc, "sqlite_errorname", "")
    return name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")) or "locked" in str(exc)


def optimize_fts_unless_busy_conn(conn: sqlite3.Connection, *, busy_timeout_ms: int | None = None) -> int | None:
    """Run :func:`optimize_fts_conn` and commit, unless another connection holds the write lock.

    Waits at most *busy_timeout_ms* for the lock, then rolls back and
    returns ``None``: a writer that took the lock after a
    :func:`write_lock_held` probe is reported, not raised.

    Args:
        conn: Open connection with no transaction open.
        busy_timeout_ms: How long to wait; :data:`VACUUM_BUSY_TIMEOUT_MS`
            when ``None``.

    Returns:
        The segment row count after the optimize, or ``None`` when busy.
    """
    timeout = VACUUM_BUSY_TIMEOUT_MS if busy_timeout_ms is None else busy_timeout_ms
    previous = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    conn.execute(f"PRAGMA busy_timeout = {int(timeout):d}")
    try:
        rows = optimize_fts_conn(conn)
        conn.commit()
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if _is_busy(exc):
            return None
        raise
    finally:
        conn.execute(f"PRAGMA busy_timeout = {previous:d}")
    return rows


def _record_fts_baseline_conn(conn: sqlite3.Connection, rows: int) -> None:
    """Store *rows* in ``index_meta`` as the post-optimize segment row count."""
    conn.execute(
        "INSERT INTO index_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (FTS_OPTIMIZED_ROWS_META_KEY, str(rows)),
    )


@dataclass(frozen=True)
class FtsMergeOutcome:
    """What a :func:`merge_fts_if_needed_conn` call did.

    Attributes:
        optimized: ``True`` when the FTS5 ``optimize`` ran.
        rows_before: ``node_fts_data`` rows when the check ran.
        rows_after: ``node_fts_data`` rows afterwards (``rows_before`` when
            nothing ran).
        baseline: The recorded post-optimize row count the check compared
            against, or ``None`` when none was recorded.
    """

    optimized: bool
    rows_before: int
    rows_after: int
    baseline: int | None


def merge_fts_if_needed_conn(conn: sqlite3.Connection) -> FtsMergeOutcome:
    """Optimize ``node_fts`` when its segment table has grown past the merge threshold.

    Compares the ``node_fts_data`` row count with the count recorded in
    ``index_meta`` after the last optimize, and runs
    :func:`optimize_fts_conn` (which records the new count) when the table
    holds more than :data:`FTS_MERGE_RATIO` times that many rows and at
    least :data:`FTS_MERGE_MIN_ROWS`.  With no recorded count, a table under
    the floor has its current count recorded instead, and one at or over it
    is optimized.  The check is one row count: no segment is read.

    Args:
        conn: Open connection; the caller owns the transaction.

    Returns:
        A :class:`FtsMergeOutcome`.
    """
    rows = fts_segment_rows_conn(conn)
    baseline = fts_baseline_conn(conn)
    over_floor = rows >= FTS_MERGE_MIN_ROWS
    if baseline is None and not over_floor:
        _record_fts_baseline_conn(conn, rows)
        return FtsMergeOutcome(optimized=False, rows_before=rows, rows_after=rows, baseline=None)
    if not over_floor or (baseline is not None and rows <= baseline * FTS_MERGE_RATIO):
        return FtsMergeOutcome(optimized=False, rows_before=rows, rows_after=rows, baseline=baseline)
    after = optimize_fts_conn(conn)
    return FtsMergeOutcome(optimized=True, rows_before=rows, rows_after=after, baseline=baseline)


@dataclass(frozen=True)
class VacuumOutcome:
    """What a :func:`vacuum_conn` call did.

    Attributes:
        ran: ``True`` when ``VACUUM`` completed.
        skipped_reason: Why it did not run (disk short, DB busy, an error
            SQLite reported), or ``None`` when it ran.
        live_bytes: Pages in use x page size before the call: the estimated
            size of the file afterwards.
        free_bytes: Free disk space at the DB's directory, as checked.
    """

    ran: bool
    skipped_reason: str | None
    live_bytes: int
    free_bytes: int


def _free_disk_bytes(directory: Path) -> int:
    """Return the free disk space at *directory*, in bytes."""
    return shutil.disk_usage(directory).free


def live_bytes_conn(conn: sqlite3.Connection) -> int:
    """Return the bytes of the pages in use: total pages minus free pages, times the page size.

    Args:
        conn: Open connection to the index.

    Returns:
        The estimated size of the file after a ``VACUUM``.
    """
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
    free_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    return (page_count - free_pages) * page_size


def vacuum_conn(conn: sqlite3.Connection, db_path: Path, *, busy_timeout_ms: int | None = None) -> VacuumOutcome:
    """Rewrite the index file without its free pages, when there is room and nobody is writing.

    Checks the free disk space at the DB's directory against
    :data:`VACUUM_HEADROOM` times the live data first, then runs ``VACUUM``
    with a short busy timeout and truncates the write-ahead log so the file
    on disk shrinks at once.  A short disk, a DB another connection is
    writing, or any error SQLite reports is returned as a skip: nothing is
    raised and the DB is left as it was.

    Args:
        conn: Open connection to the index with no transaction open.
        db_path: Path of the DB file (its directory is where space is checked).
        busy_timeout_ms: How long to wait for another connection's write
            transaction; :data:`VACUUM_BUSY_TIMEOUT_MS` when ``None``.

    Returns:
        A :class:`VacuumOutcome`.
    """
    live = live_bytes_conn(conn)
    free = _free_disk_bytes(Path(db_path).parent)
    needed = int(live * VACUUM_HEADROOM)
    if free < needed:
        reason = f"not enough free disk: {free:,} bytes free, about {needed:,} needed"
        return VacuumOutcome(ran=False, skipped_reason=reason, live_bytes=live, free_bytes=free)

    timeout = VACUUM_BUSY_TIMEOUT_MS if busy_timeout_ms is None else busy_timeout_ms
    previous = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    conn.execute(f"PRAGMA busy_timeout = {int(timeout):d}")
    try:
        conn.execute("VACUUM")
    except sqlite3.OperationalError as exc:
        name = getattr(exc, "sqlite_errorname", "")
        if name.startswith("SQLITE_BUSY") or name.startswith("SQLITE_LOCKED") or "locked" in str(exc):
            reason = "the index is busy: another connection holds a write transaction"
        else:
            reason = f"SQLite refused the VACUUM: {exc}"
        return VacuumOutcome(ran=False, skipped_reason=reason, live_bytes=live, free_bytes=free)
    finally:
        conn.execute(f"PRAGMA busy_timeout = {previous:d}")
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError as exc:  # a reader pins the log; the next checkpoint shrinks it
        logger.debug("vacuum: wal_checkpoint(TRUNCATE) failed: %s", exc)
    return VacuumOutcome(ran=True, skipped_reason=None, live_bytes=live, free_bytes=free)


@dataclass(frozen=True)
class TableSize:
    """One table's (or index's) share of the index file.

    Attributes:
        name: Table or index name.
        kind: ``"table"`` or ``"index"``.
        rows: Row count (tables), or ``None`` (indexes).
        bytes: Bytes on disk from ``dbstat``, or, without it, the summed
            byte lengths of the table's columns.
        estimated: ``True`` when ``bytes`` is the summed-column estimate.
    """

    name: str
    kind: str
    rows: int | None
    bytes: int
    estimated: bool


def page_counts_conn(conn: sqlite3.Connection) -> tuple[int, int, int]:
    """Return ``(page_size, page_count, freelist_count)`` from SQLite's pragmas.

    Args:
        conn: Open connection to the index.

    Returns:
        The page size in bytes, the total pages and the free pages.
    """
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
    free_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    return page_size, page_count, free_pages


def _dbstat_sizes_conn(conn: sqlite3.Connection) -> dict[str, int] | None:
    """Return bytes per table and index from ``dbstat``, or ``None`` when this SQLite lacks it."""
    try:
        rows = conn.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name").fetchall()
    except sqlite3.OperationalError:
        return None
    return {str(r[0]): int(r[1] or 0) for r in rows}


def table_sizes_conn(conn: sqlite3.Connection) -> tuple[list[TableSize], bool]:
    """Return the size of every stored table (and, with ``dbstat``, every index).

    Virtual tables are skipped: their storage is in their shadow tables,
    which are listed.  Without ``dbstat`` a table's bytes are the summed
    byte lengths of its columns, a scan of the table labelled as an
    estimate.

    Args:
        conn: Open connection to the index.

    Returns:
        ``(sizes, dbstat_available)``.
    """
    dbstat = _dbstat_sizes_conn(conn)
    objects = conn.execute(
        "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'index') AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ).fetchall()
    sizes: list[TableSize] = []
    for name, kind, sql in objects:
        if kind == "table" and (sql or "").upper().startswith("CREATE VIRTUAL"):
            continue
        quoted = '"' + str(name).replace('"', '""') + '"'
        if kind == "index":
            if dbstat is not None:
                sizes.append(TableSize(name, "index", None, dbstat.get(name, 0), False))
            continue
        rows = int(conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
        if dbstat is not None:
            sizes.append(TableSize(name, "table", rows, dbstat.get(name, 0), False))
            continue
        columns = [str(c[1]) for c in conn.execute(f"PRAGMA table_info({quoted})").fetchall()]
        total = 0
        if columns and rows:
            expr = " + ".join('COALESCE(LENGTH(CAST("{}" AS BLOB)), 0)'.format(c.replace('"', '""')) for c in columns)
            total = int(conn.execute(f"SELECT COALESCE(SUM({expr}), 0) FROM {quoted}").fetchone()[0])
        sizes.append(TableSize(name, "table", rows, total, True))
    return sizes, dbstat is not None


def history_counts_by_type_conn(conn: sqlite3.Connection) -> dict[str, int]:
    """Return the ``node_history`` row count per ``change_type``.

    Args:
        conn: Open connection to the index.

    Returns:
        ``{change_type: rows}``.
    """
    rows = conn.execute("SELECT change_type, COUNT(*) FROM node_history GROUP BY change_type").fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


def checkpoint_count_conn(conn: sqlite3.Connection) -> int:
    """Return the number of stored checkpoints (0 when the table does not exist).

    Args:
        conn: Open connection to the index.

    Returns:
        The ``checkpoints`` row count.
    """
    try:
        return int(conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0])
    except sqlite3.OperationalError:
        return 0


def fts_baseline_conn(conn: sqlite3.Connection) -> int | None:
    """Return the ``node_fts_data`` row count recorded after the last optimize, or ``None``.

    Args:
        conn: Open connection to the index.

    Returns:
        The recorded count, or ``None`` when none (or an unreadable one) is stored.
    """
    row = conn.execute("SELECT value FROM index_meta WHERE key = ?", (FTS_OPTIMIZED_ROWS_META_KEY,)).fetchone()
    try:
        return int(row[0]) if row is not None else None
    except (TypeError, ValueError):
        return None


def backup_files(db_path: Path) -> list[tuple[Path, int]]:
    """Return the ``{db name}.pre-*.bak`` files beside the index, with their sizes.

    Args:
        db_path: Path of the index file.

    Returns:
        ``[(path, bytes)]`` sorted by name.
    """
    db_path = Path(db_path)
    return [(p, p.stat().st_size) for p in sorted(db_path.parent.glob(f"{db_path.name}.pre-*.bak")) if p.is_file()]


def write_lock_held(db_path: Path) -> bool:
    """Return ``True`` when another connection holds a write transaction on the index.

    Opens a connection of its own that does not wait, tries
    ``BEGIN IMMEDIATE`` and rolls it back at once.

    Args:
        db_path: Path of the index file.

    Returns:
        Whether the write lock is taken.
    """
    probe = sqlite3.connect(str(db_path), timeout=0)
    try:
        probe.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        name = getattr(exc, "sqlite_errorname", "")
        if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")) or "locked" in str(exc):
            return True
        raise
    else:
        probe.rollback()
        return False
    finally:
        probe.close()


__all__ = [
    "FTS_MERGE_MIN_ROWS",
    "FTS_MERGE_RATIO",
    "FTS_OPTIMIZED_ROWS_META_KEY",
    "VACUUM_BUSY_TIMEOUT_MS",
    "VACUUM_HEADROOM",
    "FtsMergeOutcome",
    "TableSize",
    "VacuumOutcome",
    "backup_files",
    "checkpoint_count_conn",
    "fts_baseline_conn",
    "fts_segment_rows_conn",
    "history_counts_by_type_conn",
    "live_bytes_conn",
    "merge_fts_if_needed_conn",
    "optimize_fts_conn",
    "optimize_fts_unless_busy_conn",
    "page_counts_conn",
    "table_sizes_conn",
    "write_lock_held",
    "vacuum_conn",
]
