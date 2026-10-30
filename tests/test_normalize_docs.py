"""``build --normalize-docs`` puts every DocJSON doc into canonical form without moving any status.

Tier 3 -- @workflow + Step():
    On an index still at hashing scheme 3, with docs in the old layout: a
    plain build rewrites nothing, the check form lists the docs and writes
    nothing, ``build --normalize-docs`` re-stamps the index, then rewrites
    the docs, then builds, and every doc node keeps its status and text; a
    second run writes nothing.

Tier 2 -- @workflow(purpose=...):
    Doc write safety for the bulk rewrite: another holder of one doc's write
    lock, or a doc that turns unreadable under the locks, means no file is
    written.

Tier 1:
    Excluded paths and JSON files that are not docs are left alone, an
    unparsable file is reported, and the build flags are refused without
    ``--normalize-docs``.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from axiom_annotations import Step, workflow
from click.testing import CliRunner

from axiom_graph.cli import main
from axiom_graph.docjson import api as docjson_api
from axiom_graph.docjson.api import canonical_doc_bytes, normalize_docs
from axiom_graph.index import doc_lock
from axiom_graph.index.paths import db_path as _db_path
from axiom_graph.lifecycle.api import build_index, compute_check_summary, mark_clean_nodes

from tests.test_rebaseline import A_SEC, B_SEC, DOC_NODES, _doc, _scheme_3, _statuses, _write

DOCS = ("docs/alpha.docjson", "docs/beta.docjson", "docs/gamma.docjson")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Three docs in the old layout (single-string content, no final newline; alpha CRLF) and a data file."""
    monkeypatch.setattr("axiom_graph.registry.upsert_registry", lambda _root: [])
    root = tmp_path / "proj"
    _write(
        root / "axiom-graph.toml",
        '[axiom_graph]\nproject_id = "proj"\n\n[axiom_graph.staleness]\ntransitive_tags = ["consumer"]\n',
    )
    alpha = _doc("Alpha", "intro", "Alpha one.  Alpha two is longer.\n\nAlpha three.").replace("\n", "\r\n")
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "alpha.docjson").write_bytes(alpha.encode("utf-8"))
    _write(root / "docs" / "beta.docjson", _doc("Beta", "refs", "See alpha.", [A_SEC]))
    _write(root / "docs" / "gamma.docjson", _doc("Gamma", "body", "Gamma text."))
    _write(root / "docs" / "data.json", '{"not": "a doc"}')
    return root.resolve()


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    """Bytes and mtime of every file under ``docs/``."""
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted((root / "docs").iterdir()) if p.is_file()}


def _section_text(root: Path) -> dict[str, str]:
    """The indexed text (level_2) of every section; a doc node's level_2 is its file text, layout included."""
    with closing(sqlite3.connect(_db_path(str(root)))) as conn:
        rows = conn.execute("SELECT id, level_2 FROM nodes").fetchall()
    return {r[0]: r[1] for r in rows if r[0] in DOC_NODES and r[0].count("::") == 2}


def _is_canonical(path: Path) -> bool:
    raw = path.read_bytes()
    return raw == canonical_doc_bytes(raw)[0]


def _build(root: Path, *args: str):
    return CliRunner().invoke(main, ["build", str(root), *args])


@workflow(
    purpose="On a scheme-3 index with docs in the old layout: a plain build rewrites nothing, the check form lists "
    "the docs and writes nothing, build --normalize-docs re-stamps the index before it rewrites the docs so no "
    "doc node changes status or text, and a second run writes nothing"
)
def test_build_normalize_docs_converts_a_scheme_3_index_with_no_flags(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One reviewable conversion: the layout changes, the statuses and the text do not."""
    db_path = _db_path(str(project))
    口 = Step(step_num=1, name="Scheme-3 index", purpose="Build and verify every doc under hashing scheme 3")
    with monkeypatch.context() as m:
        _scheme_3(m)
        build_index(db_path, project)
        mark_clean_nodes(db_path, project, [B_SEC], reason="checked against alpha", verified_by="agent")
        assert compute_check_summary(db_path, project).all_clean
        before = _statuses(project)
        text_before = _section_text(project)

        口 = Step(step_num=2, name="Plain build", purpose="A build without the flag never rewrites a doc")
        files = _snapshot(project)
        result = _build(project)
        assert result.exit_code == 0, result.output
        assert _snapshot(project) == files
    assert set(before.values()) == {("VERIFIED", "VERIFIED")}

    口 = Step(step_num=3, name="Check form", purpose="Lists the three docs, exits 1 and writes nothing")
    result = _build(project, "--normalize-docs", "--check")
    assert result.exit_code == 1, result.output
    assert "3 of 3 DocJSON doc(s) not in canonical form" in result.output
    assert all(doc in result.output for doc in DOCS) and "data.json" not in result.output
    assert _snapshot(project) == files
    assert _statuses(project) == before

    口 = Step(step_num=4, name="Normalise", purpose="Re-stamp, rewrite, build: every doc canonical, nothing flagged")
    result = _build(project, "--normalize-docs")
    assert result.exit_code == 0, result.output
    assert "hashing scheme 3 -> 4" in result.output
    assert result.output.index("hashing scheme 3 -> 4") < result.output.index("Normalised 3 of 3")
    assert all(_is_canonical(project / doc) for doc in DOCS)
    assert b"\r\n" not in (project / DOCS[0]).read_bytes()
    alpha = json.loads((project / DOCS[0]).read_text(encoding="utf-8"))
    assert isinstance(alpha["sections"][0]["content"], list)
    assert (project / "docs" / "data.json").read_bytes() == files["data.json"][0]
    assert _statuses(project) == before
    assert _section_text(project) == text_before
    assert compute_check_summary(db_path, project).all_clean

    口 = Step(step_num=5, name="Second run", purpose="Nothing left to rewrite; the check form passes")
    files = _snapshot(project)
    result = _build(project, "--normalize-docs")
    assert result.exit_code == 0 and "Normalised 0 of 3" in result.output, result.output
    assert _snapshot(project) == files
    result = _build(project, "--normalize-docs", "--check")
    assert result.exit_code == 0 and "0 of 3" in result.output, result.output


@workflow(
    purpose="Lock contention on the bulk rewrite: while another holder keeps one doc's write lock, normalize_docs "
    "errors and writes no file, not even the docs whose locks were free"
)
def test_normalize_waits_for_every_lock_and_writes_nothing_on_timeout(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locks are taken together under one deadline, before any file is re-read."""
    monkeypatch.setattr(doc_lock, "DEFAULT_LOCK_TIMEOUT", 0.3)
    files = _snapshot(project)
    with doc_lock.doc_write_lock(project, project / DOCS[1]):
        result = normalize_docs(project)
    assert result.error is not None and "nothing was written" in result.error, result
    assert result.written == []
    assert _snapshot(project) == files


@workflow(
    purpose="All or nothing on the bulk rewrite: a doc that no longer parses once the locks are held stops the run "
    "before the first file is written"
)
def test_normalize_writes_nothing_when_one_doc_turns_unreadable(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every doc is re-read and parsed under the locks before any is saved."""
    real_lock_docs = docjson_api.lock_docs
    broken = project / DOCS[2]

    def lock_then_break(root, paths, timeout=None):
        # Another writer leaves gamma truncated just before the locks are taken.
        broken.write_text('{"title": "Gamma", "sec', encoding="utf-8")
        return real_lock_docs(root, paths, timeout)

    monkeypatch.setattr(docjson_api, "lock_docs", lock_then_break)
    files = _snapshot(project)
    result = normalize_docs(project)
    assert result.error is not None and DOCS[2] in result.error and "nothing was written" in result.error
    assert result.written == []
    after = _snapshot(project)
    assert {k: v for k, v in after.items() if k != "gamma.docjson"} == {
        k: v for k, v in files.items() if k != "gamma.docjson"
    }


def test_a_write_that_fails_part_way_reports_the_docs_already_rewritten(
    project: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed save stops the run; the result and the log name what was rewritten before it."""
    real_save = docjson_api.save_doc_json
    calls: list[Path] = []

    def save_then_fail(path, data):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("disk full")
        return real_save(path, data)

    monkeypatch.setattr(docjson_api, "save_doc_json", save_then_fail)
    with caplog.at_level("WARNING", logger="axiom_graph.docjson.api"):
        result = normalize_docs(project)

    assert len(result.written) == 1 and _is_canonical(project / result.written[0])
    assert result.error is not None and "disk full" in result.error and result.written[0] in result.error
    failed = calls[1].relative_to(project).as_posix()
    assert failed in result.error and not _is_canonical(project / failed)
    assert any("1 document(s) already rewritten" in r.getMessage() for r in caplog.records)


def test_check_form_fails_on_unparsable_docs_and_warns_on_a_missing_exclude(project: Path) -> None:
    """``--check`` exits 1 when a doc cannot be parsed; an ``--exclude-docs`` path that does not exist is named."""
    assert normalize_docs(project).error is None
    _write(project / "docs" / "broken.json", "{not json")

    result = _build(project, "--normalize-docs", "--check", "--exclude-docs", "docs/nope")

    assert result.exit_code == 1, result.output
    assert "0 of 3" in result.output and "cannot parse, left as is: docs/broken.json" in result.output
    assert "--exclude-docs" in result.output and "docs/nope" in result.output and "does not exist" in result.output
    assert "project root" in CliRunner().invoke(main, ["build", "--help"]).output


def test_excluded_paths_and_data_files_are_left_alone(project: Path) -> None:
    """``exclude`` keeps a directory or file as it is; a non-doc JSON file is skipped, an unparsable one reported."""
    _write(project / "docs" / "sub" / "kept.docjson", _doc("Kept", "s", "Kept text."))
    _write(project / "docs" / "broken.json", "{not json")
    files = _snapshot(project)
    kept = (project / "docs" / "sub" / "kept.docjson").read_bytes()

    result = normalize_docs(project, exclude=["docs/sub", project / DOCS[2]])

    assert result.error is None
    assert sorted(result.written) == sorted(DOCS[:2])
    assert result.unreadable == ["docs/broken.json"]
    assert (project / "docs" / "sub" / "kept.docjson").read_bytes() == kept
    after = _snapshot(project)
    for name in ("gamma.docjson", "data.json", "broken.json"):
        assert after[name] == files[name]


def test_normalize_flags_need_normalize_docs(project: Path) -> None:
    """``--check`` and ``--exclude-docs`` on a plain build are usage errors, not silently ignored."""
    for args in (["--check"], ["--exclude-docs", "docs/sub"]):
        result = _build(project, *args)
        assert result.exit_code == 2 and "--normalize-docs" in result.output, result.output
