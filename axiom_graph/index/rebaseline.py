"""Re-stamp DocJSON hashes when the hashing scheme moves forward.

A new hashing scheme changes the hash of DocJSON sections and envelopes
whose text did not change.  Without a re-stamp, the first pass under the new
scheme would compare new hashes with old baselines and flag every doc.

:func:`rebaseline_doc_hashes` applies one rule per node, keyed on the scheme
its baseline matches:

* baseline equals the node's hash under the new scheme: already current;
* baseline equals the node's hash under the old scheme (its text is
  unchanged): re-stamped;
* neither: the node was already drifting and stays flagged.

Whatever the case, every stored copy of the node's old-scheme hash (its
baseline and live hashes, its ``docs`` record, its verification snapshot and
every receipt naming it) is replaced with its new-scheme hash, in one
transaction.  A copy taken at other content is left alone.  Statuses are not
written: the pass that follows computes them.  The rule is idempotent, and it
heals an index an older package's pass touched in between (a pass never
moves baselines).
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from axiom_annotations import Step, task

from axiom_graph.index import db

logger = logging.getLogger(__name__)


@dataclass
class RestampCounts:
    """What one re-stamp did.

    Attributes:
        from_scheme: The hashing scheme the index was stamped under.
        to_scheme: The running package's hashing scheme.
        restamped: Nodes whose baseline matched their old-scheme hash.
        current: Nodes whose baseline already matched their new-scheme hash.
        flagged: Nodes whose baseline matched neither (already drifting, or
            their file or section is gone); left as they were.
        values_changed: Stored hash values rewritten.
        heal: The run healed an index already on *to_scheme* (an older
            package wrote some docs after the upgrade), not the upgrade.
    """

    from_scheme: str
    to_scheme: str
    restamped: int = 0
    current: int = 0
    flagged: int = 0
    values_changed: int = 0
    heal: bool = False

    def line(self) -> str:
        """Return the one count line ``build`` and ``check`` report."""
        if self.heal:
            return (
                f"hashing scheme {self.to_scheme} heal: re-stamped {self.restamped} doc node(s) an older "
                f"axiom-graph (scheme {self.from_scheme}) wrote after the upgrade; their text is unchanged"
            )
        return (
            f"hashing scheme {self.from_scheme} -> {self.to_scheme}: re-stamped {self.restamped} doc node(s) "
            f"whose text is unchanged, {self.current} already current, {self.flagged} already drifting (left flagged)"
        )


def stored_hashing_scheme(stamp: str | None) -> str | None:
    """Return the hashing part of a stored scheme stamp (``h4.r3.c...`` -> ``"4"``), or ``None``."""
    if not stamp:
        return None
    head = stamp.split(".", 1)[0]
    return head[1:] if head.startswith("h") and len(head) > 1 else None


def stored_hashing_scheme_conn(conn) -> str | None:
    """Return the hashing scheme an index's stored scheme stamp names, read on *conn*; ``None`` without one."""
    try:
        stamp = db.get_index_meta_conn(conn, db.STALENESS_SCHEME_META_KEY)
    except Exception as exc:  # noqa: BLE001 -- an index without index_meta has no stamp
        logger.warning("re-stamp: cannot read the index's scheme stamp, treating it as unstamped: %s", exc)
        return None
    return stored_hashing_scheme(stamp)


def needs_rebaseline(stored_scheme: str | None, current_scheme: str) -> bool:
    """Whether an index stamped under *stored_scheme* is re-stamped before a pass under *current_scheme*.

    Only an upgrade from a scheme with recorded DocJSON formulas: no stamp
    (a new index), a newer stamp (an older package ran last) or a scheme
    with no formulas leaves the hashes alone.
    """
    from axiom_graph.scanners.node_hashing import DOCJSON_HASHING  # noqa: PLC0415

    if stored_scheme is None or stored_scheme == current_scheme:
        return False
    if stored_scheme not in DOCJSON_HASHING or current_scheme not in DOCJSON_HASHING:
        return False
    try:
        return int(stored_scheme) < int(current_scheme)
    except ValueError:
        return False


def _docs_roots(project_root: Path) -> list[Path]:
    """The configured docs roots, absolute, in config order."""
    from axiom_graph.config import AxiomGraphConfig  # noqa: PLC0415

    try:
        cfg = AxiomGraphConfig.load(project_root)
        entries = cfg.scan.docs_dirs or ["docs"]
    except Exception as exc:  # noqa: BLE001 -- an unreadable config: the scanner's fallback
        logger.warning("re-stamp: cannot load the config of %s, using docs/ as the docs root: %s", project_root, exc)
        entries = ["docs"]
    return [Path(e) if Path(e).is_absolute() else project_root / e for e in entries]


def _file_hashes(abs_path: Path, project_root: Path, project_id: str, roots: list[Path], scheme: str) -> dict[str, str]:
    """``{node_id: hash}`` for the doc and section nodes of one DocJSON file under *scheme*."""
    from axiom_graph.docjson.parse import scan_single_json_doc  # noqa: PLC0415

    docs_dir = next((r for r in roots if abs_path.is_relative_to(r)), None)
    nodes, _edges, _docs, _secs = scan_single_json_doc(
        abs_path, project_root, project_id, docs_dir=docs_dir, hashing_scheme=scheme
    )
    return {n.id: n.code_hash for n in nodes}


@task(
    purpose="Re-stamp DocJSON section and envelope hashes from an older hashing scheme: per node, leave a baseline "
    "at the new scheme's hash, re-stamp one at the old scheme's hash, leave any other flagged; replace every stored "
    "copy of the old hash (baseline and live hashes, docs record, verification snapshot, receipts) in one transaction",
    inputs="db_path, project_root, the stored and the running hashing scheme",
    outputs="RestampCounts: re-stamped, already current, already drifting, values rewritten",
)
def rebaseline_doc_hashes(
    db_path: Path,
    project_root: Path,
    from_scheme: str,
    to_scheme: str,
    *,
    locations: Collection[str] | None = None,
    heal: bool = False,
) -> RestampCounts:
    """Re-stamp the DocJSON hashes of an index stamped under *from_scheme* to *to_scheme*.

    Markdown documents hash alike in every scheme and are skipped.  Each
    DocJSON file is scanned under both schemes; a file that cannot be read
    or parsed leaves its nodes as they are (counted as drifting: the pass
    flags them as before).

    Args:
        db_path: Path to the axiom-graph DB.
        project_root: Project root directory.
        from_scheme: The scheme the index's stored hashes were taken under.
        to_scheme: The running package's scheme.
        locations: Only the doc files at these project-relative locations
            (the heal of an older package's writes); ``None`` for every doc.
        heal: This is the heal, not the upgrade: the counts read as the
            heal, and the count line is logged only when a value changed.

    Returns:
        :class:`RestampCounts`.
    """
    project_root = Path(project_root).resolve()
    counts = RestampCounts(from_scheme, to_scheme, heal=heal)

    口 = Step(
        step_num=1,
        name="Read the doc nodes",
        purpose="Every document and section node's id, file and baseline, grouped by file; Markdown files are skipped",
    )
    with db._connect(db_path) as conn:
        rows = db.get_doc_hash_rows_conn(conn, locations)
    by_location: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        if Path(row["location"]).suffix.lower() == ".md":
            continue
        by_location.setdefault(row["location"], []).append((row["id"], row["code_hash"]))

    口 = Step(
        step_num=2,
        name="Hash every doc file under both schemes",
        purpose="Scan each file under the old and the new scheme and sort each node by the scheme its baseline "
        "matches; collect (node, old hash, new hash) wherever the two differ",
    )
    roots = _docs_roots(project_root)
    rewrites: list[tuple[str, str, str]] = []
    for location, entries in by_location.items():
        abs_path = project_root / location
        project_id = entries[0][0].split("::", 1)[0]
        try:
            old = _file_hashes(abs_path, project_root, project_id, roots, from_scheme)
            new = _file_hashes(abs_path, project_root, project_id, roots, to_scheme)
        except Exception as exc:  # noqa: BLE001 -- unreadable or malformed: the pass flags it as before
            logger.warning("re-stamp: cannot scan %s, its %d node(s) left as they are: %s", location, len(entries), exc)
            counts.flagged += len(entries)
            continue
        for node_id, baseline in entries:
            old_hash, new_hash = old.get(node_id), new.get(node_id)
            if new_hash is not None and baseline == new_hash:
                counts.current += 1
            elif old_hash is not None and baseline == old_hash:
                counts.restamped += 1
            else:
                counts.flagged += 1
            if old_hash and new_hash and old_hash != new_hash:
                rewrites.append((node_id, old_hash, new_hash))

    口 = Step(
        step_num=3,
        name="Rewrite every stored copy of the old hashes",
        purpose="One transaction: each copy holding a node's old-scheme hash takes its new-scheme hash; statuses "
        "are left to the pass that follows",
    )
    with db._connect(db_path) as conn:
        counts.values_changed = db.restamp_hashes_conn(conn, rewrites)
    if not heal or counts.values_changed:
        logger.info("staleness refresh: %s", counts.line())
    return counts


__all__ = [
    "RestampCounts",
    "needs_rebaseline",
    "rebaseline_doc_hashes",
    "stored_hashing_scheme",
    "stored_hashing_scheme_conn",
]
