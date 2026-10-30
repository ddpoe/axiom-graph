"""Behavioural tests for the cross-doc batch forms of the section write tools.

``update_section`` / ``patch_section`` (``edits=[...]``), ``add_section``
(``sections=[...]``), ``delete_section`` (``section_ids=[...]``) and
``add_link`` / ``delete_link`` (``links=[...]``) share one engine.  A batch applies section changes across docs in one call: every item is checked
first, then each touched file is written and re-indexed once.  It leaves the
same files and statuses as the same edits made one call at a time, and an
invalid item, a held lock or a failed file write leaves no file truncated
and, before the write phase, nothing written at all.  All calls enter through
``axiom_graph.docjson.api``.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from axiom_annotations import Step, workflow

import axiom_graph.docjson.api as api
from axiom_graph.index.doc_content import read_doc_json
from axiom_graph.docjson.api import (
    axiom_graph_add_link,
    axiom_graph_add_section,
    axiom_graph_delete_link,
    axiom_graph_delete_section,
    axiom_graph_patch_section,
    axiom_graph_update_section,
    content_hash,
)
from axiom_graph.index import db, doc_io, doc_lock, doc_stamps
from axiom_graph.index.doc_lock import doc_write_lock
from axiom_graph.index.paths import db_path as _db_path
from axiom_graph.lifecycle.api import build_index, compute_check_summary

CODE_ID = "proj::src.mod::foo"
MOD_ID = "proj::src.mod"
GONE_ID = "proj::src.mod::gone"
A = "proj::docs/a"
B = "proj::docs/b"

DOC_A = {
    "title": "A",
    "sections": [
        {"id": "s1", "heading": "S1", "content": "Documents foo.", "links": [{"node_id": CODE_ID}]},
        {"id": "s2", "heading": "S2", "content": "dup dup"},
        {"id": "s3", "heading": "S3", "content": "Third."},
    ],
}
DOC_B = {"title": "B", "sections": [{"id": "t1", "heading": "T1", "content": "Bee."}, {"id": "t2", "heading": "T2"}]}

TOOLS = {"update": axiom_graph_update_section, "patch": axiom_graph_patch_section}
LINK_TOOLS = {"link": axiom_graph_add_link, "unlink": axiom_graph_delete_link}
VERBS = {
    "update": "Updated",
    "patch": "Patched",
    "add": "Added",
    "delete": "Deleted",
    "link": "Added",
    "unlink": "Removed",
}


def _header(tool: str, n: int, docs: int = 2) -> str:
    """The first line of a successful batch reply."""
    return f"{VERBS[tool]} {n} {'link(s)' if tool in LINK_TOOLS else 'section(s)'} in {docs} doc(s)"


def _batch(tool: str, root: Path, items: list) -> str:
    """One batch call of *tool*: add_section takes doc A as its top-level default."""
    items = json.loads(json.dumps(items))
    if tool == "add":
        return axiom_graph_add_section(str(root), A, sections=items)
    if tool == "delete":
        return axiom_graph_delete_section(str(root), section_ids=items)
    if tool in LINK_TOOLS:
        return LINK_TOOLS[tool](str(root), links=items)
    return TOOLS[tool](str(root), edits=items)


def _single(tool: str, root: Path, item) -> str:
    """The single-call form of one batch item."""
    if tool == "add":
        return axiom_graph_add_section(str(root), **{"doc_id": A, **item})
    if tool == "delete":
        return axiom_graph_delete_section(str(root), item)
    if tool in LINK_TOOLS:
        return LINK_TOOLS[tool](str(root), **item)
    return TOOLS[tool](str(root), **item)


def _seed_links(tool: str, root: Path) -> None:
    """delete_link batches need a link in doc B too: B::t2 -> foo, added before the batch."""
    if tool == "unlink":
        res = axiom_graph_add_link(str(root), f"{B}::t2", CODE_ID)
        assert res.startswith("Added 1 link(s)"), res


#: Items of one cross-doc batch per tool.  Two items edit A::s1, the first
#: naming foo as the offender it reconciles; the update batch also renames a
#: section of B and then edits it under its new id.  The add batch nests a
#: section under one it added earlier, in A (the call's default doc), and
#: adds one to B by its own doc_id; the delete batch removes sections of
#: both docs.  The link batch adds links in both docs, repeats A::s1's existing
#: link (skipped) and links a node missing from the index (a warning); the
#: unlink batch removes a link from each doc and names one that is not there.
BATCHES = {
    "link": [
        {"section_id": f"{A}::s2", "node_id": CODE_ID},
        {"section_id": f"{B}::t2", "node_id": CODE_ID},
        {"section_id": f"{A}::s1", "node_id": CODE_ID},
        {"section_id": f"{A}::s3", "node_id": GONE_ID},
    ],
    "unlink": [
        {"section_id": f"{A}::s1", "node_id": CODE_ID},
        {"section_id": f"{B}::t2", "node_id": CODE_ID},
        {"section_id": f"{A}::s2", "node_id": CODE_ID},
    ],
    "add": [
        {"section_id": "n1", "heading": "N1", "content": "New."},
        {"section_id": "n2", "heading": "N2", "content": "Nested under the first.", "parent_id": "n1"},
        {"doc_id": B, "section_id": "u1", "heading": "U1", "content": "After t1.", "after": "t1"},
    ],
    "delete": [f"{A}::s2", f"{B}::t1", f"{A}::s3"],
    "update": [
        {"section_id": f"{A}::s1", "content": "First pass.", "addresses": [CODE_ID]},
        {"section_id": f"{A}::s1", "content": "Second pass.", "expected_hash": content_hash("First pass.")},
        {"section_id": f"{B}::t1", "new_id": "t9"},
        {"section_id": f"{B}::t9", "content": "Renamed."},
    ],
    "patch": [
        {"section_id": f"{A}::s1", "new_string": "one", "anchor": "$", "addresses": [CODE_ID]},
        {"section_id": f"{A}::s1", "new_string": "two", "anchor": "$"},
        {"section_id": f"{B}::t1", "new_string": "Be", "old_string": "Bee"},
    ],
}


def _make_project(root: Path, doc_b: dict = DOC_B, transitive: bool = False) -> Path:
    """Code node foo, docs a and b, built; then foo changes, so A::s1 is LINKED_STALE through it.

    With *transitive*, docs tagged ``consumer`` take LINKED_STALE through the doc sections they link.
    """
    toml = '[axiom_graph]\nproject_id = "proj"\n'
    if transitive:
        toml += '\n[axiom_graph.staleness]\ntransitive_tags = ["consumer"]\n'
    (root / "axiom-graph.toml").write_text(toml, encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "mod.py").write_text("def foo():\n    return 0\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "a.docjson").write_text(json.dumps(DOC_A, indent=2), encoding="utf-8")
    (root / "docs" / "b.docjson").write_text(json.dumps(doc_b, indent=2), encoding="utf-8")
    dbp = _db_path(str(root))
    build_index(dbp, root)
    compute_check_summary(dbp, root)
    time.sleep(0.02)
    (root / "src" / "mod.py").write_text("def foo():\n    return 42\n", encoding="utf-8")
    build_index(dbp, root)
    compute_check_summary(dbp, root)
    return root


@pytest.fixture
def project(tmp_path_factory) -> Path:
    return _make_project(tmp_path_factory.mktemp("batch"))


def _files(root: Path) -> dict[str, bytes]:
    return {name: (root / "docs" / name).read_bytes() for name in ("a.docjson", "b.docjson")}


def _without_stamps(value):
    if isinstance(value, dict):
        return {k: _without_stamps(v) for k, v in value.items() if k != doc_stamps.STAMP_KEY}
    if isinstance(value, list):
        return [_without_stamps(v) for v in value]
    return value


def _indexed_sections(root: Path) -> dict[str, str | None]:
    with db._connect(_db_path(str(root))) as conn:
        rows = conn.execute("SELECT id, level_2 FROM nodes WHERE subtype = 'docjson_section'").fetchall()
    return {r["id"]: r["level_2"] for r in rows}


def _doc_statuses(root: Path) -> dict[str, tuple[str, str]]:
    statuses = compute_check_summary(_db_path(str(root)), root).statuses
    return {nid: s[:2] for nid, s in statuses.items() if nid.startswith(("proj::docs/a", "proj::docs/b"))}


#: Items of each batch that change a doc (the rest are duplicate or missing links).
CHANGED = {"link": 3, "unlink": 2}


@pytest.mark.parametrize("tool", ["update", "patch", "add", "delete", "link", "unlink"])
@workflow(
    purpose="An agent restructuring docs changes sections of two docs in one call -- edits (two of one section, "
    "the second guarded by the first's content hash, one naming the offender it reconciles), patches, new "
    "sections (one nested under another added in the same call), deletions, new links (one a duplicate, one to a "
    "node missing from the index) or removed links (one not there) -- and gets the same files and statuses as the "
    "same changes made one call at a time, with each file saved once"
)
def test_a_cross_doc_batch_matches_the_same_edits_made_one_at_a_time(
    project: Path, tmp_path_factory, monkeypatch, tool: str
):
    twin = _make_project(tmp_path_factory.mktemp("twin"))
    items = BATCHES[tool]
    assert _doc_statuses(project)[f"{A}::s1"][1] == "LINKED_STALE"
    _seed_links(tool, project)
    _seed_links(tool, twin)

    口 = Step(step_num=1, name="Batch", purpose="All items in one call, each touched file saved once")
    real_save, saves = api.save_and_reindex, []
    monkeypatch.setattr(api, "save_and_reindex", lambda *a, **k: saves.append(a[1].name) or real_save(*a, **k))
    res = _batch(tool, project, items)
    monkeypatch.setattr(api, "save_and_reindex", real_save)
    assert res.startswith(_header(tool, CHANGED.get(tool, len(items)))), res
    assert sorted(saves) == ["a.docjson", "b.docjson"], saves

    口 = Step(step_num=2, name="One call per item", purpose="The same changes on a twin project")
    for item in items:
        single = _single(tool, twin, item)
        assert not single.startswith("ERROR"), single

    口 = Step(
        step_num=3,
        name="Compare",
        purpose="Equal files ignoring stamps, equal statuses, per-item lines, and A::s1 cleared by the edits",
    )
    for name in ("a.docjson", "b.docjson"):
        batch_doc = read_doc_json((project / "docs" / name))
        single_doc = read_doc_json((twin / "docs" / name))
        assert _without_stamps(batch_doc) == _without_stamps(single_doc), name
    statuses = _doc_statuses(project)
    assert statuses == _doc_statuses(twin)
    if tool in ("update", "patch"):
        assert statuses[f"{A}::s1"] == ("VERIFIED", "VERIFIED")
        final_s1 = read_doc_json((project / "docs" / "a.docjson"))["sections"][0]["content"]
        assert f"{A}::s1  " in res and f"content_hash: {content_hash(final_s1)}" in res, res
        assert res.count("content_hash:") == len(items)
    elif tool == "add":
        for sid in (f"{A}::n1", f"{A}::n1.n2", f"{B}::u1"):
            assert statuses[sid] == ("VERIFIED", "VERIFIED"), sid
            assert f"  {sid}  content_hash: " in res, res
    elif tool == "link":
        for sid, nid in ((f"{A}::s2", CODE_ID), (f"{B}::t2", CODE_ID), (f"{A}::s3", GONE_ID)):
            assert f"  {sid} -> {nid}" in res, res
        assert "  Skipped 1 duplicate(s)" in res and f"  WARN: node_id not found in index: {GONE_ID}" in res, res
        assert statuses[f"{A}::s3"][1] == "BROKEN_LINK"
        history = db.get_history(_db_path(str(project)), f"{B}::t2")
        assert [h["change_type"] for h in history].count("LINK_ADDED") == 1, history
    elif tool == "unlink":
        assert f"  {A}::s1 -> {CODE_ID}" in res and f"  {B}::t2 -> {CODE_ID}" in res, res
        assert f"  Not found: {A}::s2 -> {CODE_ID}" in res, res
        assert statuses[f"{A}::s1"] == ("VERIFIED", "VERIFIED")
    else:
        assert all(f"  {sid}" in res for sid in items), res
        assert not any(nid.startswith((f"{A}::s2", f"{B}::t1", f"{A}::s3")) for nid in _indexed_sections(project))


@pytest.mark.parametrize(
    ("tool", "bad_item", "named"),
    [
        pytest.param("update", {"section_id": f"{B}::nope", "content": "x"}, "edits[2]", id="unknown-section"),
        pytest.param(
            "update", {"section_id": f"{B}::t1", "content": "x", "expected_hash": "0" * 64}, "edits[2]", id="stale-hash"
        ),
        pytest.param(
            "patch", {"section_id": f"{B}::t1", "new_string": "x", "anchor": "$"}, None, id="valid-last-item-control"
        ),
        pytest.param(
            "patch", {"section_id": f"{A}::s2", "new_string": "x", "old_string": "dup"}, "edits[2]", id="non-unique"
        ),
        pytest.param(
            "update", {"section_id": f"{B}::t1", "content": "x", "addresses": [CODE_ID]}, f"{B}::t1", id="not-offender"
        ),
        pytest.param("add", {"doc_id": B, "section_id": "u1", "heading": "U1"}, None, id="add-valid-control"),
        pytest.param(
            "add", {"doc_id": "proj::docs/nope", "section_id": "x", "heading": "X"}, "sections[2]", id="add-unknown-doc"
        ),
        pytest.param(
            "add", {"doc_id": f"{A}::s1", "section_id": "x", "heading": "X"}, "sections[2]", id="add-section-id-as-doc"
        ),
        pytest.param("add", {"doc_id": B, "section_id": "t1", "heading": "Dup"}, "sections[2]", id="add-colliding"),
        pytest.param("add", {"doc_id": B, "section_id": "x", "colour": "red"}, "sections[2]", id="add-malformed"),
        pytest.param("delete", f"{B}::nope", "section_ids[2]", id="delete-unknown-section"),
        pytest.param("delete", "proj::docs/nope::t1", "section_ids[2]", id="delete-unknown-doc"),
        pytest.param("delete", f"{B}::t2", "deleted earlier", id="delete-already-deleted"),
        pytest.param("link", {"section_id": f"{B}::t1", "node_id": CODE_ID}, None, id="link-valid-control"),
        pytest.param("link", {"section_id": f"{B}::nope", "node_id": CODE_ID}, "links[2]", id="link-unknown-section"),
        pytest.param(
            "link", {"section_id": "proj::docs/nope::t1", "node_id": CODE_ID}, "links[2]", id="link-unknown-doc"
        ),
        pytest.param("link", {"section_id": f"{B}::t1"}, "links[2]", id="link-malformed"),
        pytest.param(
            "link", {"section_id": f"{B}::t1", "node_id": CODE_ID, "kind": "x"}, "links[2]", id="link-extra-key"
        ),
        pytest.param("unlink", {"section_id": f"{A}::s1", "node_id": CODE_ID}, None, id="unlink-valid-control"),
        pytest.param(
            "unlink", {"section_id": f"{B}::nope", "node_id": CODE_ID}, "links[2]", id="unlink-unknown-section"
        ),
        pytest.param(
            "unlink", {"section_id": "proj::docs/nope::t1", "node_id": CODE_ID}, "links[2]", id="unlink-unknown-doc"
        ),
        pytest.param("unlink", {"node_id": CODE_ID}, "links[2]", id="unlink-malformed"),
    ],
)
@workflow(
    purpose="A cross-doc batch whose last item is invalid (unknown doc or section, stale hash, non-unique match, "
    "an address that is no offender, a section id given as a doc, a malformed item) is refused naming that item, "
    "and neither doc's file nor its indexed sections change; the same batch with a valid last item writes both docs"
)
def test_an_invalid_item_anywhere_in_a_batch_writes_nothing(project: Path, tool: str, bad_item, named) -> None:
    """The invalid last item is named, and neither doc's file nor its indexed sections change."""
    first = {
        "update": [{"section_id": f"{A}::s3", "content": "Edited."}, {"section_id": f"{B}::t2", "content": "Edited."}],
        "patch": [
            {"section_id": f"{A}::s3", "new_string": "Edited.", "anchor": "$"},
            {"section_id": f"{B}::t2", "new_string": "Edited.", "anchor": "^"},
        ],
        "add": [{"section_id": "e1", "heading": "E1"}, {"doc_id": B, "section_id": "e2", "heading": "E2"}],
        "delete": [f"{A}::s3", f"{B}::t2"],
        "link": [{"section_id": f"{A}::s3", "node_id": MOD_ID}, {"section_id": f"{B}::t2", "node_id": MOD_ID}],
        "unlink": [{"section_id": f"{B}::t2", "node_id": CODE_ID}, {"section_id": f"{A}::s2", "node_id": CODE_ID}],
    }[tool]
    _seed_links(tool, project)
    files, indexed = _files(project), _indexed_sections(project)
    res = _batch(tool, project, [*first, bad_item])
    if named is None:  # control: the same batch shape with a valid last item writes both docs
        assert res.startswith(_header(tool, 2 if tool == "unlink" else 3)), res
        assert all(_files(project)[n] != files[n] for n in files)
        return
    assert res.startswith("ERROR:") and named in res and "othing was written" in res, res
    if tool in ("add", "delete"):
        assert f"{'sections' if tool == 'add' else 'section_ids'}[2]" in res, res
    assert _files(project) == files
    assert _indexed_sections(project) == indexed


def test_an_add_batch_refuses_a_section_id_as_the_only_doc_of_its_file(project: Path) -> None:
    """The only item for doc B names a section of B as its doc_id: no other item names B's file, so only the
    doc-type check stands between it and a write; the batch is refused naming it, and nothing is written."""
    files, indexed = _files(project), _indexed_sections(project)
    res = _batch(
        "add",
        project,
        [{"section_id": "e1", "heading": "E1"}, {"doc_id": f"{B}::t1", "section_id": "x", "heading": "X"}],
    )
    assert res.startswith("ERROR:") and "sections[1]" in res and "othing was written" in res, res
    assert f"'{B}::t1' is a docjson_section node, not a DocJSON doc" in res, res
    assert _files(project) == files
    assert _indexed_sections(project) == indexed


@pytest.mark.parametrize("tool", ["add", "delete", "link", "unlink"])
@workflow(
    purpose="While another writer holds one target doc's lock, a cross-doc add, delete, link or unlink batch "
    "returns a lock error within the deadline and writes nothing to either doc"
)
def test_a_held_lock_refuses_a_cross_doc_add_or_delete_batch(project: Path, monkeypatch, tool: str) -> None:
    """Another writer holding one target doc's lock: the batch returns an error within the deadline and neither
    doc's file nor its indexed sections change."""
    _seed_links(tool, project)
    monkeypatch.setattr(doc_lock, "DEFAULT_LOCK_TIMEOUT", 0.3)
    files, indexed = _files(project), _indexed_sections(project)
    started = time.monotonic()
    with doc_write_lock(project, project / "docs" / "b.docjson", timeout=1):
        res = _batch(tool, project, BATCHES[tool])
    assert time.monotonic() - started < 5
    assert res.startswith("ERROR:") and "lock" in res.lower() and "nothing was written" in res, res
    assert _files(project) == files
    assert _indexed_sections(project) == indexed


@pytest.mark.parametrize("failure", ["lock-held", "replace-fails"])
def test_a_batch_that_cannot_finish_never_truncates_a_file(project: Path, monkeypatch, failure: str) -> None:
    """A held lock refuses the batch within the deadline with nothing written; a failed file write leaves that file
    exactly as it was (the other doc is written whole) and is reported."""
    files, indexed = _files(project), _indexed_sections(project)
    edits = [{"section_id": f"{A}::s3", "content": "Edited."}, {"section_id": f"{B}::t2", "content": "Edited."}]
    if failure == "lock-held":
        monkeypatch.setattr(doc_lock, "DEFAULT_LOCK_TIMEOUT", 0.3)
        started = time.monotonic()
        with doc_write_lock(project, project / "docs" / "b.docjson", timeout=1):
            res = axiom_graph_update_section(str(project), edits=edits)
        assert time.monotonic() - started < 5
        assert res.startswith("ERROR:") and "nothing was written" in res, res
        assert _files(project) == files
        assert _indexed_sections(project) == indexed
        return
    real_replace = doc_io.os.replace

    def failing_replace(src, dst):
        if str(dst).endswith("b.docjson"):
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(doc_io.os, "replace", failing_replace)
    res = axiom_graph_update_section(str(project), edits=edits)
    assert res.startswith("ERROR:") and "b.docjson" in res, res
    assert _files(project)["b.docjson"] == files["b.docjson"]
    assert read_doc_json((project / "docs" / "a.docjson"))["sections"][2]["content"] == "Edited."
    assert not list((project / "docs").glob("*.tmp"))


@pytest.mark.parametrize("tool", ["patch", "link"])
@workflow(
    purpose="A batch of two items or eight over the same two docs costs the same: one connection, one save per "
    "doc, the same doc-file reads and the same batched node lookups and history writes"
)
def test_batch_work_scales_with_files_touched_not_items(project: Path, monkeypatch, tool: str) -> None:
    """Two items or eight over the same two docs: one connection, one save per doc, the same doc-file reads, and
    the same number of node lookups and history writes (add_link records LINK_ADDED rows and checks its targets
    in batched calls, not one per link)."""
    real_connect, real_read, real_save = sqlite3.connect, Path.read_text, api.save_and_reindex
    counts = {"connections": 0, "saves": 0, "reads": 0, "db_calls": 0}

    def counted(name):
        real = getattr(api.db, name)

        def wrapper(*args, **kwargs):
            counts["db_calls"] += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(api.db, name, wrapper)

    for name in ("get_node", "get_nodes_conn", "insert_history_row", "insert_history_row_conn"):
        counted(name)
    if hasattr(api.db, "insert_history_rows_conn"):
        counted("insert_history_rows_conn")

    def connect(*args, **kwargs):
        counts["connections"] += 1
        return real_connect(*args, **kwargs)

    def read_text(self, *args, **kwargs):
        if self.suffix == ".docjson":
            counts["reads"] += 1
        return real_read(self, *args, **kwargs)

    def save(*args, **kwargs):
        counts["saves"] += 1
        return real_save(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(api, "save_and_reindex", save)
    seen = []
    for n in (1, 4):
        if tool == "patch":
            items = [
                {"section_id": f"{doc}::{sec}", "new_string": f"line {i}", "anchor": "$"}
                for i in range(n)
                for doc, sec in ((A, "s3"), (B, "t2"))
            ]
        else:  # links to nodes missing from the index: each gets a history row and a warning
            items = [
                {"section_id": f"{doc}::{sec}", "node_id": f"proj::src.mod::x{n}_{i}"}
                for i in range(n)
                for doc, sec in ((A, "s3"), (B, "t2"))
            ]
        counts.update(connections=0, saves=0, reads=0, db_calls=0)
        res = _batch(tool, project, items)
        assert res.startswith(_header(tool, 2 * n)), res
        if tool == "link":
            assert res.count("WARN: node_id not found in index") == 2 * n, res
        seen.append(dict(counts))
    assert seen[0] == seen[1]
    assert seen[0]["connections"] == 1 and seen[0]["saves"] == 2


@pytest.mark.parametrize("tool", ["link", "unlink"])
def test_a_link_batch_refuses_a_section_holding_a_malformed_link(tmp_path_factory, tool: str) -> None:
    """A target section whose ``links`` holds an entry without a usable node id refuses the cross-doc call, naming
    the item, and neither doc's file nor its indexed sections change."""
    doc_b = {
        "title": "B",
        "sections": [
            {"id": "t1", "heading": "T1", "content": "Bee.", "links": [{"target": CODE_ID}]},
            DOC_B["sections"][1],
        ],
    }
    root = _make_project(tmp_path_factory.mktemp("malformed"), doc_b=doc_b)
    files, indexed = _files(root), _indexed_sections(root)
    items = [{"section_id": f"{A}::s2", "node_id": MOD_ID}, {"section_id": f"{B}::t1", "node_id": CODE_ID}]
    if tool == "unlink":
        items[0] = {"section_id": f"{A}::s1", "node_id": CODE_ID}
    res = _batch(tool, root, items)
    assert res.startswith("ERROR: links[1]") and "nothing was written" in res, res
    assert f"{B}::t1" in res and "node_id" in res, res
    assert _files(root) == files
    assert _indexed_sections(root) == indexed


def test_a_single_add_needs_a_doc_id_and_link_items_ignore_padding(project: Path) -> None:
    """add_section without doc_id or sections says doc_id is missing; a links item's section id is read without
    its surrounding whitespace, as the one-doc form read it."""
    res = axiom_graph_add_section(str(project), section_id="x", heading="X")
    assert res.startswith("ERROR: doc_id is required"), res

    res = axiom_graph_add_link(
        str(project),
        links=[{"section_id": f"  {A}::s2 ", "node_id": CODE_ID}, {"section_id": f"\t{B}::t2\n", "node_id": MOD_ID}],
    )
    assert res.startswith("Added 2 link(s) in 2 doc(s)"), res
    assert f"\n  {A}::s2 -> {CODE_ID}" in res and f"\n  {B}::t2 -> {MOD_ID}" in res, res
    a = read_doc_json((project / "docs" / "a.docjson"))
    assert a["sections"][1]["links"] == [{"node_id": CODE_ID}]
    res = axiom_graph_delete_link(str(project), links=[{"section_id": f" {B}::t2 ", "node_id": MOD_ID}])
    assert res.startswith("Removed 1 link(s) in 1 doc(s)"), res


def test_a_batch_reads_offenders_as_they_stood_before_it(tmp_path_factory) -> None:
    """B::t1 links A::s1 (LINKED_STALE through foo; B is not transitive, so B::t1 stays VERIFIED); one batch
    edits A::s1 and then B::t1.  The offenders, stamps and open targets for B are read before the batch writes
    A; with no ``addresses`` the batch leaves the same files (stamps included) and statuses as the two edits
    made one call at a time.  Where an earlier item's ``addresses`` clears a later doc's offender, the batch is
    more lenient than single calls instead (see the next test)."""
    doc_b = json.loads(json.dumps(DOC_B))
    doc_b["sections"][0]["links"] = [{"node_id": f"{A}::s1"}]
    project = _make_project(tmp_path_factory.mktemp("chain"), doc_b)
    twin = _make_project(tmp_path_factory.mktemp("chain-twin"), doc_b)
    items = [{"section_id": f"{A}::s1", "content": "Changed."}, {"section_id": f"{B}::t1", "content": "Bee two."}]
    for item in items:
        single = axiom_graph_update_section(str(twin), **item)
        assert not single.startswith("ERROR"), single

    res = axiom_graph_update_section(str(project), edits=json.loads(json.dumps(items)))
    assert res.startswith("Updated 2 section(s) in 2 doc(s)"), res
    for name in ("a.docjson", "b.docjson"):
        batch_doc = read_doc_json((project / "docs" / name))
        single_doc = read_doc_json((twin / "docs" / name))
        assert batch_doc == single_doc, name
    assert _doc_statuses(project) == _doc_statuses(twin)


@pytest.mark.parametrize("names", ["code", "section"])
def test_a_batch_accepts_addresses_an_earlier_item_already_cleared(tmp_path_factory, names: str) -> None:
    """Consumer doc B::t1 links A::s1, which links foo, so both are LINKED_STALE.  A batch editing A::s1 with
    addresses=[foo] and then B::t1 naming foo (or A::s1) is accepted, because B's offenders are read before
    the batch writes A.  Made one call at a time, the first call's addresses already clears B::t1, so the
    second is refused ("Current offenders: none").  The statuses both ways end the same."""
    doc_b = json.loads(json.dumps(DOC_B))
    doc_b["tags"] = ["consumer"]
    doc_b["sections"][0]["links"] = [{"node_id": f"{A}::s1"}]
    project = _make_project(tmp_path_factory.mktemp("lenient"), doc_b, transitive=True)
    twin = _make_project(tmp_path_factory.mktemp("lenient-twin"), doc_b, transitive=True)
    assert _doc_statuses(project)[f"{B}::t1"] == ("VERIFIED", "LINKED_STALE")
    items = [
        {"section_id": f"{A}::s1", "content": "Changed.", "addresses": [CODE_ID]},
        {"section_id": f"{B}::t1", "content": "Bee two.", "addresses": [CODE_ID if names == "code" else f"{A}::s1"]},
    ]

    first = axiom_graph_update_section(str(twin), **json.loads(json.dumps(items[0])))
    assert not first.startswith("ERROR"), first
    second = axiom_graph_update_section(str(twin), **json.loads(json.dumps(items[1])))
    assert second.startswith("ERROR") and "Current offenders: none" in second, second

    res = axiom_graph_update_section(str(project), edits=json.loads(json.dumps(items)))
    assert res.startswith("Updated 2 section(s) in 2 doc(s)"), res
    assert _doc_statuses(project) == _doc_statuses(twin)
