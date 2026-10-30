"""Hashing scheme 4: DocJSON hashes read the text, never the file's layout.

A section's hash is taken over its narrowly normalised content and a doc's
envelope hash over the doc's canonical form, so the content's storage form,
the file's line ends, indentation and trailing newline never change either.
Any change to the words, a code-fence indent or a heading still does.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from axiom_annotations import workflow

from axiom_graph.docjson.parse import scan_single_json_doc
from axiom_graph.index import doc_content, doc_io
from axiom_graph.models import AxiomNode, hash16
from axiom_graph.scanners.node_hashing import (
    DOCJSON_HASHING,
    HASHING_SCHEME,
    current_node_hash,
    current_node_hashes_for_file,
    docjson_hashing,
)

LONG_PARAGRAPH = (
    "The index keeps one row per section. It hashes the section's text so a later check can tell whether "
    "the text moved on since a reviewer verified it. A layout change must never look like an edit."
)

CODE_BLOCK = "```python\ndef add(a, b):\n    return a + b\n```"


def _doc() -> dict:
    """A doc with a long paragraph, a code fence and a nested section."""
    return {
        "title": "Hash fixture",
        "tags": ["fixture"],
        "sections": [
            {"id": "intro", "heading": "Intro", "content": LONG_PARAGRAPH},
            {
                "id": "usage",
                "heading": "Usage",
                "content": "Call it like this:\n\n" + CODE_BLOCK,
                "sections": [{"id": "notes", "heading": "Notes", "content": "- one\n- two"}],
            },
        ],
    }


def _node(node_id: str, node_type: str, subtype: str, location: str) -> AxiomNode:
    """An indexed-node stand-in whose stored hashes match nothing."""
    return AxiomNode(
        id=node_id,
        node_type=node_type,
        subtype=subtype,
        title=node_id,
        location=location,
        source="json_doc_scanner",
        code_hash="stored",
        desc_hash="stored",
        level_0=node_id,
        level_1=node_id,
    )


NODES = [
    ("proj::docs/fixture", "composite_process", "docjson_doc"),
    ("proj::docs/fixture::intro", "atomic_process", "docjson_section"),
    ("proj::docs/fixture::usage", "atomic_process", "docjson_section"),
    ("proj::docs/fixture::usage.notes", "atomic_process", "docjson_section"),
]


def _hashes(root: Path, file_bytes: bytes) -> dict:
    """Write *file_bytes* as ``docs/fixture.docjson`` and hash it every way the index does.

    Returns:
        ``{"hasher": ..., "single": ..., "scan": ..., "docs_desc_hash": ...}``:
        the batch hasher's output, the single-node hasher's output, the
        scanner's ``(code_hash, desc_hash)`` per node and the doc record's
        ``desc_hash``.
    """
    path = root / "docs" / "fixture.docjson"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(file_bytes)
    nodes = [_node(nid, nt, st, "docs/fixture.docjson") for nid, nt, st in NODES]
    nodes_out, _, doc_recs, _ = scan_single_json_doc(path, root, "proj")
    return {
        "hasher": current_node_hashes_for_file(path, nodes, root),
        "single": {n.id: current_node_hash(n, root) for n in nodes},
        "scan": {n.id: (n.code_hash, n.desc_hash) for n in nodes_out},
        "docs_desc_hash": doc_recs[0]["desc_hash"],
    }


def _old_form_crlf(data: dict) -> bytes:
    """The doc as an old axiom-graph wrote it on Windows: string content, CRLF, no trailing newline."""
    return json.dumps(data, indent=2, ensure_ascii=False).replace("\n", "\r\n").encode("utf-8")


def _canonical(data: dict) -> bytes:
    """The doc in the canonical line layout."""
    return doc_io.dumps_doc_json(data).encode("utf-8")


@workflow(
    purpose="One doc saved in the old single-string form with CRLF and no trailing newline, and in the "
    "canonical line form, has the same section hashes, envelope hash and docs.desc_hash under scheme 4"
)
def test_layout_never_changes_section_or_envelope_hashes(tmp_path):
    """Old string form + CRLF + no trailing newline hashes exactly like the canonical form."""
    data = _doc()
    old = _old_form_crlf(data)
    canonical = _canonical(data)
    assert old != canonical
    assert isinstance(json.loads(canonical)["sections"][0]["content"], list)

    a = _hashes(tmp_path / "a", old)
    b = _hashes(tmp_path / "b", canonical)

    assert a == b
    # Every path agrees with the scanner, and the envelope is not the raw-bytes hash.
    assert a["hasher"] == a["single"] == a["scan"]
    envelope = a["hasher"]["proj::docs/fixture"][0]
    assert a["docs_desc_hash"] == envelope
    assert envelope != hash16(old.decode("utf-8"))
    assert a["hasher"]["proj::docs/fixture::intro"][0] == hash16(LONG_PARAGRAPH)


def test_layout_only_content_differences_hash_alike(tmp_path):
    """CRLF inside content, trailing spaces and extra blank lines do not change a section's hash."""
    clean = _doc()
    messy = _doc()
    messy["sections"][1]["content"] = (
        "\r\n\r\nCall it like this:   \r\n\r\n\r\n" + CODE_BLOCK.replace("\n", "  \r\n") + "\n\n"
    )

    a = _hashes(tmp_path / "a", _canonical(clean))
    b = _hashes(tmp_path / "b", _canonical(messy))

    assert a["hasher"] == b["hasher"]


@pytest.mark.parametrize(
    ("label", "edit"),
    [
        ("one-word edit", lambda d: d["sections"][0].update(content=LONG_PARAGRAPH.replace("later", "future"))),
        (
            "code-fence indent",
            lambda d: d["sections"][1].update(
                content="Call it like this:\n\n" + CODE_BLOCK.replace("    return", "        return")
            ),
        ),
        ("soft wrap", lambda d: d["sections"][0].update(content=LONG_PARAGRAPH.replace(". It", ".\nIt"))),
    ],
)
def test_text_changes_still_change_the_hash(tmp_path, label, edit):
    """A changed word, a code-fence indent or a re-wrapped paragraph changes the section and envelope hash."""
    before = _doc()
    after = _doc()
    edit(after)

    a = _hashes(tmp_path / "a", _canonical(before))["hasher"]
    b = _hashes(tmp_path / "b", _canonical(after))["hasher"]

    changed = {nid for nid in a if a[nid] != b[nid]}
    assert "proj::docs/fixture" in changed, label
    assert len(changed) == 2, (label, changed)


def test_a_heading_edit_changes_only_the_envelope(tmp_path):
    """A heading lives in the doc envelope; the section's content hash stays."""
    before = _doc()
    after = _doc()
    after["sections"][0]["heading"] = "Introduction"

    a = _hashes(tmp_path / "a", _canonical(before))["hasher"]
    b = _hashes(tmp_path / "b", _canonical(after))["hasher"]

    assert {nid for nid in a if a[nid] != b[nid]} == {"proj::docs/fixture"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", ""),
        ("one line", "one line"),
        ("a\r\nb\rc", "a\nb\nc"),
        ("trailing   \nspaces\t", "trailing\nspaces"),
        ("\n\n  \nbody\n\n", "body"),
        ("a\n\n\n\nb", "a\n\nb"),
        ("a\n  \t\nb", "a\n\nb"),
        ("    indented\n  kept", "    indented\n  kept"),
        ("| a | b |\n|---|---|", "| a | b |\n|---|---|"),
        ("wrapped\nparagraph", "wrapped\nparagraph"),
    ],
)
def test_normalize_content_is_narrow(text, expected):
    """Only line ends, trailing whitespace and blank-line runs are normalised; the result is a fixed point."""
    assert doc_content.normalize_content(text) == expected
    assert doc_content.normalize_content(expected) == expected


def test_canonical_doc_text_ignores_key_order_and_content_form():
    """Key order and the content's storage form never change the canonical text; the input is untouched."""
    data = _doc()
    reordered = {"sections": data["sections"], "tags": data["tags"], "title": data["title"]}
    encoded = doc_content.encode_doc(data)
    snapshot = json.dumps(encoded)

    assert doc_content.canonical_doc_text(data) == doc_content.canonical_doc_text(reordered)
    assert doc_content.canonical_doc_text(encoded) == doc_content.canonical_doc_text(data)
    assert json.dumps(encoded) == snapshot


def test_scheme_3_formulas_stay_callable(tmp_path):
    """The registry keeps scheme 3 (raw-text envelope, verbatim content) beside the current scheme 4."""
    assert HASHING_SCHEME == "4"
    assert set(DOCJSON_HASHING) >= {"3", "4"}
    assert docjson_hashing() is DOCJSON_HASHING["4"]

    old = _old_form_crlf(_doc())
    path = tmp_path / "docs" / "fixture.docjson"
    path.parent.mkdir(parents=True)
    path.write_bytes(old)
    nodes, _, doc_recs, _ = scan_single_json_doc(path, tmp_path, "proj", hashing_scheme="3")
    by_id = {n.id: n for n in nodes}

    # Scheme 3 hashed the text as read (universal newlines), as the scanner reads it.
    raw = path.read_text(encoding="utf-8")
    assert by_id["proj::docs/fixture"].code_hash == hash16(raw) == doc_recs[0]["desc_hash"]
    assert by_id["proj::docs/fixture::usage"].code_hash == hash16(_doc()["sections"][1]["content"])
    assert docjson_hashing("3").envelope(raw, None) == hash16(raw)


def test_docjson_formulas_follow_the_hashing_scheme():
    """The scheme the DocJSON formulas run under is the hashing scheme, and it has recorded formulas."""
    from axiom_graph.scanners import node_hashing

    assert node_hashing._CURRENT_DOCJSON_SCHEME == HASHING_SCHEME
    assert HASHING_SCHEME in DOCJSON_HASHING
    assert docjson_hashing() is DOCJSON_HASHING[HASHING_SCHEME]


def test_an_unparseable_docjson_file_falls_back_to_its_raw_text(tmp_path):
    """A doc file that is not JSON still gets an envelope hash (its raw text), so it reads as changed."""
    path = tmp_path / "docs" / "broken.docjson"
    path.parent.mkdir(parents=True)
    path.write_text('{"title": "Broken", ', encoding="utf-8")
    node = _node("proj::docs/broken", "composite_process", "docjson_doc", "docs/broken.docjson")

    assert current_node_hashes_for_file(path, [node], tmp_path)[node.id] == (
        hash16('{"title": "Broken", '),
        hash16('{"title": "Broken", '),
    )
