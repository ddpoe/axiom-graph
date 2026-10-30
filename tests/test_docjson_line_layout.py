"""Line-based DocJSON content: both storage forms read alike, and a sentence edit is a one-line diff.

All calls enter through the api functions production callers use
(``axiom_graph.docjson.api``, ``axiom_graph.query.mcp_tools``,
``axiom_graph.lifecycle.api``).
"""

from __future__ import annotations

import difflib
import json
from pathlib import Path

from axiom_annotations import Step, workflow

from axiom_graph.docjson.api import (
    axiom_graph_patch_section,
    axiom_graph_read_doc,
    axiom_graph_update_section,
    axiom_graph_write_doc,
)
from axiom_graph.index import db, doc_content, doc_stamps
from axiom_graph.index.paths import db_path as _db_path
from axiom_graph.lifecycle.api import build_index
from axiom_graph.query.mcp_tools import axiom_graph_search

DOC_ID = "proj::docs/guide"

_PARAGRAPH = (
    "The indexer walks every docs root and records each section as a node. "
    "Sections keep their links to the code they describe. "
    "A stale link shows up in the next check."
)

_CONTENTS = {
    "intro": "Short intro.",
    "body": _PARAGRAPH + "\n\n- **Owner.** ops\n- a list item\n\n```\ncode. Block\n```\n",
    "crlf": "Line one.\r\nLine two.  Two spaces.",
}


def _project(root: Path) -> Path:
    """Create an empty project with a docs root."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "axiom-graph.toml").write_text('[axiom_graph]\nproject_id = "proj"\n', encoding="utf-8")
    (root / "docs").mkdir()
    return root


def _stamped_doc() -> dict:
    """The test doc with logical (string) content and a valid stamp on every section."""
    sections = []
    for sid, text in _CONTENTS.items():
        sec = {"id": sid, "heading": sid.title(), "content": text}
        sec[doc_stamps.STAMP_KEY] = doc_stamps.make_stamp(sec, {})
        sections.append(sec)
    return {"title": "Guide", "tags": ["guide"], "sections": sections}


def _section_rows(root: Path) -> dict[str, tuple]:
    """Each section's (level_2, code_hash, desc_hash) as indexed."""
    with db._connect(_db_path(str(root))) as conn:
        nodes = db.get_nodes_conn(conn, [f"{DOC_ID}::{sid}" for sid in _CONTENTS])
    return {nid: (n.level_2, n.code_hash, n.desc_hash) for nid, n in nodes.items()}


@workflow(
    purpose="A doc stored in the old single-string form and in canonical line form reads, indexes and stamps the same"
)
def test_old_and_canonical_forms_read_identically(tmp_path):
    """read_doc output, search hits, section hashes and stamp states match across both forms."""
    old = _project(tmp_path / "old")
    new = _project(tmp_path / "new")
    doc = _stamped_doc()

    口 = Step(step_num=1, name="Write both forms", purpose="Old form: plain json.dumps; canonical: dumps_doc_json")
    (old / "docs" / "guide.docjson").write_text(json.dumps(doc, indent=2), encoding="utf-8", newline="\n")
    from axiom_graph.index.doc_io import dumps_doc_json  # noqa: PLC0415

    canonical = dumps_doc_json(doc)
    (new / "docs" / "guide.docjson").write_text(canonical, encoding="utf-8", newline="\n")
    on_disk = json.loads(canonical)["sections"][1]["content"]
    assert isinstance(on_disk, list) and isinstance(on_disk[0], list), "the long paragraph is stored as sentences"

    口 = Step(step_num=2, name="Index both", purpose="Build each project")
    for root in (old, new):
        build_index(_db_path(str(root)), root)

    口 = Step(step_num=3, name="Compare", purpose="read_doc, search, section rows and stamp states are identical")
    assert axiom_graph_read_doc(str(old), DOC_ID) == axiom_graph_read_doc(str(new), DOC_ID)
    for query in ("Sections keep their links", '"record each section as a node. Sections keep"', "Owner"):
        assert axiom_graph_search(str(old), query) == axiom_graph_search(str(new), query)
        assert DOC_ID + "::body" in axiom_graph_search(str(new), query)
    assert _section_rows(old) == _section_rows(new)
    for root in (old, new):
        dicts = doc_stamps.load_section_dicts(root / "docs" / "guide.docjson")
        assert {dot: sec["content"] for dot, sec in dicts.items()} == _CONTENTS
        assert {dot: doc_stamps.stamp_state(sec) for dot, sec in dicts.items()} == dict.fromkeys(
            _CONTENTS, doc_stamps.STAMP_VALID
        )


@workflow(purpose="Changing one sentence of a long paragraph through update_section changes one line of the file")
def test_one_sentence_edit_is_a_one_line_diff(tmp_path):
    """A doc written by the tools diffs only the edited sentence; patch_section matches across sentence splits."""
    root = _project(tmp_path / "p")
    build_index(_db_path(str(root)), root)
    path = root / "docs" / "guide.docjson"

    口 = Step(step_num=1, name="Write the doc", purpose="write_doc with a long multi-sentence paragraph")
    doc = {
        "id": "guide",
        "title": "Guide",
        "sections": [{"id": s, "heading": s.title(), "content": t} for s, t in _CONTENTS.items()],
    }
    assert not axiom_graph_write_doc(str(root), doc_json=json.dumps(doc)).startswith("ERROR")
    before = path.read_text(encoding="utf-8").splitlines()

    口 = Step(step_num=2, name="Edit one sentence", purpose="update_section with one sentence changed")
    edited = _CONTENTS["body"].replace("keep their links", "keep all of their links")
    assert not axiom_graph_update_section(str(root), f"{DOC_ID}::body", content=edited).startswith("ERROR")
    after = path.read_text(encoding="utf-8").splitlines()

    口 = Step(step_num=3, name="Diff", purpose="Exactly one line removed and one added, outside the stamp")
    changed = [
        line
        for line in difflib.unified_diff(before, after, lineterm="", n=0)
        if line[:1] in "+-" and not line.startswith(("+++", "---")) and '"hash"' not in line
    ]
    assert changed == [
        '-          "Sections keep their links to the code they describe.",',
        '+          "Sections keep all of their links to the code they describe.",',
    ]

    口 = Step(step_num=4, name="Patch across a split", purpose="old_string spanning two stored sentences matches")
    result = axiom_graph_patch_section(
        str(root), f"{DOC_ID}::body", old_string="as a node. Sections keep", new_string="as a node. All sections keep"
    )
    assert not result.startswith("ERROR"), result
    data = doc_content.read_doc_json(path)
    assert "as a node. All sections keep all of their links" in data["sections"][1]["content"]


def test_write_tools_accept_line_array_content(tmp_path):
    """update_section and write_doc take content in the on-disk line layout and store the logical text."""
    root = _project(tmp_path / "p")
    build_index(_db_path(str(root)), root)
    doc = {
        "id": "guide",
        "title": "Guide",
        "sections": [{"id": "a", "heading": "A", "content": ["one", ["Two.", "Three."]]}],
    }
    assert not axiom_graph_write_doc(str(root), doc_json=doc).startswith("ERROR")
    assert "one\nTwo. Three." in axiom_graph_read_doc(str(root), DOC_ID)
    out = axiom_graph_update_section(str(root), f"{DOC_ID}::a", content=["x", "y"])
    assert not out.startswith("ERROR"), out
    assert doc_content.read_doc_json(root / "docs" / "guide.docjson")["sections"][0]["content"] == "x\ny"
    bad = axiom_graph_update_section(str(root), f"{DOC_ID}::a", content=["x", 3])
    assert bad.startswith("ERROR") and "content" in bad
