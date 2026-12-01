"""Parse work of a build's doc stamp check.

A build that indexes tool-written DocJSON files checks each section's stamp
against the code it links.  The linked code file is read and hashed once per
build, however many doc files link it.  Work counts, never wall clock.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from axiom_annotations import workflow

from axiom_graph.config import db_path_for
from axiom_graph.docjson.api import axiom_graph_update_section, axiom_graph_write_doc
from axiom_graph.lifecycle.api import build_index
from axiom_graph.scanners import node_hashing

CODE_ID = "proj::src.mod::foo"
SECTIONS = 2


def _project(root: Path) -> Path:
    """A project with one code file holding ``foo``, built once."""
    root.mkdir()
    (root / "axiom-graph.toml").write_text('[axiom_graph]\nproject_id = "proj"\n', encoding="utf-8")
    (root / "docs").mkdir()
    src = root / "src"
    src.mkdir()
    (src / "mod.py").write_text("def foo():\n    return 0\n", encoding="utf-8")
    db_path = db_path_for(root)
    build_index(db_path, root)
    return db_path


def _doc(d: int) -> dict:
    return {
        "id": f"d{d}",
        "title": f"D{d}",
        "sections": [
            {"id": f"s{i}", "heading": f"S{i}", "content": f"About foo, part {i}.", "links": [{"node_id": CODE_ID}]}
            for i in range(SECTIONS)
        ],
    }


def _tool_stamp_rows(db_path: Path) -> int:
    """How many history rows name a tool-stamp verification of a doc section."""
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM node_history WHERE node_id LIKE 'proj::docs/d%::s%' AND meta LIKE '%tool_stamp%'"
        ).fetchone()[0]
    finally:
        conn.close()


def _parses_for_checkout(tmp_path: Path, k: int, monkeypatch: pytest.MonkeyPatch) -> int:
    """Build an index of *k* tool-written docs that an earlier tool write is checked back out over.

    Each doc is written through the tools, rewritten through the tools, and
    then its first version is put back on disk (a checkout of an earlier
    commit), so the next build finds every section's text changed under a
    valid stamp and verifies it.  Returns how many times that build hashed
    ``src/mod.py`` for the stamp check.
    """
    root = tmp_path / f"k{k}"
    db_path = _project(root)
    first: dict[Path, str] = {}
    for d in range(k):
        assert "Wrote" in axiom_graph_write_doc(str(root), _doc(d))
        path = root / "docs" / f"d{d}.docjson"
        first[path] = path.read_text(encoding="utf-8")
        for i in range(SECTIONS):
            res = axiom_graph_update_section(str(root), f"proj::docs/d{d}::s{i}", content=f"Foo, revised {i}.")
            assert "Updated" in res, res
    for path, text in first.items():
        path.write_text(text, encoding="utf-8", newline="")
        stat = path.stat()
        os.utime(path, (stat.st_atime, stat.st_mtime + 5))
    before = _tool_stamp_rows(db_path)

    calls: list[Path] = []
    real = node_hashing.current_node_hashes_for_file

    def spy(abs_path, nodes, project_root, **kwargs):
        calls.append(Path(abs_path))
        return real(abs_path, nodes, project_root, **kwargs)

    monkeypatch.setattr(node_hashing, "current_node_hashes_for_file", spy)
    summary = build_index(db_path, root)
    monkeypatch.setattr(node_hashing, "current_node_hashes_for_file", real)
    assert len(summary.stamp_verified) == k * SECTIONS, "the build verifies every section from its stamp"
    assert _tool_stamp_rows(db_path) - before == k * SECTIONS
    code = (root / "src" / "mod.py").resolve()
    return sum(1 for p in calls if p.resolve() == code)


@workflow(
    purpose="A build's stamp check hashes a code file the same number of times whether one or four doc files link it"
)
def test_the_stamp_check_parses_a_linked_code_file_once_however_many_docs_link_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = _parses_for_checkout(tmp_path, 1, monkeypatch)
    four = _parses_for_checkout(tmp_path, 4, monkeypatch)
    assert one == four >= 1


def _parses_for_drift_sweep(tmp_path: Path, k: int, monkeypatch: pytest.MonkeyPatch) -> int:
    """Run the drift sweep over *k* tool-written docs whose sections are stored own-drifted.

    The sections' rows are set CONTENT_UPDATED, as a build that indexed the
    files without adopting their stamps leaves them, and the files keep their
    valid stamps.  Returns how many times the sweep hashed ``src/mod.py``.
    """
    from axiom_graph.index import doc_stamps

    root = tmp_path / f"sweep{k}"
    db_path = _project(root)
    for d in range(k):
        assert "Wrote" in axiom_graph_write_doc(str(root), _doc(d))
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute("UPDATE nodes SET own_status = 'CONTENT_UPDATED' WHERE id LIKE 'proj::docs/d%::s%'")
    conn.close()

    calls: list[Path] = []
    real = node_hashing.current_node_hashes_for_file

    def spy(abs_path, nodes, project_root, **kwargs):
        calls.append(Path(abs_path))
        return real(abs_path, nodes, project_root, **kwargs)

    monkeypatch.setattr(node_hashing, "current_node_hashes_for_file", spy)
    result = doc_stamps.adopt_drifted_stamps(db_path, root)
    monkeypatch.setattr(node_hashing, "current_node_hashes_for_file", real)
    assert len(result.verified) == k * SECTIONS, "the sweep adopts every section's valid stamp"
    code = (root / "src" / "mod.py").resolve()
    return sum(1 for p in calls if p.resolve() == code)


@workflow(
    purpose="The drift sweep that adopts valid stamps hashes a code file the same number of times whether one or "
    "four doc files link it"
)
def test_the_drift_sweep_parses_a_linked_code_file_once_however_many_docs_link_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = _parses_for_drift_sweep(tmp_path, 1, monkeypatch)
    four = _parses_for_drift_sweep(tmp_path, 4, monkeypatch)
    assert one == four >= 1
