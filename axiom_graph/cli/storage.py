"""``axiom-graph db stats|compact`` -- what the index file holds, and reclaiming its space.

Presentation only: :func:`axiom_graph.lifecycle.api.db_stats` and
:func:`axiom_graph.lifecycle.api.compact_db` make every decision; this module
formats their typed results.  Follows the ADR-019 import rules (lifecycle
api, config, click, stdlib only) and is registered on the root group from
``axiom_graph.cli.__init__``.
"""

from __future__ import annotations

from pathlib import Path

import click

from axiom_graph.config import db_path_for
from axiom_graph.lifecycle.api import CompactResult, DbStats, compact_db, db_stats


def _resolve_db(project_root: str) -> Path:
    db_path = db_path_for(Path(project_root).resolve())
    if not db_path.exists():
        click.echo(f"ERROR: no index at {db_path}; run `axiom-graph build` first.")
        raise SystemExit(1)
    return db_path


def _format_stats(stats: DbStats) -> list[str]:
    lines = [
        f"index        {stats.db_path}",
        f"file         {stats.file_bytes:,} bytes",
        f"pages        {stats.page_count:,} total, {stats.free_pages:,} free x {stats.page_size:,} bytes "
        f"({stats.free_pages * stats.page_size:,} bytes reclaimable by `axiom-graph db compact --apply`)",
    ]
    baseline = "none recorded" if stats.fts_baseline is None else f"{stats.fts_baseline:,} after the last optimize"
    lines.append(f"full-text    {stats.fts_segment_rows:,} segment rows ({baseline})")
    lines.append(f"checkpoints  {stats.checkpoints:,}")
    lines.append("history rows by type:")
    lines.extend(f"  {kind:<24} {count:>12,}" for kind, count in sorted(stats.history_by_type.items()))
    if stats.dbstat:
        lines.append("tables and indexes (bytes on disk, from dbstat):")
    else:
        lines.append("tables (estimated bytes: summed column lengths; this SQLite has no dbstat):")
    for table in sorted(stats.tables, key=lambda t: -t.bytes):
        rows = "" if table.rows is None else f"{table.rows:,} rows"
        lines.append(f"  {table.name:<32} {rows:>14}  {table.bytes:>14,} bytes")
    lines.append("backups beside the index (never deleted by axiom-graph; remove them when you no longer need them):")
    if stats.backups:
        lines.extend(f"  {path.name}  {size:,} bytes" for path, size in stats.backups)
    else:
        lines.append("  none")
    return lines


def _format_compact(result: CompactResult) -> list[str]:
    if result.refused_reason:
        return [f"ERROR: refused, nothing changed: {result.refused_reason}"]
    if not result.applied:
        return [
            "dry run: nothing changed.  `axiom-graph db compact --apply` would:",
            f"  merge the full-text index ({result.fts_rows_before:,} segment rows now)",
            f"  VACUUM the file: {result.file_bytes_before:,} bytes -> about {result.estimated_bytes_after:,} bytes "
            f"({result.free_pages_before:,} free pages)",
            "  leave the .pre-*.bak backups as they are (`axiom-graph db stats` lists them)",
        ]
    lines = [
        f"full-text    {result.fts_rows_before:,} -> {result.fts_rows_after:,} segment rows",
    ]
    if result.vacuum_skipped_reason:
        lines.append(f"ERROR: VACUUM skipped: {result.vacuum_skipped_reason}")
    else:
        lines.append(f"file         {result.file_bytes_before:,} -> {result.file_bytes_after:,} bytes")
        lines.append(f"free pages   {result.free_pages_before:,} -> {result.free_pages_after:,}")
    return lines


@click.group("db")
def db_group() -> None:
    """Index file storage: report what it holds and reclaim free space."""


@db_group.command("stats")
@click.argument("project_root", default=".", type=click.Path(exists=True, file_okay=False))
def cmd_db_stats(project_root: str) -> None:
    """Report the index file's size, pages, tables, history, checkpoints and backups.

    \b
    Example:
        axiom-graph db stats .
    """
    stats = db_stats(_resolve_db(project_root))
    click.echo("\n".join(_format_stats(stats)))


@db_group.command("compact")
@click.argument("project_root", default=".", type=click.Path(exists=True, file_okay=False))
@click.option("--apply", "apply_", is_flag=True, help="Merge the full-text index and VACUUM (default: dry run).")
def cmd_db_compact(project_root: str, apply_: bool) -> None:
    """Merge the full-text index and VACUUM the index file.

    Without --apply nothing changes: it says what it would do.  With it,
    refuses while another connection is writing the index.  Never deletes
    the .pre-*.bak backups beside the index.

    \b
    Example:
        axiom-graph db compact .
        axiom-graph db compact . --apply
    """
    result = compact_db(_resolve_db(project_root), apply=apply_)
    click.echo("\n".join(_format_compact(result)))
    if result.refused_reason or result.vacuum_skipped_reason:
        raise SystemExit(1)
