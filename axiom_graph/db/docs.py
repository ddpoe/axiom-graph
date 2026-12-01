"""Axiom-graph DB: doc metadata, doc-section node reads, renames, FTS search.

Per ADR-021 the DocJSON storage model is envelope-pattern nodes: every
section is a first-class ``nodes`` row (``subtype='docjson_section'``,
heading in ``level_1``, full content in ``level_2``, render order /
heading level in ``doc_position`` / ``doc_level``) and the DocJSON file
is the lone composite envelope (``subtype='docjson_doc'``).  There is no
``doc_sections`` table and no shadow-row sync machinery.

This module covers the thin ``docs`` metadata table (``upsert_doc``,
``list_docs``, ``get_doc_ids_by_filepath``, ``get_all_doc_file_paths``),
node-backed section reads that preserve the legacy row-dict shape
(``get_doc_sections``, ``list_all_doc_sections``, ``get_long_sections``,
``query_doc_sections_by_tags``, ``get_section_doc_id_map``,
``get_tagged_doc_doc_edges``), doc lifecycle (``delete_doc_by_id``,
``record_doc_rename``, ``record_code_rename``, ``move_doc``), and the
FTS5 node_fts search (``fts_search``, ``index_doc_sections_fts``,
``list_tags``).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from axiom_annotations import Step, task

from axiom_graph.models import AxiomEdge, AxiomNode
from axiom_graph.ontology import NodeType

from axiom_graph.db._core import (
    _connect,
    _now_utc,
    _row_to_edge,
    _row_to_node,
)
from axiom_graph.db.edges import _migrate_edges
from axiom_graph.db.nodes import FtsRow, delete_fts_rows_conn, rekey_verification_targets_conn, replace_fts_rows_conn

if TYPE_CHECKING:
    from axiom_graph.index.link_maintenance import LinkPatchResult

logger = logging.getLogger(__name__)


#: Separator between a DocJSON document's ID and a section's dot-path.  The
#: default everywhere in this module: DocJSON is the only class with a
#: ``docs`` table row, so it is the only class most of these helpers ever see.
DOCJSON_SECTION_SEP = "::"


# ---------------------------------------------------------------------------
# Doc ID + file_path helpers
# ---------------------------------------------------------------------------


def all_doc_ids(db_path: Path) -> list[str]:
    """Return every document envelope ID in the index, both document classes.

    DocJSON documents carry a ``docs`` metadata row; Markdown documents do
    not -- they exist only as ``nodes`` rows -- so a query over ``docs``
    alone would report a Markdown-only project as having no doc identities
    at all.  Section nodes are excluded: they are not envelopes.

    Args:
        db_path: Path to the axiom-graph DB.

    Returns:
        Document envelope IDs, sorted.
    """
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id FROM docs "
            "UNION "
            "SELECT id FROM nodes WHERE source = 'doc_scanner' AND node_type = 'composite_process'"
        ).fetchall()
    return sorted(r["id"] for r in rows)


def get_doc_ids_by_filepath(db_path: Path, file_path: str) -> list[str]:
    """Return all doc IDs that reference a given file_path."""
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT id FROM docs WHERE file_path = ?", (file_path,)).fetchall()
        return [r["id"] for r in rows]


# ---------------------------------------------------------------------------
# Edges between a doc and the rest of the graph
# ---------------------------------------------------------------------------


def is_doc_member(doc_id: str, node_id: str) -> bool:
    """Whether *node_id* is *doc_id*'s own node or a section under it (``::`` DocJSON, ``#`` Markdown).

    Args:
        doc_id: The full doc node id.
        node_id: Any node id.

    Returns:
        ``True`` for the doc node and its sections; ``docs/foo`` never takes ``docs/foo-bar``.
    """
    return node_id == doc_id or node_id.startswith(doc_id + "::") or node_id.startswith(doc_id + "#")


def _doc_member_sql(col: str) -> str:
    """SQL true when *col* names the doc bound as ``:doc`` or a section under it, as primary-key ranges."""
    return (
        f"({col} = :doc OR ({col} >= :doc || '::' AND {col} < :doc || ':;') "
        f"OR ({col} >= :doc || '#' AND {col} < :doc || '$'))"
    )


@dataclass
class DocEdges:
    """The edges between a doc (its own node and every section) and the rest of the graph.

    Attributes:
        edges: The edges with an end outside the doc, de-duplicated: the
            first hop ordered by the doc end they attach to, then each
            further hop in traversal order.
        internal: How many edges with both ends inside the doc the first hop
            met and left out.
        sections: How many section nodes the doc has.
    """

    edges: list[AxiomEdge]
    internal: int
    sections: int


def doc_edges(conn: sqlite3.Connection, doc_id: str, *, direction: str = "in", depth: int = 1) -> DocEdges:
    """Read the edges between a doc and nodes outside it, up to *depth* hops.

    The first hop is one query over the doc's node and its sections (both
    section separators, as primary-key ranges): with ``direction="in"`` and
    ``depth=1`` it is exactly the edges into the doc from elsewhere.  Edges
    with both ends inside the doc are counted and left out.  Further hops
    continue from the outside nodes the first hop reached, the way
    ``query_edges`` does, and never expand a node of the doc again.

    Args:
        conn: Open SQLite connection.
        doc_id: The full doc node id.
        direction: ``"in"`` / ``"out"`` / ``"both"``.
        depth: Number of hops to traverse.

    Returns:
        :class:`DocEdges`.
    """
    member_in, member_out = _doc_member_sql("to_id"), _doc_member_sql("from_id")
    where = {"in": member_in, "out": member_out}.get(direction, f"({member_in} OR {member_out})")
    rows = conn.execute(f"SELECT * FROM edges WHERE {where} ORDER BY id", {"doc": doc_id}).fetchall()
    sections = conn.execute(
        f"SELECT COUNT(*) FROM nodes WHERE {_doc_member_sql('id')} AND id != :doc", {"doc": doc_id}
    ).fetchone()[0]

    internal = 0
    first: list[AxiomEdge] = []
    for r in rows:
        e = _row_to_edge(r)
        if is_doc_member(doc_id, e.from_id) and is_doc_member(doc_id, e.to_id):
            internal += 1
        else:
            first.append(e)
    # Group the first hop by the doc end each edge attaches to (stable: edge id order within it).
    first.sort(key=lambda e: e.to_id if is_doc_member(doc_id, e.to_id) else e.from_id)

    seen = {e.id for e in first}
    collected = list(first)
    visited = {nid for e in first for nid in (e.from_id, e.to_id) if not is_doc_member(doc_id, nid)}
    frontier = set(visited)
    for _ in range(depth - 1):
        if not frontier:
            break
        ph = ",".join("?" * len(frontier))
        hop: list[AxiomEdge] = []
        if direction in ("out", "both"):
            hop += [
                _row_to_edge(r) for r in conn.execute(f"SELECT * FROM edges WHERE from_id IN ({ph})", list(frontier))
            ]
        if direction in ("in", "both"):
            hop += [_row_to_edge(r) for r in conn.execute(f"SELECT * FROM edges WHERE to_id IN ({ph})", list(frontier))]
        frontier = set()
        for e in hop:
            if e.id in seen:
                continue
            seen.add(e.id)
            collected.append(e)
            for nid in (e.from_id, e.to_id):
                if nid not in visited and not is_doc_member(doc_id, nid):
                    visited.add(nid)
                    frontier.add(nid)
    return DocEdges(edges=collected, internal=internal, sections=sections)


# ---------------------------------------------------------------------------
# Doc delete
# ---------------------------------------------------------------------------


@task(
    purpose="Cascade-delete a doc and all related rows (sections, nodes, edges, tags, FTS, history) from the index, keeping inbound documents edges from surviving sources",
    inputs="conn (open SQLite connection), doc_id",
    outputs="None (side effect: all rows referencing doc_id removed, except kept inbound documents edges)",
)
def delete_doc_by_id(
    conn: sqlite3.Connection,
    doc_id: str,
    reason_meta: dict | None = None,
    section_sep: str = DOCJSON_SECTION_SEP,
    fts_ids: list[str] | None = None,
) -> None:
    """Delete a doc and all related rows (sections, nodes, edges, tags, FTS, history).

    Inserts preserved DELETED history rows so ghost nodes survive in the
    since filter.  Takes an open connection so it can be batched in a
    transaction.

    A caller deleting many docs in a loop passes *fts_ids*: the doc's and its
    sections' ids are appended there instead of their ``node_fts`` rows being
    deleted, and the caller removes them all at once with
    :func:`~axiom_graph.db.nodes.delete_fts_rows_conn` before anything reads
    ``node_fts``.  Without a buffer the rows go at once through that helper.
    Either way a doc costs no per-doc scan of the FTS table in a batch.

    Inbound ``documents`` edges from surviving sources (other docs' sections
    that link to this doc or its sections) are kept with no LINK_REMOVED
    history (flag-don't-drop) so ``find_broken_links()`` flags the source
    BROKEN_LINK on the next check.

    Args:
        conn: Open SQLite connection (caller manages the transaction).
        doc_id: The full doc node ID to delete.
        reason_meta: Optional dict merged into the DELETED history row's meta
            (e.g. ``{"actor": "agent", "reason": "..."}``).
            Defaults to ``{"actor": "system"}`` when not provided.
        section_sep: How this document's class attaches its sections --
            ``::`` for DocJSON dot-paths, ``#`` for Markdown H2 slugs.  With
            the wrong separator the envelope is retired and its sections are
            left behind pointing at an identity that no longer exists.
        fts_ids: Optional buffer collecting the ids whose ``node_fts`` rows
            the caller deletes in bulk.
    """
    口 = Step(
        step_num=1,
        name="Snapshot nodes as DELETED history rows",
        purpose="Collect doc + section nodes, insert preserved DELETED and LINK_REMOVED history rows",
    )
    # Collect all node rows for this doc (parent + sections)
    nodes = conn.execute(
        "SELECT id, node_type, subtype, title, location FROM nodes WHERE id = ? OR id LIKE ?",
        (doc_id, doc_id + section_sep + "%"),
    ).fetchall()

    if nodes:
        node_ids = [r["id"] for r in nodes]
        ph = ",".join("?" * len(node_ids))

        now = _now_utc()

        # Snapshot each node as a preserved DELETED history row
        for row in nodes:
            tags = [t["tag"] for t in conn.execute("SELECT tag FROM tags WHERE node_id = ?", (row["id"],)).fetchall()]
            meta = {
                "title": row["title"],
                "node_type": row["node_type"],
                "subtype": row["subtype"],
                "location": row["location"],
                "tags": tags,
                "actor": "system",
            }
            if reason_meta:
                meta.update(reason_meta)
            conn.execute(
                "INSERT INTO node_history (node_id, scanned_at, change_type, git_sha, meta, preserved) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    row["id"],
                    now,
                    "DELETED",
                    None,
                    json.dumps(meta),
                    1,
                ),
            )

        # Record LINK_REMOVED history for edges being deleted.  Inbound
        # ``documents`` edges from surviving sources are excluded: they are
        # kept (not deleted), so recording LINK_REMOVED for them would be a lie.
        edges_to_remove = conn.execute(
            f"""
            SELECT edge_type, from_id, to_id FROM edges
            WHERE (from_id IN ({ph}) OR to_id IN ({ph}))
              AND NOT (edge_type = 'documents' AND to_id IN ({ph}) AND from_id NOT IN ({ph}))
            """,
            node_ids * 4,
        ).fetchall()
        for edge_row in edges_to_remove:
            conn.execute(
                "INSERT INTO node_history (node_id, scanned_at, change_type, git_sha, meta, preserved) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    edge_row["from_id"],
                    now,
                    "LINK_REMOVED",
                    None,
                    json.dumps(
                        {
                            "edge_type": edge_row["edge_type"],
                            "source": edge_row["from_id"],
                            "target": edge_row["to_id"],
                            "actor": reason_meta.get("actor", "system") if reason_meta else "system",
                        }
                    ),
                    0,
                ),
            )

        口 = Step(
            step_num=2,
            name="Cascade-delete tags, FTS, verification, edges",
            purpose="Remove dependent rows from tags, FTS, non-preserved history, verification, and edges tables; with an fts_ids buffer the FTS ids are collected for the caller's single bulk delete instead",
            critical="Inbound documents edges from surviving sources are kept so find_broken_links() flags the source on the next check (flag-don't-drop)",
        )
        conn.execute(f"DELETE FROM tags WHERE node_id IN ({ph})", node_ids)
        if fts_ids is not None:
            fts_ids.extend(node_ids)
        else:
            delete_fts_rows_conn(conn, node_ids)
        conn.execute(f"DELETE FROM node_history WHERE node_id IN ({ph}) AND preserved = 0", node_ids)
        conn.execute(f"DELETE FROM node_verification WHERE node_id IN ({ph})", node_ids)
        conn.execute(
            f"""
            DELETE FROM edges
            WHERE (from_id IN ({ph}) OR to_id IN ({ph}))
              AND NOT (edge_type = 'documents' AND to_id IN ({ph}) AND from_id NOT IN ({ph}))
            """,
            node_ids * 4,
        )
        conn.execute(f"DELETE FROM nodes WHERE id IN ({ph})", node_ids)

    口 = Step(
        step_num=3,
        name="Delete doc metadata record",
        purpose="Remove the docs table entry (sections are nodes rows, already deleted above)",
    )
    conn.execute("DELETE FROM docs WHERE id = ?", (doc_id,))


# ---------------------------------------------------------------------------
# Renames (doc + code)
# ---------------------------------------------------------------------------


def _doc_section_suffixes(
    conn: sqlite3.Connection,
    old_id: str,
    section_sep: str = DOCJSON_SECTION_SEP,
) -> list[str]:
    """Return every section suffix currently attached to *old_id*.

    A section's identity can survive in more tables than one: an unverified
    section has ``nodes`` and ``edges`` rows, a purged-then-re-added one may
    have only history, and a verified one carries a ``node_verification``
    row.  A rename that enumerates from a single table silently strands the
    rest, so the union of all four is taken.

    Args:
        conn: Open SQLite connection.
        old_id: The document envelope ID being renamed from.
        section_sep: How this document's class attaches its sections --
            ``::`` for DocJSON dot-paths, ``#`` for Markdown H2 slugs.

    Returns:
        Section suffixes (the part after ``{old_id}{section_sep}``), sorted.
    """
    prefix = old_id + section_sep
    like = prefix + "%"
    suffixes: set[str] = set()
    queries = (
        ("SELECT id AS nid FROM nodes WHERE id LIKE ?", (like,)),
        ("SELECT DISTINCT node_id AS nid FROM node_history WHERE node_id LIKE ?", (like,)),
        ("SELECT node_id AS nid FROM node_verification WHERE node_id LIKE ?", (like,)),
        ("SELECT DISTINCT from_id AS nid FROM edges WHERE from_id LIKE ?", (like,)),
        ("SELECT DISTINCT to_id AS nid FROM edges WHERE to_id LIKE ?", (like,)),
    )
    for sql, params in queries:
        for row in conn.execute(sql, params).fetchall():
            nid = row["nid"]
            if isinstance(nid, str) and nid.startswith(prefix):
                suffixes.add(nid[len(prefix) :])
    return sorted(suffixes)


@task(
    purpose="Migrate a doc's ledger, history, verification, and edges from an old id to a new one, covering sections as well as the envelope",
    inputs="open connection, old_id, new_id, file_path",
    outputs="None (side effect: rename ledger written, history/verification/edges moved)",
)
def record_doc_rename_conn(
    conn: sqlite3.Connection,
    old_id: str,
    new_id: str,
    file_path: str,
    section_sep: str = DOCJSON_SECTION_SEP,
) -> None:
    """Migrate one document's identity on an already-open connection.

    Takes a connection so a bulk rename can run as one transaction: a
    failure partway through then rolls the whole batch back instead of
    leaving a half-migrated index.

    Section verification is migrated alongside the envelope's.  Sections are
    the overwhelming majority of a document's verified nodes, and
    ``node_verification.node_id`` is a foreign key onto ``nodes(id)`` with
    ``PRAGMA foreign_keys=ON`` -- so the new ``nodes`` rows must already
    exist (see :func:`rekey_doc_identity`) or the update is silently
    dropped by ``OR IGNORE``.

    Args:
        conn: Open SQLite connection (caller owns the transaction).
        old_id: The old doc node ID being renamed from.
        new_id: The new doc node ID being renamed to.
        file_path: File path recorded in the ``node_renames`` ledger.
        section_sep: How this document's class attaches its sections --
            ``::`` for DocJSON dot-paths, ``#`` for Markdown H2 slugs.  A
            Markdown document whose sections were enumerated with ``::``
            would migrate its envelope and strand every section it owns.
    """
    now = _now_utc()
    口 = Step(
        step_num=1,
        name="Record the envelope rename and migrate its rows",
        purpose="Write the ledger entry, then move the envelope's history, verification, and edges",
    )
    conn.execute(
        "INSERT OR IGNORE INTO node_renames (old_id, new_id, renamed_at, file_path) VALUES (?, ?, ?, ?)",
        (old_id, new_id, now, file_path),
    )
    conn.execute("UPDATE node_history SET node_id = ? WHERE node_id = ?", (new_id, old_id))
    conn.execute(
        "UPDATE OR IGNORE node_verification SET node_id = ? WHERE node_id = ?",
        (new_id, old_id),
    )
    _migrate_edges(conn, old_id, new_id)
    rekey_verification_targets_conn(conn, old_id, new_id)

    口 = Step(
        step_num=2,
        name="Migrate every section identity",
        purpose="Move each section's ledger entry, history, verification, and edges to the new envelope",
    )
    for suffix in _doc_section_suffixes(conn, old_id, section_sep):
        old_sec_id = old_id + section_sep + suffix
        new_sec_id = new_id + section_sep + suffix
        口 = Step(
            step_num=2.1,
            name="Migrate one section",
            purpose="Move a single section's ledger entry, history, verification, and edges",
        )
        conn.execute(
            "INSERT OR IGNORE INTO node_renames (old_id, new_id, renamed_at, file_path) VALUES (?, ?, ?, ?)",
            (old_sec_id, new_sec_id, now, file_path),
        )
        conn.execute("UPDATE node_history SET node_id = ? WHERE node_id = ?", (new_sec_id, old_sec_id))
        conn.execute(
            "UPDATE OR IGNORE node_verification SET node_id = ? WHERE node_id = ?",
            (new_sec_id, old_sec_id),
        )
        _migrate_edges(conn, old_sec_id, new_sec_id)
        rekey_verification_targets_conn(conn, old_sec_id, new_sec_id)


@dataclass(frozen=True)
class RekeyCounts:
    """Node rows materialised under a new document identity.

    The two are counted apart rather than summed because a document's
    envelope row and its section rows can go missing independently: an
    index holding section rows but no envelope row would make
    ``sections = total - 1`` undercount by one.

    Attributes:
        envelope: Whether the document envelope's ``nodes`` row was cloned.
        sections: Number of section ``nodes`` rows cloned.
    """

    envelope: bool = False
    sections: int = 0


@task(
    purpose="Materialise a document's node, doc, tag, and FTS rows under a new id so the new identity exists before dependent rows move onto it, and point verification pairs that target the document or its sections at the new ids",
    inputs="open connection, old_id, new_id, optional new file_path",
    outputs="RekeyCounts — whether the envelope row was cloned, and how many section rows were",
)
def rekey_doc_identity(
    conn: sqlite3.Connection,
    old_id: str,
    new_id: str,
    new_file_path: str | None = None,
    section_sep: str = DOCJSON_SECTION_SEP,
) -> RekeyCounts:
    """Clone a document's identity rows onto *new_id*, leaving the old ones.

    ``node_verification.node_id`` is a foreign key onto ``nodes(id)``, so a
    rename cannot move verification onto an identity that does not exist
    yet.  Materialising the new rows first is what makes verification --
    and every other dependent row -- survive the move.  The old rows are
    left in place for the caller to retire.

    Verification pairs whose target is the document or one of its sections
    are pointed at the new ids, hashes unchanged, so a verification checked
    against the document still matches it under its new identity.

    Works for a document with **no ``docs`` table row**.  Markdown documents
    are ``nodes`` rows and nothing else -- only DocJSON gets a ``docs``
    record -- so the metadata clone is conditional rather than assumed.

    Args:
        conn: Open SQLite connection (caller owns the transaction).
        old_id: The document envelope ID being renamed from.
        new_id: The document envelope ID being renamed to.
        new_file_path: File path for the new ``docs`` row.  Defaults to the
            old row's path -- a doc-ID migration moves the identity, not the
            file.  Ignored when the document has no ``docs`` row.
        section_sep: How this document's class attaches its sections --
            ``::`` for DocJSON dot-paths, ``#`` for Markdown H2 slugs.

    Returns:
        A :class:`RekeyCounts` describing what was actually cloned.
    """
    pairs = [(old_id, new_id, False)]
    pairs.extend(
        (old_id + section_sep + s, new_id + section_sep + s, True)
        for s in _doc_section_suffixes(conn, old_id, section_sep)
    )

    envelope_cloned = False
    sections_cloned = 0
    fts_rows: list[FtsRow] = []
    for old_node_id, new_node_id, is_section in pairs:
        rekey_verification_targets_conn(conn, old_node_id, new_node_id)
        row = conn.execute("SELECT * FROM nodes WHERE id = ?", (old_node_id,)).fetchone()
        if row is None:
            continue
        columns = list(row.keys())
        values = [new_node_id if col == "id" else row[col] for col in columns]
        placeholders = ",".join("?" * len(columns))
        conn.execute(
            f"INSERT OR REPLACE INTO nodes ({','.join(columns)}) VALUES ({placeholders})",
            values,
        )
        if is_section:
            sections_cloned += 1
        else:
            envelope_cloned = True
        conn.execute(
            "INSERT OR IGNORE INTO tags (node_id, tag) SELECT ?, tag FROM tags WHERE node_id = ?",
            (new_node_id, old_node_id),
        )
        # node_fts mirrors the nodes row's text, so the clone's FTS row is
        # read from the row just copied, and written with the others in bulk.
        fts_rows.append((new_node_id, row["level_1"], row["level_2"] or ""))
    replace_fts_rows_conn(conn, fts_rows)

    doc_row = conn.execute("SELECT * FROM docs WHERE id = ?", (old_id,)).fetchone()
    if doc_row is not None:
        columns = list(doc_row.keys())
        values = []
        for col in columns:
            if col == "id":
                values.append(new_id)
            elif col == "file_path" and new_file_path is not None:
                values.append(new_file_path)
            else:
                values.append(doc_row[col])
        placeholders = ",".join("?" * len(columns))
        conn.execute(
            f"INSERT OR REPLACE INTO docs ({','.join(columns)}) VALUES ({placeholders})",
            values,
        )
    return RekeyCounts(envelope=envelope_cloned, sections=sections_cloned)


def record_doc_rename(
    db_path: Path,
    old_id: str,
    new_id: str,
    file_path: str,
    project_root: Path | None = None,
) -> LinkPatchResult | None:
    """Record a doc ID rename and migrate history/verification/edges to the new ID.

    Call this BEFORE deleting the old doc rows so history can be migrated.

    Args:
        db_path: Path to the axiom-graph SQLite database.
        old_id: The old doc node ID being renamed from.
        new_id: The new doc node ID being renamed to.
        file_path: File path for the node_renames record.
        project_root: If provided, DocJSON files on disk will be patched
            to update link references from old_id to new_id, including
            references to its sections.

    Returns:
        The link patch's :class:`~axiom_graph.index.link_maintenance.LinkPatchResult`
        (``not_patched`` files still link *old_id*; ``unreadable`` ones were not checked), or ``None`` when no
        *project_root* was given.
    """
    with _connect(db_path) as conn:
        record_doc_rename_conn(conn, old_id, new_id, file_path)

    # Patch DocJSON files on disk if project_root is provided
    if project_root is None:
        return None
    from axiom_graph.index.link_maintenance import patch_doc_links_batch  # noqa: PLC0415

    return patch_doc_links_batch(project_root, {old_id: new_id})


@task(
    purpose="Record a code node rename: insert into node_renames table, migrate history rows and verification snapshot from old node ID to new node ID, and point verification pairs recorded against the old ID at the new one with their hashes unchanged",
    inputs="db_path, old_id, new_id, file_path",
    outputs="LinkPatchResult of the on-disk link patch, or None without project_root (side effect: node_renames row inserted, node_history, node_verification and node_verification_targets rows migrated)",
)
def record_code_rename(
    db_path: Path,
    old_id: str,
    new_id: str,
    file_path: str,
    project_root: Path | None = None,
) -> LinkPatchResult | None:
    """Record a code node rename and migrate history/verification/edges to the new ID.

    Used by hash-similarity rename detection: when a function disappears from
    one module but an identical ``code_hash`` appears in another, this migrates
    the old node's history, verification, and edges to the new node ID and
    records the mapping in ``node_renames``.

    Verification pairs that target the old id are pointed at the new one
    with their recorded hashes unchanged.  A rename that keeps the code
    hash (a move) therefore leaves its dependents matching; one that
    changes it (a renamed function name is part of the hash) leaves them
    mismatched, and they go LINKED_STALE.

    Args:
        db_path: Path to the axiom-graph SQLite database.
        old_id: The old node ID being renamed from.
        new_id: The new node ID being renamed to.
        file_path: File path for the node_renames record.
        project_root: If provided, DocJSON files on disk will be patched
            to update link references from old_id to new_id.

    Returns:
        The link patch's :class:`~axiom_graph.index.link_maintenance.LinkPatchResult`
        (``not_patched`` files still link *old_id*; ``unreadable`` ones were not checked), or ``None`` when no
        *project_root* was given.
    """
    口 = Step(
        step_num=1,
        name="Migrate history, verification, and edges to new node ID",
        purpose="Record rename, then UPDATE history/verification rows, edge references and the verification pairs "
        "that name it from old_id to new_id, for the function and its @workflow envelope and step rows, with "
        "foreign keys checked at commit",
    )
    with _connect(db_path) as conn:
        record_code_rename_conn(conn, old_id, new_id, file_path)

    口 = Step(
        step_num=2,
        name="Patch DocJSON link references on disk",
        purpose="Walk DocJSON files and replace old_id with new_id in links arrays and in each section stamp's "
        "verified_against entries, hashes unchanged",
    )
    # Patch DocJSON files on disk if project_root is provided
    if project_root is None:
        return None
    from axiom_graph.index.link_maintenance import patch_doc_links_batch  # noqa: PLC0415

    return patch_doc_links_batch(project_root, {old_id: new_id})


def record_code_rename_conn(conn: sqlite3.Connection, old_id: str, new_id: str, file_path: str) -> None:
    """Record a code node rename on an open connection: the index half of :func:`record_code_rename`.

    Inserts the ``node_renames`` rows and moves history, verification, edges
    and verification pairs from *old_id* to *new_id*, for the function, its
    ``@workflow`` envelope and its step rows.  Foreign keys are checked when
    the caller's transaction commits.  Patches no file on disk.

    Args:
        conn: Open connection; the caller owns the transaction.
        old_id: The old node ID being renamed from.
        new_id: The new node ID being renamed to.
        file_path: File path for the node_renames record.
    """
    now = _now_utc()
    conn.execute(
        "INSERT OR IGNORE INTO node_renames (old_id, new_id, renamed_at, file_path) VALUES (?, ?, ?, ?)",
        (old_id, new_id, now, file_path),
    )
    # The envelope and step rows below change id while a verification row
    # still references the old one; the verification moves right after.
    # Check the foreign keys at commit, when every reference is in place.
    # Set inside the transaction the insert above opened: the pragma is
    # cleared at every commit, including an autocommit.
    conn.execute("PRAGMA defer_foreign_keys = ON")
    # Migrate history rows
    conn.execute(
        "UPDATE node_history SET node_id = ? WHERE node_id = ?",
        (new_id, old_id),
    )
    # Migrate verification (if any)
    conn.execute(
        "UPDATE OR IGNORE node_verification SET node_id = ? WHERE node_id = ?",
        (new_id, old_id),
    )
    # Clean up the old verification row if the UPDATE created a conflict
    conn.execute(
        "DELETE FROM node_verification WHERE node_id = ?",
        (old_id,),
    )
    # Migrate edges: update to_id and from_id references
    _migrate_edges(conn, old_id, new_id)
    rekey_verification_targets_conn(conn, old_id, new_id)

    # Cascade rename to the envelope + step children this function owns.
    # Envelope ID: ``{func_id}@workflow``.  Step IDs: ``{func_id}::step-*``.
    # We also update the envelope/step nodes' code_hash/subtype-neutral
    # metadata via a straight UPDATE: the IDs change, everything else
    # stays referentially intact.
    old_env = f"{old_id}@workflow"
    new_env = f"{new_id}@workflow"
    env_exists = conn.execute("SELECT 1 FROM nodes WHERE id = ?", (old_env,)).fetchone()
    if env_exists is not None:
        # A rename welded after the scan indexed the new envelope (an
        # applied rename) keeps that row and moves the old one's
        # history, verification and edges onto it, as for the function.
        if conn.execute("SELECT 1 FROM nodes WHERE id = ?", (new_env,)).fetchone() is None:
            conn.execute("UPDATE nodes SET id = ? WHERE id = ?", (new_env, old_env))
        conn.execute(
            "INSERT OR IGNORE INTO node_renames (old_id, new_id, renamed_at, file_path) VALUES (?, ?, ?, ?)",
            (old_env, new_env, now, file_path),
        )
        conn.execute("UPDATE node_history SET node_id = ? WHERE node_id = ?", (new_env, old_env))
        conn.execute(
            "UPDATE OR IGNORE node_verification SET node_id = ? WHERE node_id = ?",
            (new_env, old_env),
        )
        conn.execute("DELETE FROM node_verification WHERE node_id = ?", (old_env,))
        _migrate_edges(conn, old_env, new_env)
        rekey_verification_targets_conn(conn, old_env, new_env)

    # A primary-key range over the ``{old_id}::step-`` prefix: exact and
    # case-sensitive, where a LIKE pattern would read ``_`` in the id as a
    # wildcard and re-key a sibling's steps (``do_it`` matching ``doxit``).
    step_prefix = f"{old_id}::step-"
    step_rows = conn.execute(
        "SELECT id FROM nodes WHERE id >= ? AND id < ?",
        (step_prefix, step_prefix[:-1] + chr(ord(step_prefix[-1]) + 1)),
    ).fetchall()
    for srow in step_rows:
        old_step = srow["id"]
        new_step = new_id + old_step[len(old_id) :]
        if conn.execute("SELECT 1 FROM nodes WHERE id = ?", (new_step,)).fetchone() is None:
            conn.execute("UPDATE nodes SET id = ? WHERE id = ?", (new_step, old_step))
        conn.execute(
            "INSERT OR IGNORE INTO node_renames (old_id, new_id, renamed_at, file_path) VALUES (?, ?, ?, ?)",
            (old_step, new_step, now, file_path),
        )
        conn.execute("UPDATE node_history SET node_id = ? WHERE node_id = ?", (new_step, old_step))
        conn.execute(
            "UPDATE OR IGNORE node_verification SET node_id = ? WHERE node_id = ?",
            (new_step, old_step),
        )
        conn.execute("DELETE FROM node_verification WHERE node_id = ?", (old_step,))
        _migrate_edges(conn, old_step, new_step)
        rekey_verification_targets_conn(conn, old_step, new_step)


# ---------------------------------------------------------------------------
# Doc / doc-section upserts + reads
# ---------------------------------------------------------------------------


def upsert_doc(conn: sqlite3.Connection, doc: dict) -> None:
    """Insert or replace a doc record. Takes an open connection."""
    conn.execute(
        """
        INSERT OR REPLACE INTO docs (id, title, tags, file_path, desc_hash, updated_at)
        VALUES (:id, :title, :tags, :file_path, :desc_hash, :updated_at)
        """,
        doc,
    )


# Subtype / source families for DocJSON section nodes.  ``docjson`` is the
# pre-ADR-021 legacy subtype (kept in read filters so tools stay usable on a
# not-yet-migrated DB); ``docjson_section`` is the current one.  Source
# scoping keeps markdown doc nodes (source='doc_scanner', legacy subtype
# 'docjson') out of DocJSON-section queries.
_SECTION_SUBTYPES = ("docjson", "docjson_section")
_DOCJSON_SOURCES = ("docjson", "json_doc_scanner")


def _section_filter_sql(alias: str = "") -> str:
    """SQL predicate selecting DocJSON section node rows.

    Args:
        alias: Optional table alias prefix (e.g. ``"n."``).
    """
    return (
        f"{alias}node_type = 'atomic_process' "
        f"AND {alias}subtype IN ('docjson', 'docjson_section') "
        f"AND {alias}source IN ('docjson', 'json_doc_scanner')"
    )


_SECTION_FILTER_SQL = _section_filter_sql()


def split_section_id(section_id: str) -> tuple[str, str]:
    """Split a full section ID into ``(doc_id, dot_path)``.

    Section IDs are ``{doc_id}::{dot_path}``.  A document ID carries exactly
    one ``::`` however deep the document sits — the docs-root prefix and the
    path separators inside it introduce none — and a section dot-path never
    carries one, so the split is the last ``::``.
    """
    doc_id, _, dot_path = section_id.rpartition("::")
    return doc_id, dot_path


def _like_escape(text: str) -> str:
    r"""Escape LIKE wildcards so *text* matches literally (ESCAPE '\\')."""
    return text.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def _section_tags_json(conn: sqlite3.Connection, section_ids: list[str]) -> dict[str, str]:
    """Return ``{section_id: json_tags_string}`` for sections that have tags."""
    out: dict[str, list[str]] = {}
    for i in range(0, len(section_ids), 500):
        chunk = section_ids[i : i + 500]
        ph = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT node_id, tag FROM tags WHERE node_id IN ({ph}) ORDER BY tag",
            chunk,
        ).fetchall():
            out.setdefault(r["node_id"], []).append(r["tag"])
    return {sid: json.dumps(tags) for sid, tags in out.items()}


def _section_node_to_dict(row: sqlite3.Row | dict, tags_json: str | None) -> dict:
    """Map a section node row to the legacy ``doc_sections`` dict shape.

    Keys: ``id``, ``doc_id``, ``heading``, ``level``, ``tags`` (JSON string
    or None), ``content``, ``desc_hash``, ``parent_id``, ``depth``,
    ``position``, ``updated_at``.  ``doc_id`` / ``parent_id`` / ``depth``
    are derived from the ID's dot-path; ``position`` / ``level`` come from
    the denormalized ``doc_position`` / ``doc_level`` columns.
    """
    d = dict(row)
    sec_id = d["id"]
    doc_id, dot_path = split_section_id(sec_id)
    if "." in dot_path:
        parent_id: str | None = f"{doc_id}::{dot_path.rsplit('.', 1)[0]}"
    else:
        parent_id = None
    return {
        "id": sec_id,
        "doc_id": doc_id,
        "heading": d.get("level_1") or "",
        "level": d.get("doc_level") if d.get("doc_level") is not None else 2,
        "tags": tags_json,
        "content": d.get("level_2") or "",
        "desc_hash": d.get("desc_hash"),
        "parent_id": parent_id,
        "depth": dot_path.count("."),
        "position": d.get("doc_position") if d.get("doc_position") is not None else 0,
        "updated_at": d.get("updated_at"),
    }


def _depth_first(sections: list[dict]) -> list[dict]:
    """Order section dicts in depth-first document order.

    Siblings sort by ``position`` (then id for stability); each parent is
    immediately followed by its subtree.  Sections whose parent is missing
    from the set are treated as roots (defensive).
    """
    by_parent: dict[str | None, list[dict]] = {}
    ids = {s["id"] for s in sections}
    for s in sections:
        parent = s["parent_id"] if s["parent_id"] in ids else None
        by_parent.setdefault(parent, []).append(s)
    for siblings in by_parent.values():
        siblings.sort(key=lambda s: (s["position"], s["id"]))

    out: list[dict] = []

    def _walk(parent: str | None) -> None:
        for sec in by_parent.get(parent, []):
            out.append(sec)
            _walk(sec["id"])

    _walk(None)
    return out


def _query_section_dicts(conn: sqlite3.Connection, where: str, params: list) -> list[dict]:
    """Fetch section nodes matching *where*, mapped to legacy dict shape."""
    rows = conn.execute(
        f"SELECT * FROM nodes WHERE {_SECTION_FILTER_SQL} AND {where}",
        params,
    ).fetchall()
    tag_map = _section_tags_json(conn, [r["id"] for r in rows])
    return [_section_node_to_dict(r, tag_map.get(r["id"])) for r in rows]


def get_doc_sections(db_path: Path, doc_id: str) -> list[dict]:
    """Return section dicts for a doc, in depth-first document order.

    Sections are ``nodes`` rows (``subtype='docjson_section'``); the
    returned dicts preserve the legacy ``doc_sections`` row shape.
    """
    with _connect(db_path) as conn:
        pattern = _like_escape(doc_id) + "::%"
        secs = _query_section_dicts(conn, r"id LIKE ? ESCAPE '\'", [pattern])
    # LIKE with escaped wildcards is exact, but keep a defensive prefix check.
    secs = [s for s in secs if s["doc_id"] == doc_id]
    return _depth_first(secs)


def list_docs(db_path: Path) -> list[dict]:
    """Return all rows from the docs table."""
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM docs ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def list_all_doc_sections(db_path: Path) -> list[dict]:
    """Return all section dicts ordered by doc_id, then depth-first."""
    with _connect(db_path) as conn:
        secs = _query_section_dicts(conn, "1=1", [])
    by_doc: dict[str, list[dict]] = {}
    for s in secs:
        by_doc.setdefault(s["doc_id"], []).append(s)
    out: list[dict] = []
    for doc_id in sorted(by_doc):
        out.extend(_depth_first(by_doc[doc_id]))
    return out


# DOC_SECTION_LONG content-length threshold (single source of truth).
# Consumed by :func:`get_long_sections` AND the ``DOC_SECTION_LONG``
# arm of :func:`axiom_graph.db.staleness.query_drift_rows` — keeping
# this in one place means a threshold change propagates atomically.
DOC_SECTION_LONG_THRESHOLD = 2000


def get_long_sections(db_path: Path, threshold: int = DOC_SECTION_LONG_THRESHOLD) -> list[dict]:
    """Return doc sections whose content exceeds *threshold* chars, longest first.

    Section content lives in ``nodes.level_2`` (full, untruncated) — the
    same column the ``DOC_SECTION_LONG`` arm of ``query_drift_rows``
    filters on, so ``check`` and ``drift_query`` agree by construction.
    """
    with _connect(db_path) as conn:
        # The unary ``+`` keeps the section filter off the indexes: one pass
        # reading LENGTH(level_2) beats an index lookup per section row.
        rows = conn.execute(
            f"""
            SELECT id, level_1 AS heading, LENGTH(level_2) AS chars
            FROM nodes
            WHERE {_section_filter_sql("+")}
              AND LENGTH(level_2) > ?
            ORDER BY LENGTH(level_2) DESC
            """,
            (threshold,),
        ).fetchall()
    out: list[dict] = []
    for r in rows:
        doc_id, _ = split_section_id(r["id"])
        out.append({"id": r["id"], "doc_id": doc_id, "heading": r["heading"], "chars": r["chars"]})
    return out


def query_doc_sections_by_tags(
    db_path: Path,
    tags: list[str],
    *,
    match_all: bool = False,
) -> list[dict]:
    """Return doc sections whose section-level tags overlap with *tags*.

    When *match_all* is ``True``, only sections tagged with **every**
    requested tag are returned.  Otherwise any overlap is sufficient.

    Each returned dict has the legacy ``doc_sections`` row shape plus
    ``doc_title`` (from the parent ``docs`` row).
    """
    if not tags:
        return []
    with _connect(db_path) as conn:
        placeholders = ",".join("?" * len(tags))
        threshold = len(tags) if match_all else 1
        rows = conn.execute(
            f"""
            SELECT n.*
            FROM nodes n
            JOIN tags t ON t.node_id = n.id
            WHERE {_section_filter_sql("n.")}
              AND t.tag IN ({placeholders})
            GROUP BY n.id
            HAVING COUNT(DISTINCT t.tag) >= ?
            """,
            [*tags, threshold],
        ).fetchall()
        tag_map = _section_tags_json(conn, [r["id"] for r in rows])
        doc_titles = {r["id"]: r["title"] for r in conn.execute("SELECT id, title FROM docs").fetchall()}
    out: list[dict] = []
    for r in rows:
        sec = _section_node_to_dict(r, tag_map.get(r["id"]))
        sec["doc_title"] = doc_titles.get(sec["doc_id"], "")
        out.append(sec)
    out.sort(key=lambda s: (s["doc_id"], s["position"], s["id"]))
    return out


# ---------------------------------------------------------------------------
# Tagged doc-to-doc edges
# ---------------------------------------------------------------------------


def get_tagged_doc_doc_edges(
    db_path: Path,
    tags: list[str],
    source_ids: Collection[str] | None = None,
    target_ids: Collection[str] | None = None,
) -> list[dict]:
    """Return doc-to-doc ``documents`` edges where the source doc has a matching tag.

    Opens a connection for :func:`get_tagged_doc_doc_edges_conn`.

    Args:
        db_path: Path to the axiom-graph DB.
        tags: List of tag strings to match against ``docs.tags`` JSON array.
        source_ids: Only edges from these sections (``None``: every source).
        target_ids: Only edges into these sections (``None``: every target).

    Returns:
        List of dicts with ``source_section_id`` and ``target_section_id``,
        sorted by source, then target.
    """
    if not tags:
        return []
    with _connect(db_path) as conn:
        return get_tagged_doc_doc_edges_conn(conn, tags, source_ids, target_ids)


def get_tagged_doc_doc_edges_conn(
    conn: sqlite3.Connection,
    tags: list[str],
    source_ids: Collection[str] | None = None,
    target_ids: Collection[str] | None = None,
) -> list[dict]:
    """Return doc-to-doc ``documents`` edges where the source doc has a matching tag.

    Used by the transitive LINKED_STALE propagation pass.  Only returns
    edges where the *target* is a docjson section (i.e. doc-to-doc links),
    which is the inverse of ``get_stale_doc_sections`` (which filters them
    out).

    The tag check is at the **document** level: the source section's parent
    doc must carry at least one tag from *tags*.

    Args:
        conn: Open connection.
        tags: List of tag strings to match against ``docs.tags`` JSON array.
        source_ids: Only edges from these sections (``None``: every source).
        target_ids: Only edges into these sections (``None``: every target).

    Returns:
        List of dicts with ``source_section_id`` and ``target_section_id``,
        sorted by source, then target.
    """
    if not tags:
        return []

    sql = f"""
            SELECT
                e.from_id AS source_section_id,
                e.to_id   AS target_section_id
            FROM edges e
            JOIN nodes s_src ON s_src.id = e.from_id AND {_section_filter_sql("s_src.")}
            JOIN nodes s_tgt ON s_tgt.id = e.to_id AND {_section_filter_sql("s_tgt.")}
            WHERE e.edge_type = 'documents'
            """
    if source_ids is None and target_ids is None:
        rows = conn.execute(sql).fetchall()
    else:
        column, ids = ("e.from_id", source_ids) if source_ids is not None else ("e.to_id", target_ids)
        wanted = sorted(set(ids or ()))
        rows = []
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            rows.extend(conn.execute(f"{sql} AND {column} IN ({','.join('?' * len(chunk))})", chunk).fetchall())
        if source_ids is not None and target_ids is not None:
            keep = set(target_ids)
            rows = [r for r in rows if r["target_section_id"] in keep]
    doc_tag_rows = conn.execute("SELECT id, tags FROM docs WHERE tags IS NOT NULL").fetchall()

    # Filter in Python: docs.tags is a JSON array string; check overlap with
    # the requested tags set.  The tag check is at the document level — the
    # source section's owning doc (derived from the section ID) must carry
    # at least one matching tag.
    tag_set = set(tags)
    tagged_doc_ids: set[str] = set()
    for r in doc_tag_rows:
        try:
            doc_tags = json.loads(r["tags"] or "[]")
        except (json.JSONDecodeError, TypeError):
            doc_tags = []
        if tag_set & set(doc_tags):
            tagged_doc_ids.add(r["id"])

    result: list[dict] = []
    for r in rows:
        src_doc_id, _ = split_section_id(r["source_section_id"])
        if src_doc_id in tagged_doc_ids:
            result.append(
                {
                    "source_section_id": r["source_section_id"],
                    "target_section_id": r["target_section_id"],
                }
            )
    result.sort(key=lambda d: (d["source_section_id"], d["target_section_id"]))
    return result


def get_doc_ids_with_tags(db_path: Path, tags: list[str]) -> set[str]:
    """Return the set of doc IDs whose ``docs.tags`` JSON array intersects *tags*.

    Used by the frozen-tags filter on the staleness engine — sections under
    a doc carrying any of these tags are immune to LINKED_STALE propagation
    (Pass 1 + Pass 3).  Empty *tags* short-circuits to the empty set without
    opening a connection.

    The tag check is at the **document** level (matches the
    ``transitive_tags`` contract).

    Args:
        db_path: Path to the axiom-graph DB.
        tags: List of tag strings to match against ``docs.tags``.

    Returns:
        Set of matching doc IDs.  Empty when *tags* is empty or no doc carries
        a matching tag.
    """
    if not tags:
        return set()

    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, tags FROM docs WHERE tags IS NOT NULL",
        ).fetchall()

    tag_set = set(tags)
    result: set[str] = set()
    for r in rows:
        row_dict = dict(r)
        try:
            doc_tags = json.loads(row_dict.get("tags", "[]") or "[]")
        except (json.JSONDecodeError, TypeError):
            doc_tags = []
        if tag_set & set(doc_tags):
            result.add(row_dict["id"])
    return result


def get_section_doc_id_map(db_path: Path, doc_ids: set[str] | None = None) -> dict[str, str]:
    """Return a mapping of ``section_id -> doc_id`` for sections under *doc_ids*.

    Used by the frozen-tags filter to look up the owning doc of an
    arbitrary section ID.  When *doc_ids* is ``None`` returns the full
    mapping; when an empty set returns an empty dict without opening a
    connection.

    Args:
        db_path: Path to the axiom-graph DB.
        doc_ids: Optional set of doc IDs to restrict the mapping to.

    Returns:
        Dict mapping section ID to owning doc ID.
    """
    if doc_ids is not None and not doc_ids:
        return {}

    if doc_ids is not None:
        with _connect(db_path) as conn:
            return {sid: split_section_id(sid)[0] for sid in get_section_statuses_under_docs_conn(conn, doc_ids)}

    with _connect(db_path) as conn:
        rows = conn.execute(f"SELECT id FROM nodes WHERE {_SECTION_FILTER_SQL}").fetchall()

    out: dict[str, str] = {}
    for r in rows:
        doc_id, _ = split_section_id(r["id"])
        if doc_ids is None or doc_id in doc_ids:
            out[r["id"]] = doc_id
    return out


# ---------------------------------------------------------------------------
# Move / rename / location helpers
# ---------------------------------------------------------------------------


def move_doc(db_path: Path, old_doc_id: str, new_doc_id: str, new_file_path: str) -> None:
    """Transactional move: migrate history then delete old doc rows.

    1. ``record_doc_rename`` migrates history/verification to the new ID.
    2. ``delete_doc_by_id`` cascading-deletes the old nodes, edges, tags, FTS, history.
    """
    record_doc_rename(db_path, old_doc_id, new_doc_id, new_file_path)
    with _connect(db_path) as conn:
        delete_doc_by_id(conn, old_doc_id)


def get_all_doc_file_paths(db_path: Path) -> list[str]:
    """Return distinct ``file_path`` values from the docs table."""
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT DISTINCT file_path FROM docs").fetchall()
        return [r["file_path"] for r in rows]


def get_section_statuses_under_docs_conn(
    conn: sqlite3.Connection, doc_ids: Collection[str]
) -> dict[str, tuple[str, str]]:
    """Return ``{section_id: (own_status, link_status)}`` for every section of *doc_ids*.

    One query: a primary-key range per doc (its ``{doc_id}::`` prefix),
    keeping the ids whose last ``::`` ends the doc id (the rule of
    :func:`split_section_id`), so the cost grows with those docs' sections.

    Args:
        conn: Open connection.
        doc_ids: The doc ids.

    Returns:
        The sections' stored statuses.
    """
    if not doc_ids:
        return {}
    rows = conn.execute(
        "SELECT n.id, n.own_status, n.link_status FROM json_each(?) d "
        "CROSS JOIN nodes n ON n.id >= d.value || '::' AND n.id < d.value || ':;' "
        # The unary ``+`` keeps the section filter off the indexes, so each doc
        # is one primary-key range rather than a pass over every section.
        f"WHERE {_section_filter_sql('+n.')} AND instr(substr(n.id, length(d.value) + 3), '::') = 0",  # noqa: S608
        (json.dumps(sorted(set(doc_ids))),),
    )
    return {r[0]: (r[1], r[2]) for r in rows}


def get_own_drifted_sections_conn(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Return the DocJSON sections stored own-drifted, grouped by the file that holds them.

    Own-drifted means ``own_status`` CONTENT_UPDATED or DESC_UPDATED: the
    section's text differs from what its last verification saw.  One query,
    driven by the ``(own_status, link_status)`` index, so the cost grows with
    the outstanding own drift rather than with the index.

    Args:
        conn: Open connection.

    Returns:
        ``{location: [section_id, ...]}``, ids sorted within each file;
        sections with no location are left out.
    """
    rows = conn.execute(
        "SELECT id, location FROM nodes WHERE own_status IN ('CONTENT_UPDATED', 'DESC_UPDATED') "
        f"AND {_section_filter_sql()} ORDER BY location, id"  # noqa: S608
    )
    out: dict[str, list[str]] = {}
    for r in rows:
        if r[1]:
            out.setdefault(r[1], []).append(r[0])
    return out


def get_doc_rows_under_docs_conn(conn: sqlite3.Connection, doc_ids: Collection[str]) -> dict[str, tuple[str, str]]:
    """Return ``{node_id: (own_status, link_status)}`` for every node of *doc_ids*: sections and envelopes.

    The rows a frozen doc set withholds from the counts: each doc's sections
    (:func:`get_section_statuses_under_docs_conn`) plus the doc's own node,
    the envelope (id ``{doc_id}``), which carries the worst status of its
    subtree.  One more primary-key lookup per doc.

    Args:
        conn: Open connection.
        doc_ids: The doc ids.

    Returns:
        The stored statuses of the docs' sections and envelopes.
    """
    if not doc_ids:
        return {}
    out = get_section_statuses_under_docs_conn(conn, doc_ids)
    rows = conn.execute(
        "SELECT n.id, n.own_status, n.link_status FROM json_each(?) d CROSS JOIN nodes n ON n.id = d.value",
        (json.dumps(sorted(set(doc_ids))),),
    )
    out.update({r[0]: (r[1], r[2]) for r in rows})
    return out


def get_frozen_rows(db_path: Path, frozen_tags: list[str] | None) -> dict[str, tuple[str, str]]:
    """Return the stored statuses of every node of a doc carrying a frozen tag, envelopes included.

    The one definition of "frozen rows" the counting surfaces share
    (``check``, the build counts, ``drift_query``, reverify's counts).  The
    staleness engine's own frozen set is sections only: it is not a counting
    surface.

    Args:
        db_path: Path to the axiom-graph DB.
        frozen_tags: ``config.staleness.frozen_tags``.

    Returns:
        ``{node_id: (own_status, link_status)}``; empty without frozen tags
        or frozen docs (no connection is opened for empty tags).
    """
    doc_ids = get_doc_ids_with_tags(db_path, list(frozen_tags or []))
    if not doc_ids:
        return {}
    with _connect(db_path) as conn:
        return get_doc_rows_under_docs_conn(conn, doc_ids)


def get_tags_bulk_conn(conn: sqlite3.Connection, node_ids: list[str]) -> dict[str, list[str]]:
    """Return ``{node_id: [tag, ...]}`` for *node_ids*, read in batches of 500 ids, tags in row order.

    Args:
        conn: Open connection.
        node_ids: The node ids.

    Returns:
        The tags of the nodes that have any.
    """
    out: dict[str, list[str]] = {}
    for start in range(0, len(node_ids), 500):
        chunk = node_ids[start : start + 500]
        rows = conn.execute(
            f"SELECT node_id, tag FROM tags WHERE node_id IN ({','.join('?' * len(chunk))})",  # noqa: S608
            chunk,
        ).fetchall()
        for r in rows:
            out.setdefault(r[0], []).append(r[1])
    return out


def locations_of_conn(conn: sqlite3.Connection, node_ids: Collection[str]) -> set[str]:
    """Return the distinct ``nodes.location`` values of *node_ids*, read in batches.

    Args:
        conn: Open connection.
        node_ids: The node ids; an id with no row contributes nothing.

    Returns:
        The locations.
    """
    ids = list(dict.fromkeys(node_ids))
    out: set[str] = set()
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        out.update(
            r[0]
            for r in conn.execute(
                f"SELECT DISTINCT location FROM nodes WHERE id IN ({','.join('?' * len(chunk))})",  # noqa: S608
                chunk,
            )
        )
    return out


def distinct_locations_conn(conn: sqlite3.Connection, *, tracked_only: bool = False) -> list[str]:
    """Return the distinct ``nodes.location`` values in ascending order, one index step per file.

    A loose scan of ``idx_nodes_location``: each step seeks the smallest
    location past the previous one, so the cost grows with the number of
    files, not with the nodes they hold.

    Args:
        conn: Open connection.
        tracked_only: Only the files the discovery walk tracks: a non-empty
            location holding a node that is neither an ``entity`` nor an
            ``external_package``.

    Returns:
        The locations.
    """
    if not tracked_only:
        sql = (
            "WITH RECURSIVE locs(loc) AS (SELECT MIN(location) FROM nodes "
            "UNION ALL SELECT (SELECT MIN(location) FROM nodes WHERE location > locs.loc) FROM locs "
            "WHERE locs.loc IS NOT NULL) SELECT loc FROM locs WHERE loc IS NOT NULL"
        )
    else:
        sql = (
            "WITH RECURSIVE locs(loc) AS (SELECT MIN(location) FROM nodes WHERE location > '' "
            "UNION ALL SELECT (SELECT MIN(location) FROM nodes WHERE location > locs.loc) FROM locs "
            "WHERE locs.loc IS NOT NULL) SELECT loc FROM locs WHERE loc IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM nodes n WHERE n.location = locs.loc AND n.node_type != 'entity' "
            "AND COALESCE(n.subtype, '') != 'external_package')"
        )
    return [r[0] for r in conn.execute(sql)]


def get_all_node_locations(db_path: Path) -> list[str]:
    """Return distinct ``location`` values from the nodes table (ascending)."""
    with _connect(db_path) as conn:
        return distinct_locations_conn(conn)


# ---------------------------------------------------------------------------
# Tags + FTS search
# ---------------------------------------------------------------------------


def list_tags(db_path: Path) -> list[tuple[str, int]]:
    """Return all distinct tags with node counts, ordered alphabetically.

    Returns:
        List of (tag, count) tuples.
    """
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT tag, COUNT(*) as cnt FROM tags GROUP BY tag ORDER BY tag").fetchall()
        return [(r["tag"], r["cnt"]) for r in rows]


#: Source values of documentation nodes (``scope='docs'`` keeps them, ``'code'`` drops them).
_DOC_SOURCES_SQL = "('docjson', 'doc_scanner', 'json_doc_scanner')"

#: FTS5 query words passed through unquoted.
_FTS_OPERATORS = frozenset({"AND", "OR", "NOT", "NEAR"})

#: A term FTS5 takes as it stands: a bareword, optionally a prefix (``scan*``).
_FTS_BAREWORD = re.compile(r"\w+\*?")

#: Characters of context a fallback-stage snippet keeps on each side of the match.
_LIKE_SNIPPET_CONTEXT = 100


@dataclass
class SearchHits:
    """One keyword search's answer.

    Attributes:
        nodes: The matched nodes, best first, at most the requested count.
        mode: The stage that answered: ``"fts"``, ``"like_and"`` or ``"like_or"``.
        total: Matches in that stage before the count cap.
        snippets: Node id -> a one-line excerpt with the match marked
            ``>>like this<<``; filled only when snippets were asked for.
        fts_error: SQLite's message when FTS5 rejected the query (the LIKE
            stages then answered), else ``None``.
        hidden: Matches the frozen-doc filter left out, counted in the
            stage the search would have answered at without that filter
            (0 when no filter was given or it hid nothing).
    """

    nodes: list[AxiomNode]
    mode: str
    total: int
    snippets: dict[str, str] = field(default_factory=dict)
    fts_error: str | None = None
    hidden: int = 0


@dataclass
class ExactMatches:
    """The nodes each query of a batch names exactly.

    Attributes:
        ids: Query -> the ids it names, sorted; every query is a key.
        hidden: Query -> how many ids it names that the frozen-doc filter
            left out; only queries that lost some are keys.
        hidden_ids: Query -> those left-out ids, sorted; the same keys as
            *hidden*.  A search leaves them out of its ranked stages so a
            frozen node is counted once, in the exact block.
    """

    ids: dict[str, list[str]]
    hidden: dict[str, int] = field(default_factory=dict)
    hidden_ids: dict[str, list[str]] = field(default_factory=dict)


def quote_fts_terms(query: str) -> str:
    """Wrap each bare term FTS5 would reject, such as ``step-4``, in double quotes.

    Quoted phrases, parentheses, the operators ``AND`` / ``OR`` / ``NOT`` /
    ``NEAR``, barewords and prefixes (``scan*``) pass through unchanged, and
    so does a term holding ``:`` (a column filter) or ``"`` (left for FTS5 to
    judge).  A comma passes through inside ``NEAR(...)``, where it separates
    the phrases from the distance (``NEAR(a b, 5)``); anywhere else FTS5
    rejects it, so it becomes a space (``a, b`` is ``a  b``).  Any other term
    becomes a phrase: ``step-4`` is ``"step-4"``, which the tokenizer reads
    as the adjacent tokens ``step 4``; a trailing ``*`` stays a prefix
    (``"step-4"*``).

    Args:
        query: The search string as the caller wrote it.

    Returns:
        The query with those terms quoted.
    """
    out: list[str] = []
    #: One entry per open parenthesis: whether it opened a NEAR group.
    groups: list[bool] = []
    last_term = ""
    i = 0
    n = len(query)
    while i < n:
        ch = query[i]
        if ch == "(":
            groups.append(last_term == "NEAR")
        elif ch == ")" and groups:
            groups.pop()
        if ch.isspace() or ch in "()":
            out.append(ch)
            if ch in "()":
                last_term = ""
            i += 1
            continue
        if ch == ",":
            out.append("," if groups and groups[-1] else " ")
            last_term = ""
            i += 1
            continue
        if ch == '"':
            # A quoted phrase runs to the next lone quote ("" is an escaped quote).
            j = i + 1
            while j < n:
                if query[j] == '"':
                    if j + 1 < n and query[j + 1] == '"':
                        j += 2
                        continue
                    break
                j += 1
            out.append(query[i : j + 1])
            last_term = ""
            i = j + 1
            continue
        j = i
        while j < n and not query[j].isspace() and query[j] not in '(),"':
            j += 1
        if j < n and query[j] == '"':
            # A term running into a quote is malformed; leave the rest to FTS5.
            out.append(query[i:])
            break
        term = query[i:j]
        if term in _FTS_OPERATORS or _FTS_BAREWORD.fullmatch(term) or ":" in term or term.startswith("^"):
            out.append(term)
        else:
            stem, star = (term[:-1], "*") if term.endswith("*") and len(term) > 1 else (term, "")
            out.append('"' + stem + '"' + star)
        last_term = term
        i = j
    return "".join(out)


def _like_tokens(query: str) -> list[str]:
    """The substrings the LIKE stages look for: the query's words, quotes, ``*`` and edge commas stripped, operators dropped."""
    tokens = [t.replace('"', "").rstrip("*").strip(",") for t in query.split() if t not in _FTS_OPERATORS]
    return [t for t in tokens if t]


def _prefix_clause(prefixes: str | Iterable[str] | None, *, negate: bool) -> tuple[str, list[str]]:
    """SQL matching a node id that starts with any of *prefixes*, with or without its ``project::`` part.

    Args:
        prefixes: One id prefix or several; ``None`` or empty matches nothing to filter.
        negate: Build the exclusion (no prefix matches) instead.

    Returns:
        ``(" AND (...)", params)``, or ``("", [])`` when there is nothing to filter.
    """
    if prefixes is None:
        return "", []
    items = [prefixes] if isinstance(prefixes, str) else list(prefixes)
    items = [p for p in items if p]
    if not items:
        return "", []
    one = r"(n.id LIKE ? ESCAPE '\' OR substr(n.id, instr(n.id, '::') + 2) LIKE ? ESCAPE '\')"
    params: list[str] = []
    for p in items:
        pattern = _like_escape(p) + "%"
        params += [pattern, pattern]
    clause = " OR ".join([one] * len(items))
    return (f" AND NOT ({clause})" if negate else f" AND ({clause})"), params


#: Every node id of the docs named by a JSON array parameter: each doc's own
#: node and the ids under it (``{doc}::...`` DocJSON, ``{doc}#...`` Markdown),
#: as primary-key lookups and ranges, so ``docs/foo`` never takes ``docs/foo-bar``.
_DOC_NODE_IDS_SQL = (
    "WITH d(id) AS (SELECT value FROM json_each(?)) "
    "SELECT f.id FROM d CROSS JOIN nodes f ON f.id = d.id "
    "UNION ALL SELECT f.id FROM d CROSS JOIN nodes f ON f.id >= d.id || '::' AND f.id < d.id || ':;' "
    "UNION ALL SELECT f.id FROM d CROSS JOIN nodes f ON f.id >= d.id || '#' AND f.id < d.id || '$'"
)


def _frozen_clause(frozen_doc_ids: Collection[str] | None, *, negate: bool) -> tuple[str, list[str]]:
    """SQL matching a node of one of *frozen_doc_ids* (the doc node or a section under it), on alias ``n``.

    One set-based subquery, evaluated once per statement, never a per-row
    lookup or a filter after the ``LIMIT``.

    Args:
        frozen_doc_ids: Doc ids whose nodes are matched; ``None`` or empty
            matches nothing to filter.
        negate: Build the exclusion (the node is in none of them) instead.

    Returns:
        ``(" AND n.id [NOT] IN (...)", [json array])``, or ``("", [])``.
    """
    if not frozen_doc_ids:
        return "", []
    op = "NOT IN" if negate else "IN"
    return f" AND n.id {op} ({_DOC_NODE_IDS_SQL})", [json.dumps(sorted(set(frozen_doc_ids)))]


def _search_filters(
    node_type: str | None,
    scope: str | None,
    tag: str | None,
    prefix: str | Iterable[str] | None,
    exclude_prefix: str | Iterable[str] | None,
    exclude_ids: Collection[str] | None,
    frozen_doc_ids: Collection[str] | None = None,
) -> tuple[str, list]:
    """The filter every search stage appends to its match condition, on the nodes alias ``n``.

    Args:
        node_type: Only nodes of this type.
        scope: ``'code'`` / ``'docs'`` / ``None``.
        tag: Only nodes with this tag.
        prefix: Only ids under this prefix (or these prefixes).
        exclude_prefix: Drop ids under this prefix (or these prefixes).
        exclude_ids: Node ids left out.
        frozen_doc_ids: Docs whose nodes are left out: each doc's own node
            and every id under it (:func:`_frozen_clause`).

    Returns:
        ``(sql, params)``; *sql* is empty or a run of ``" AND ..."`` terms.
    """
    sql = ""
    params: list = []
    if node_type:
        sql += " AND n.node_type = ?"
        params.append(node_type)
    if scope == "code":
        sql += f" AND n.source NOT IN {_DOC_SOURCES_SQL}"
    elif scope == "docs":
        sql += f" AND n.source IN {_DOC_SOURCES_SQL}"
    if tag:
        sql += " AND n.id IN (SELECT node_id FROM tags WHERE tag = ?)"
        params.append(tag)
    for prefixes, negate in ((prefix, False), (exclude_prefix, True)):
        clause, clause_params = _prefix_clause(prefixes, negate=negate)
        sql += clause
        params += clause_params
    if exclude_ids:
        ids = list(exclude_ids)
        sql += f" AND n.id NOT IN ({','.join('?' * len(ids))})"
        params += ids
    clause, clause_params = _frozen_clause(frozen_doc_ids, negate=True)
    return sql + clause, params + clause_params


def _like_snippet(node: AxiomNode, tokens: list[str]) -> str:
    """A one-line excerpt around the first token found in *node*'s body (else its summary), match marked."""
    for text in (node.level_2 or "", node.level_1 or ""):
        lower = text.lower()
        for tok in tokens:
            at = lower.find(tok.lower())
            if at < 0:
                continue
            end = at + len(tok)
            start = max(0, at - _LIKE_SNIPPET_CONTEXT)
            stop = min(len(text), end + _LIKE_SNIPPET_CONTEXT)
            excerpt = (
                ("..." if start else "")
                + text[start:at]
                + ">>"
                + text[at:end]
                + "<<"
                + text[end:stop]
                + ("..." if stop < len(text) else "")
            )
            return " ".join(excerpt.split())
    return ""


#: Match markers FTS5 ``snippet()`` writes, chosen so no indexed text can hold them;
#: :func:`_fts_snippet` turns them into the ``>>`` / ``<<`` the caller sees.
_SNIP_OPEN, _SNIP_CLOSE = "\x02", "\x03"


def _fts_snippet(row: sqlite3.Row, cols: tuple[int, ...]) -> str:
    """The first of the row's ``snip<col>`` excerpts that marks a match (else the first), on one line, marked ``>>x<<``."""
    excerpts = [row[f"snip{c}"] or "" for c in cols]
    chosen = next((e for e in excerpts if _SNIP_OPEN in e), excerpts[0])
    return " ".join(chosen.split()).replace(_SNIP_OPEN, ">>").replace(_SNIP_CLOSE, "<<")


def fts_search_hits(
    db_path: Path,
    query: str,
    level: int | None = None,
    max_results: int = 20,
    node_type: str | None = None,
    scope: str | None = None,
    tag: str | None = None,
    *,
    prefix: str | Iterable[str] | None = None,
    exclude_prefix: str | Iterable[str] | None = None,
    exclude_ids: Collection[str] | None = None,
    snippet: bool = False,
    frozen_doc_ids: Collection[str] | None = None,
) -> SearchHits:
    """Full-text search over level_1 and level_2, ranked first and broadening only when nothing matches.

    Stage 1 is FTS5, in BM25 rank order, joined to ``nodes`` so every filter
    applies before the count.  Bare terms FTS5 would reject (``step-4``) are
    quoted first (:func:`quote_fts_terms`); a query FTS5 still rejects is
    reported in ``fts_error`` and the LIKE stages answer it.  When stage 1
    yields no results -- nothing matched, the filters removed every match,
    or the query was rejected -- two LIKE stages follow:
      Stage 2 -- AND: every word appears (precise, unranked).
      Stage 3 -- OR: any word appears (broad, last resort, capped at 10);
      skipped when *tag* is given.
    Every stage applies the same filters to the whole match condition.

    Args:
        db_path: Path to the axiom-graph DB.
        query: The search string (FTS5 syntax: phrases, ``OR``, ``NOT``, ``*``).
        level: ``1`` or ``2`` searches only that column; ``None`` both.
        max_results: Most nodes returned.  ``like_or`` results are further
            capped at ``min(max_results, 10)`` because that mode is low-confidence.
        node_type: If given, only nodes of this type.  Must name a
            :class:`~axiom_graph.ontology.NodeType` member; this is a
            structural type, not a source filter -- use ``scope='docs'``.
        scope: ``'code'`` drops documentation nodes, ``'docs'`` keeps only
            them, ``'all'`` / ``None`` keeps everything.
        tag: Only nodes with this tag.
        prefix: Only nodes whose id starts with this prefix (or any of
            these prefixes), with or without the ``project::`` part.
        exclude_prefix: Drop nodes whose id starts with this prefix (or any
            of these), with or without the ``project::`` part.
        exclude_ids: Node ids left out of every stage.
        snippet: Fill ``snippets``: FTS5 ``snippet()`` in stage 1, a window
            around the first matched word in the LIKE stages.
        frozen_doc_ids: Docs whose nodes (the doc node and every id under
            it) are left out of every stage, in SQL before the count and
            the ``LIMIT``.  ``hidden`` then counts the matches left out in
            the first stage that had any: the stage the search would have
            answered at without this filter.  ``None`` (the default)
            filters nothing.

    Returns:
        :class:`SearchHits`.

    Raises:
        ValueError: If ``node_type`` is not a recognised node type.
    """
    if node_type is not None and node_type not in NodeType.__members__:
        raise ValueError(
            f"Unknown node_type {node_type!r}; valid values are: "
            f"{', '.join(NodeType.__members__)}.  node_type is a structural "
            "type, not a source filter -- to search documentation use "
            "scope='docs'."
        )
    base = (node_type, None if scope == "all" else scope, tag, prefix, exclude_prefix, exclude_ids)
    filters, filter_params = _search_filters(*base, frozen_doc_ids)
    # The same filters, but keeping only frozen nodes: what the exclusion hides.
    in_frozen, in_frozen_params = _search_filters(*base)
    clause, clause_params = _frozen_clause(frozen_doc_ids, negate=False)
    in_frozen, in_frozen_params = in_frozen + clause, in_frozen_params + clause_params
    hidden = 0

    def _count_hidden(sql: str, params: list) -> None:
        """Count a stage's frozen matches (*sql* takes the filter as ``{f}``), until a stage has some."""
        nonlocal hidden
        if frozen_doc_ids and not hidden:
            hidden = conn.execute(sql.format(f=in_frozen), params + in_frozen_params).fetchone()[0]

    quoted = quote_fts_terms(query)
    if level == 1:
        fts_query, snippet_cols = f"level_1 : ({quoted})", (1,)
    elif level == 2:
        fts_query, snippet_cols = f"level_2 : ({quoted})", (2,)
    else:
        # The body first, then the summary -- never the id column, which FTS5
        # would otherwise pick whenever the id holds the match.
        fts_query, snippet_cols = quoted, (2, 1)
    snippet_sql = (
        "".join(f", snippet(node_fts, {c}, char(2), char(3), '...', 24) AS snip{c}" for c in snippet_cols)
        if snippet
        else ""
    )

    with _connect(db_path) as conn:
        fts_error: str | None = None
        if quoted.strip():
            matched = "FROM node_fts JOIN nodes n ON n.id = node_fts.id WHERE node_fts MATCH ?"
            joined = matched + filters
            try:
                total = conn.execute(f"SELECT count(*) {joined}", [fts_query, *filter_params]).fetchone()[0]
                _count_hidden(f"SELECT count(*) {matched}{{f}}", [fts_query])
                rows = (
                    conn.execute(
                        f"SELECT n.*{snippet_sql} {joined} ORDER BY node_fts.rank LIMIT ?",
                        [fts_query, *filter_params, max_results],
                    ).fetchall()
                    if total
                    else []
                )
            except sqlite3.OperationalError as exc:
                logger.debug("fts_search_hits: FTS rejected %r: %s", fts_query, exc)
                fts_error = str(exc)
                total, rows = 0, []
            if rows:
                snippets = {r["id"]: _fts_snippet(r, snippet_cols) for r in rows} if snippet else {}
                return SearchHits([_row_to_node(r) for r in rows], "fts", total, snippets, hidden=hidden)

        tokens = _like_tokens(query)
        if not tokens:
            return SearchHits([], "fts", 0, fts_error=fts_error, hidden=hidden)

        def _like(clauses: str, cap: int, mode: str) -> SearchHits:
            params = [f"%{t}%" for t in tokens for _ in (0, 1)]
            rows = conn.execute(
                f"SELECT n.* FROM nodes n WHERE ({clauses}){filters}", params + filter_params
            ).fetchall()
            _count_hidden(f"SELECT count(*) FROM nodes n WHERE ({clauses}){{f}}", params)
            nodes = [_row_to_node(r) for r in rows[:cap]]
            snippets = {nd.id: _like_snippet(nd, tokens) for nd in nodes} if snippet else {}
            return SearchHits(nodes, mode, len(rows), snippets, fts_error, hidden)

        term = "(n.level_1 LIKE ? OR n.level_2 LIKE ?)"
        hits = _like(" AND ".join([term] * len(tokens)), max_results, "like_and")
        if hits.nodes or tag:
            return hits
        # Capped harder than the other stages: a broad OR over common words is
        # low-confidence, and hundreds of rows add noise rather than signal.
        return _like(" OR ".join([term] * len(tokens)), min(max_results, 10), "like_or")


def fts_search(
    db_path: Path,
    query: str,
    level: int | None = None,
    max_results: int = 20,
    node_type: str | None = None,
    scope: str | None = None,
    tag: str | None = None,
) -> tuple[list[AxiomNode], str, int]:
    """Full-text search returning ``(nodes, mode, total_found)``; see :func:`fts_search_hits`.

    ``mode`` is one of ``"fts"``, ``"like_and"``, ``"like_or"``;
    ``total_found`` is the count before the ``max_results`` cap.

    Raises:
        ValueError: If ``node_type`` is not a recognised node type.
    """
    hits = fts_search_hits(db_path, query, level, max_results, node_type, scope, tag)
    return hits.nodes, hits.mode, hits.total


def exact_id_matches(
    db_path: Path,
    queries: list[str],
    node_type: str | None = None,
    scope: str | None = None,
    tag: str | None = None,
    *,
    prefix: str | Iterable[str] | None = None,
    exclude_prefix: str | Iterable[str] | None = None,
    frozen_doc_ids: Collection[str] | None = None,
) -> ExactMatches:
    """The node ids each query names exactly, as a full id or as a slug, case-insensitively.

    A query names a node when it equals the node's id, the part after its
    last ``::`` (a section's dot-path, a function's name), or the last
    ``.`` / ``/`` segment of that part (``step-4`` names ``...::setup.step-4``;
    ``getting-started`` names ``...::docs/getting-started``).  The ids are read
    once, filtered as a search filters them.

    Args:
        db_path: Path to the axiom-graph DB.
        queries: The queries, as given.
        node_type: Only nodes of this type.
        scope: ``'code'`` / ``'docs'`` / ``'all'`` / ``None``, as in :func:`fts_search_hits`.
        tag: Only nodes with this tag.
        prefix: Only ids under this prefix (or these prefixes).
        exclude_prefix: Drop ids under this prefix (or these prefixes).
        frozen_doc_ids: Docs whose nodes are left out, in SQL; a second
            read driven by those docs' nodes counts what each query lost.
            ``None`` (the default) filters nothing.

    Returns:
        :class:`ExactMatches`: query -> the ids it names, sorted (every
        query a key), and query -> the count the frozen filter hid.
    """
    keys = {q: q.strip().strip('"').lower() for q in queries}
    wanted = {k for k in keys.values() if k}
    base = (node_type, None if scope == "all" else scope, tag, prefix, exclude_prefix, None)
    filters, params = _search_filters(*base, frozen_doc_ids)

    def _names(rows) -> dict[str, set[str]]:
        by_key: dict[str, set[str]] = {}
        for (node_id,) in rows:
            low = node_id.lower()
            tail = low.rsplit("::", 1)[-1]
            names = {low, tail, re.split(r"[./]", tail)[-1]}
            for name in names & wanted:
                by_key.setdefault(name, set()).add(node_id)
        return by_key

    with _connect(db_path) as conn:
        by_key = _names(conn.execute(f"SELECT n.id FROM nodes n WHERE 1 = 1{filters}", params))
        hidden_by_key: dict[str, set[str]] = {}
        if frozen_doc_ids:
            # Driven by the frozen set: the rows the exclusion above dropped.
            in_frozen, frozen_params = _frozen_clause(frozen_doc_ids, negate=False)
            base_sql, base_params = _search_filters(*base)
            sql = f"SELECT n.id FROM nodes n WHERE 1 = 1{in_frozen}{base_sql}"
            hidden_by_key = _names(conn.execute(sql, frozen_params + base_params))
    hidden_ids = {q: sorted(hidden_by_key[k]) for q, k in keys.items() if hidden_by_key.get(k)}
    return ExactMatches(
        {q: sorted(by_key.get(k, ())) for q, k in keys.items()},
        {q: len(ids) for q, ids in hidden_ids.items()},
        hidden_ids,
    )


def index_doc_sections_fts(db_path: Path, locations: Iterable[str] | None = None) -> int:
    """Re-sync node_fts entries for every DocJSON section node, or for those in *locations*.

    Sections are first-class ``nodes`` rows, so this is a pure FTS refresh
    from the canonical ``level_1`` / ``level_2`` columns.  It never creates
    node rows — a purged section therefore stays purged (the legacy
    resurrection branch that re-inserted nodes from orphaned
    ``doc_sections`` rows is retired with that table).

    The refresh is deliberately issued as one bulk ``DELETE`` plus one
    ``executemany`` rather than a statement pair per section.  ``node_fts`` is
    an FTS5 virtual table, and FTS5 cannot carry a secondary index on a
    column, so ``DELETE FROM node_fts WHERE id = ?`` has no index to use and
    degrades to a full scan of the FTS table.  Issuing one such delete per
    section makes the pass quadratic in the number of sections and turns it
    into the dominant cost of a build; the bulk form scans once.

    A build passes the doc files it parsed: the sections of every other
    file are as the last re-sync left them, so the FTS rows equal a whole
    re-sync's.  An empty *locations* re-syncs nothing.

    Args:
        db_path: Path to the axiom-graph DB file.
        locations: Re-sync only the sections stored at these files; every
            section when ``None``.

    Returns:
        Number of doc sections indexed.
    """
    if locations is not None:
        locs = sorted(set(locations))
        if not locs:
            return 0
        count = 0
        with _connect(db_path) as conn:
            for start in range(0, len(locs), 500):
                chunk = locs[start : start + 500]
                in_locs = f"location IN ({','.join('?' * len(chunk))})"
                sections = conn.execute(
                    f"SELECT id, level_1, level_2 FROM nodes WHERE {_SECTION_FILTER_SQL} AND {in_locs}", chunk
                ).fetchall()
                if not sections:
                    continue
                conn.execute(
                    f"DELETE FROM node_fts WHERE id IN (SELECT id FROM nodes WHERE {_SECTION_FILTER_SQL} AND {in_locs})",
                    chunk,
                )
                conn.executemany(
                    "INSERT INTO node_fts (id, level_1, level_2) VALUES (?, ?, ?)",
                    [(sec["id"], sec["level_1"] or "", sec["level_2"] or "") for sec in sections],
                )
                count += len(sections)
        return count
    with _connect(db_path) as conn:
        sections = conn.execute(f"SELECT id, level_1, level_2 FROM nodes WHERE {_SECTION_FILTER_SQL}").fetchall()
        # Subquery rather than an ``IN (?, ?, ...)`` parameter list so the
        # statement stays within SQLITE_MAX_VARIABLE_NUMBER at any doc count.
        conn.execute(f"DELETE FROM node_fts WHERE id IN (SELECT id FROM nodes WHERE {_SECTION_FILTER_SQL})")
        conn.executemany(
            "INSERT INTO node_fts (id, level_1, level_2) VALUES (?, ?, ?)",
            [(sec["id"], sec["level_1"] or "", sec["level_2"] or "") for sec in sections],
        )
    return len(sections)


__all__ = [
    "get_tags_bulk_conn",
    "locations_of_conn",
    # Doc ID helpers
    "all_doc_ids",
    "get_doc_ids_by_filepath",
    "DOCJSON_SECTION_SEP",
    # Edges between a doc and the rest of the graph
    "is_doc_member",
    "DocEdges",
    "doc_edges",
    # Doc delete
    "delete_doc_by_id",
    # Renames
    "record_doc_rename",
    "record_doc_rename_conn",
    "rekey_doc_identity",
    "RekeyCounts",
    "record_code_rename",
    "record_code_rename_conn",
    # Upserts + reads
    "upsert_doc",
    "get_doc_sections",
    "list_docs",
    "list_all_doc_sections",
    "get_long_sections",
    "DOC_SECTION_LONG_THRESHOLD",
    "split_section_id",
    "query_doc_sections_by_tags",
    "get_tagged_doc_doc_edges",
    "get_tagged_doc_doc_edges_conn",
    "get_doc_ids_with_tags",
    "get_section_doc_id_map",
    # Move / location
    "move_doc",
    "get_all_doc_file_paths",
    "get_all_node_locations",
    "distinct_locations_conn",
    "get_section_statuses_under_docs_conn",
    "get_doc_rows_under_docs_conn",
    "get_frozen_rows",
    "get_own_drifted_sections_conn",
    # Tags + FTS
    "list_tags",
    "fts_search",
    "fts_search_hits",
    "SearchHits",
    "quote_fts_terms",
    "exact_id_matches",
    "ExactMatches",
    "index_doc_sections_fts",
]
