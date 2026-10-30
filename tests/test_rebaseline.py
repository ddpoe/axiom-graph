"""The hashing-scheme upgrade re-stamps unchanged DocJSON nodes instead of flagging them."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from axiom_annotations import Step, workflow

from axiom_graph.index.paths import db_path as _db_path
from axiom_graph.index.refresh import refresh_after_write
from axiom_graph.lifecycle.api import build_index, compute_check_summary, mark_clean_nodes
from axiom_graph.scanners import node_hashing
from tests.fixtures.full_recompute import assert_matches_full_recompute

A_DOC = "proj::docs/alpha"
A_SEC = "proj::docs/alpha::intro"
B_DOC = "proj::docs/beta"
B_SEC = "proj::docs/beta::refs"
C_DOC = "proj::docs/gamma"
C_SEC = "proj::docs/gamma::body"
DOC_NODES = (A_DOC, A_SEC, B_DOC, B_SEC, C_DOC, C_SEC)

# Trailing spaces and a run of blank lines: scheme 4 hashes this section
# differently from scheme 3 although nobody changed it.
_A_CONTENT = "Alpha one.  \n\n\n\nAlpha two."
_C_EDITED = "Gamma text, edited.  \n\n\n\nMore gamma."


def _doc(title: str, sec_id: str, content: str, links: list[str] | None = None) -> str:
    section = {"id": sec_id, "heading": title, "content": content}
    doc: dict = {"title": title, "sections": [section]}
    if links:
        section["links"] = [{"node_id": nid} for nid in links]
        doc["tags"] = ["consumer"]
    return json.dumps(doc, indent=2)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Three docs on disk: alpha, beta (a consumer doc linking to alpha), gamma."""
    monkeypatch.setattr("axiom_graph.registry.upsert_registry", lambda _root: [])
    root = tmp_path / "proj"
    _write(
        root / "axiom-graph.toml",
        '[axiom_graph]\nproject_id = "proj"\n\n[axiom_graph.staleness]\ntransitive_tags = ["consumer"]\n',
    )
    _write(root / "docs" / "alpha.docjson", _doc("Alpha", "intro", _A_CONTENT))
    _write(root / "docs" / "beta.docjson", _doc("Beta", "refs", "See alpha.", [A_SEC]))
    _write(root / "docs" / "gamma.docjson", _doc("Gamma", "body", "Gamma text."))
    return root


def _scheme_3(m: pytest.MonkeyPatch) -> None:
    """Hash as a package on scheme 3 does (no re-stamp runs: the stamp is never older)."""
    m.setattr(node_hashing, "HASHING_SCHEME", "3")
    m.setattr(node_hashing, "_CURRENT_DOCJSON_SCHEME", "3")


def _statuses(root: Path) -> dict[str, tuple[str, str]]:
    with closing(sqlite3.connect(_db_path(str(root)))) as conn:
        rows = conn.execute("SELECT id, own_status, link_status FROM nodes").fetchall()
    return {r[0]: (r[1], r[2]) for r in rows if r[0] in DOC_NODES}


def _baselines(root: Path) -> dict[str, tuple[str, str]]:
    with closing(sqlite3.connect(_db_path(str(root)))) as conn:
        rows = conn.execute("SELECT id, code_hash, desc_hash FROM nodes").fetchall()
    return {r[0]: (r[1], r[2]) for r in rows if r[0] in DOC_NODES}


def _receipt(root: Path, node_id: str, target_id: str) -> str | None:
    with closing(sqlite3.connect(_db_path(str(root)))) as conn:
        row = conn.execute(
            "SELECT code_hash FROM node_verification_targets WHERE node_id = ? AND target_id = ?", (node_id, target_id)
        ).fetchone()
    return row[0] if row else None


def _hash_of(scheme: str, content: str) -> str:
    return node_hashing.docjson_hashing(scheme).section(content)


def _scheme_3_index(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Build and verify under scheme 3, then edit gamma so it drifts (flagged under scheme 3)."""
    db_path = _db_path(str(root))
    with monkeypatch.context() as m:
        _scheme_3(m)
        build_index(db_path, root)
        mark_clean_nodes(db_path, root, [B_SEC], reason="checked against alpha", verified_by="agent")
        assert compute_check_summary(db_path, root).all_clean
        time.sleep(0.02)
        # Not normalised (trailing spaces, blank lines), so scheme 3 and 4 hash it apart.
        _write(root / "docs" / "gamma.docjson", _doc("Gamma", "body", _C_EDITED))
        compute_check_summary(db_path, root)
        assert _statuses(root)[C_SEC][0] == "CONTENT_UPDATED"
        # The receipt beta's verification holds for its link to alpha, at alpha's scheme-3 hash.
        h3 = _hash_of("3", _A_CONTENT)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO node_verification_targets (node_id, target_id, code_hash, desc_hash) "
                "VALUES (?, ?, ?, ?)",
                (B_SEC, A_SEC, h3, h3),
            )
        assert _receipt(root, B_SEC, A_SEC) == h3


@workflow(
    purpose="Upgrading an index from hashing scheme 3 to 4: the first check re-stamps every unchanged doc node and "
    "reports one count line, flags no node that was VERIFIED, keeps the drifting section flagged, re-stamps the "
    "doc-to-doc receipt with its target, and a second check changes nothing"
)
def test_upgrade_restamps_unchanged_docs_and_keeps_drift(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """VERIFIED stays VERIFIED, drift stays flagged, receipts follow, the second run is a no-op."""
    db_path = _db_path(str(project))
    口 = Step(step_num=1, name="Scheme-3 index", purpose="Build, verify and let one section drift under scheme 3")
    _scheme_3_index(project, monkeypatch)
    before = _statuses(project)
    assert before[A_SEC] == before[B_SEC] == before[A_DOC] == ("VERIFIED", "VERIFIED")

    口 = Step(step_num=2, name="First scheme-4 check", purpose="The re-stamp runs and reports its counts")
    summary = compute_check_summary(db_path, project)
    restamp = summary.refresh.restamp
    assert restamp is not None and (restamp.from_scheme, restamp.to_scheme) == ("3", "4")
    # Three envelopes and alpha's section re-stamp, minus gamma's drifting pair; beta's
    # section hashes alike in both schemes; gamma's envelope and section drifted.
    assert (restamp.restamped, restamp.current, restamp.flagged) == (3, 1, 2)
    assert summary.notices == [restamp.line()]
    assert "re-stamped 3 doc node(s)" in restamp.line()
    after = _statuses(project)
    assert {nid: after[nid] for nid in (A_DOC, A_SEC, B_DOC, B_SEC)} == {
        nid: before[nid] for nid in (A_DOC, A_SEC, B_DOC, B_SEC)
    }
    # The drifting pair keeps its baselines: neither equals the old-scheme hash of the current text.
    assert after[C_SEC][0] == after[C_DOC][0] == "CONTENT_UPDATED"
    assert _baselines(project)[C_SEC] == (_hash_of("3", "Gamma text."),) * 2
    assert _baselines(project)[A_SEC] == (_hash_of("4", _A_CONTENT),) * 2
    assert _receipt(project, B_SEC, A_SEC) == _hash_of("4", _A_CONTENT)

    口 = Step(step_num=3, name="Second check", purpose="Nothing is re-stamped and nothing moves")
    baselines = _baselines(project)
    again = compute_check_summary(db_path, project)
    assert again.refresh.restamp is None and again.notices == []
    assert _statuses(project) == after
    assert _baselines(project) == baselines


@workflow(
    purpose="A scheme-3 pass between two scheme-4 refreshes flags unchanged docs but moves no baseline; the next "
    "scheme-4 refresh heals every status"
)
def test_a_scheme_3_pass_in_between_heals(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Baselines survive the older pass, and the statuses return on the next scheme-4 check."""
    db_path = _db_path(str(project))
    _scheme_3_index(project, monkeypatch)
    compute_check_summary(db_path, project)
    upgraded = _statuses(project)
    baselines = _baselines(project)

    with monkeypatch.context() as m:
        _scheme_3(m)
        compute_check_summary(db_path, project)
    assert _statuses(project)[A_DOC][0] != "VERIFIED"
    assert _baselines(project) == baselines

    healed = compute_check_summary(db_path, project)
    assert healed.refresh.restamp is not None and healed.refresh.restamp.restamped == 0
    assert _statuses(project) == upgraded
    assert _baselines(project) == baselines


@workflow(
    purpose="An older package's doc write on an upgraded index baselines what it writes at the older scheme's hash; "
    "the next check re-stamps those nodes instead of flagging them, and says so"
)
def test_an_older_package_write_after_the_upgrade_heals(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stamp already names the new scheme, so only the flagged nodes' files are re-stamped."""
    from axiom_graph.docjson.api import axiom_graph_update_section

    db_path = _db_path(str(project))
    _scheme_3_index(project, monkeypatch)
    compute_check_summary(db_path, project)
    edited = "Alpha edited.  \n\n\n\nStill alpha."

    with monkeypatch.context() as m:
        _scheme_3(m)
        result = axiom_graph_update_section(str(project), A_SEC, content=edited)
    assert not result.startswith("ERROR"), result
    assert _baselines(project)[A_SEC][0] == _hash_of("3", edited)

    # A full check re-hashes every file, as the next edit of alpha or `check --full` would.
    healed = compute_check_summary(db_path, project, full=True)

    statuses = _statuses(project)
    assert statuses[A_SEC] == statuses[A_DOC] == ("VERIFIED", "VERIFIED")
    assert _baselines(project)[A_SEC][0] == _hash_of("4", edited)
    assert healed.refresh.restamp is not None and healed.refresh.restamp.restamped >= 1
    assert healed.notices == [healed.refresh.restamp.line()]
    assert healed.refresh.restamp.heal and "heal" in healed.refresh.restamp.line()
    # The heal's cone stores what a full recompute stores.
    assert_matches_full_recompute(Path(db_path), project)
    again = compute_check_summary(db_path, project)
    assert again.refresh.restamp is None and _statuses(project) == statuses


@workflow(
    purpose="A receipt taken at a doc's older text survives the hashing-scheme upgrade: the re-stamp rewrites only "
    "copies at the doc's current text, so the section holding that receipt stays LINKED_STALE"
)
def test_a_receipt_at_older_text_keeps_its_dependent_linked_stale(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delta links to alpha's doc; alpha changes and is accepted, delta is not re-verified."""
    # A section-to-section receipt never decides a status (atomic DocJSON
    # targets are outside the dependency set), so delta links to alpha's doc
    # envelope, whose receipt the recorded-pair pass compares.
    d_sec = "proj::docs/delta::uses"
    db_path = _db_path(str(project))
    _write(project / "docs" / "delta.docjson", _doc("Delta", "uses", "Built on alpha.", [A_DOC]))

    口 = Step(step_num=1, name="Scheme-3 index", purpose="Verify delta, then change and accept alpha under scheme 3")
    with monkeypatch.context() as m:
        _scheme_3(m)
        build_index(db_path, project)
        assert compute_check_summary(db_path, project).all_clean
        mark_clean_nodes(db_path, project, [d_sec], reason="checked against alpha", verified_by="agent")
        older = _receipt(project, d_sec, A_DOC)
        assert older is not None
        time.sleep(0.02)
        _write(project / "docs" / "alpha.docjson", _doc("Alpha", "intro", "Alpha edited.  \n\n\n\nStill alpha."))
        compute_check_summary(db_path, project)
        mark_clean_nodes(db_path, project, [A_SEC, A_DOC], reason="alpha's edit reviewed", verified_by="agent")
        compute_check_summary(db_path, project)
    with closing(sqlite3.connect(db_path)) as conn:
        statuses = dict(conn.execute("SELECT id, link_status FROM nodes WHERE id IN (?, ?)", (d_sec, A_DOC)))
    assert statuses == {d_sec: "LINKED_STALE", A_DOC: "VERIFIED"}
    assert _receipt(project, d_sec, A_DOC) == older

    口 = Step(step_num=2, name="Upgrade check", purpose="Alpha's doc re-stamps; delta's older receipt does not")
    summary = compute_check_summary(db_path, project)
    assert summary.refresh.restamp is not None and summary.refresh.restamp.restamped >= 1
    with closing(sqlite3.connect(db_path)) as conn:
        after = dict(conn.execute("SELECT id, link_status FROM nodes WHERE id IN (?, ?)", (d_sec, A_DOC)))
    assert after == {d_sec: "LINKED_STALE", A_DOC: "VERIFIED"}
    assert _receipt(project, d_sec, A_DOC) == older
    assert_matches_full_recompute(Path(db_path), project)


def test_a_write_tool_cone_restamps_before_its_pass(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cone refresh on a scheme-3 stamp re-stamps first, so the sections it reads stay VERIFIED."""
    db_path = _db_path(str(project))
    _scheme_3_index(project, monkeypatch)

    refreshed = refresh_after_write(db_path, project, [B_SEC])

    assert refreshed.restamp is not None and refreshed.restamp.restamped == 3
    statuses = _statuses(project)
    assert statuses[A_SEC] == statuses[B_SEC] == ("VERIFIED", "VERIFIED")
    # What the cone stored after its re-stamp is what a full recompute stores.
    assert_matches_full_recompute(Path(db_path), project, [B_SEC, A_SEC])


def test_no_restamp_on_a_new_index_or_a_newer_stamp(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A first build has no stamp to upgrade from, and a package on an older scheme never re-stamps."""
    db_path = _db_path(str(project))
    build_index(db_path, project)
    first = compute_check_summary(db_path, project)
    assert first.refresh.restamp is None and first.all_clean
    with monkeypatch.context() as m:
        _scheme_3(m)
        older = compute_check_summary(db_path, project)
    assert older.refresh.restamp is None
