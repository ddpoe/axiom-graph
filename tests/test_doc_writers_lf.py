"""Every DocJSON and Markdown writer writes LF and ends the file with one newline.

Tier 2 -- @workflow(purpose=...):
    Each writer (the doc tools' save, the viz doc manager's create, import
    and save, the doc-ID prose sweep, render_site's pages and manifests)
    leaves files with no ``\\r\\n`` and exactly one trailing newline.
    A no-op save and a no-op ``update_doc_meta`` leave the file's bytes and
    mtime as they were.  The viz writes take the doc write lock: another
    holder makes them fail with nothing written.

Tier 1:
    A source guard: these writers' modules never write text without
    ``newline=``, the one thing Linux CI cannot catch by running them.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
from pathlib import Path

import pytest
from axiom_annotations import Step, workflow

from axiom_graph.docjson.api import (
    axiom_graph_update_doc_meta,
    axiom_graph_update_section,
    axiom_graph_write_doc,
)
from axiom_graph.index import db, doc_lock
from axiom_graph.index.doc_io import save_doc_json
from axiom_graph.index.paths import db_path as _db_path
from axiom_graph.lifecycle import api as lifecycle_api
from axiom_graph.lifecycle.api import build_index

from tests.fixtures import doc_trees
from tests.test_render_targets import _project, _seed_doc, _slim_nav

REPO = Path(__file__).resolve().parent.parent

#: The modules that write DocJSON or Markdown files.
WRITER_MODULES = [
    "axiom_graph/index/doc_io.py",
    "axiom_graph/viz/docs.py",
    "axiom_graph/lifecycle/api.py",
    "axiom_graph/docjson/render_consumer.py",
    "axiom_graph/cli/rendering.py",
    "axiom_graph/cli/migration.py",
]

DOC = {
    "title": "A",
    "tags": ["t"],
    "sections": [{"id": "s1", "heading": "S1", "content": "One.\r\nTwo.  Three.\n\n"}],
}


def _assert_lf(path: Path) -> None:
    """Assert *path* holds no ``\\r\\n`` and ends in exactly one newline."""
    raw = path.read_bytes()
    assert b"\r\n" not in raw, f"{path.name} has CRLF"
    assert raw.endswith(b"\n") and not raw.endswith(b"\n\n"), f"{path.name} ends {raw[-3:]!r}"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """An indexed project with one doc written by the old serialiser (CRLF, no trailing newline)."""
    (tmp_path / "axiom-graph.toml").write_text('[axiom_graph]\nproject_id = "proj"\n', encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.docjson").write_bytes(json.dumps(DOC, indent=2).replace("\n", "\r\n").encode("utf-8"))
    build_index(_db_path(str(tmp_path)), tmp_path)
    return tmp_path.resolve()


def _viz_client(root: Path):
    """Point the viz server module at *root* and return a TestClient."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient  # noqa: PLC0415

    from axiom_graph.config import AxiomGraphConfig  # noqa: PLC0415
    from axiom_graph.viz import server  # noqa: PLC0415

    server._PROJECT_ROOT = root
    server._DB_PATH = _db_path(str(root))
    server._DFLOW_DB_PATH = None
    config = AxiomGraphConfig.load(root)
    server._PROJECT_ID = config.project_id or root.name
    server._TEST_PATHS = config.scan.test_paths
    server._EXCLUDE_DIRS = config.scan.exclude_dirs
    return TestClient(server.app)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True, text=True)


@workflow(
    purpose="Verify the doc tools, the viz doc manager (create, import, save), the doc-ID prose sweep and "
    "render_site's pages and manifests all write LF files ending in exactly one newline",
)
def test_every_writer_writes_lf_with_one_trailing_newline(project: Path, tmp_path: Path) -> None:
    """A CRLF or a missing final newline from any writer leaves a doc dirty in ``git status`` on Windows."""
    口 = Step(step_num=1, name="Doc tools", purpose="write_doc and update_section save through save_doc_json")
    res = axiom_graph_update_section(str(project), section_id="proj::docs/a::s1", content="Edited.\r\nLine two.")
    assert not res.startswith("ERROR"), res
    _assert_lf(project / "docs" / "a.docjson")
    res = axiom_graph_write_doc(str(project), doc_json={"id": "b", "title": "B", "sections": []})
    assert not res.startswith("ERROR"), res
    _assert_lf(project / "docs" / "b.docjson")

    口 = Step(step_num=2, name="Viz doc manager", purpose="create, import and save go through save_doc_json")
    client = _viz_client(project)
    assert client.post("/api/docs", json={"title": "Created"}).status_code == 200
    _assert_lf(project / "docs" / "created.docjson")
    resp = client.post("/api/docs/import", json={"doc": {"title": "Imported", "sections": []}})
    assert resp.status_code == 200, resp.text
    _assert_lf(project / "docs" / "imported.docjson")
    edited = dict(DOC, title="Saved")
    assert client.put("/api/docs/proj::docs/a", json={"doc": edited}).status_code == 200
    _assert_lf(project / "docs" / "a.docjson")

    口 = Step(step_num=3, name="Doc-ID prose sweep", purpose="a CRLF file comes back LF, line for line")
    root = doc_trees.prose_references(tmp_path / "sweep")
    readme = root / "README.md"
    readme.write_bytes(readme.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "lf@example.invalid")
    _git(root, "config", "user.name", "LF Fixture")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "fixture")
    mapping = lifecycle_api.plan_doc_id_migration(_db_path(str(root)), root).as_mapping()
    result = lifecycle_api.sweep_doc_id_prose(root, mapping)
    assert "README.md" in result.files_rewritten
    _assert_lf(readme)

    口 = Step(step_num=4, name="render_site", purpose="pages, index.md and .render-manifest.json")
    site = tmp_path / "site"
    (site / ".axiom_graph").mkdir(parents=True)
    db.init_db(site / ".axiom_graph" / "graph.db")
    _project(site)
    _seed_doc(site, "extras/tips", "Tips", [{"id": "t", "heading": "T", "content": "tips\r\n\r\n", "level": 2}])
    from axiom_graph.docjson.render_consumer import build_site  # noqa: PLC0415

    out = site / "out"
    build_site(site, nav_path=_slim_nav(site, [{"extras": {"show": ["tips"]}}]), output_dir=out, fmt="sphinx")
    written = sorted(p for p in out.rglob("*") if p.is_file())
    assert {p.name for p in written} >= {"index.md", "tips.md", ".render-manifest.json"}, written
    for path in written:
        _assert_lf(path)


@workflow(
    purpose="Verify a save whose bytes equal the file and an update_doc_meta that changes nothing leave the "
    "file's bytes and mtime untouched",
)
def test_a_no_op_write_leaves_the_file_untouched(project: Path) -> None:
    """A rewrite of identical text still moves the mtime and, on Windows, used to flip the line endings."""
    path = project / "docs" / "a.docjson"
    assert save_doc_json(path, DOC) is True  # CRLF on disk: rewritten LF
    _assert_lf(path)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    os.utime(path, ns=(before[1] - 10**9, before[1] - 10**9))
    stamp = path.stat().st_mtime_ns

    assert save_doc_json(path, DOC) is False
    res = axiom_graph_update_doc_meta(str(project), "proj::docs/a", title="A", tags=["t"])
    assert "No change" in res, res
    assert path.read_bytes() == before[0] and path.stat().st_mtime_ns == stamp

    res = axiom_graph_update_doc_meta(str(project), "proj::docs/a", title="A2")
    assert res.startswith("Updated title"), res
    assert path.stat().st_mtime_ns != stamp


@workflow(
    purpose="Verify the viz doc manager's save and create take the doc write lock: another holder makes them "
    "fail with 409 and leaves the file and the index unchanged",
)
@pytest.mark.parametrize("route", ["save", "create"])
def test_viz_writes_wait_for_the_doc_lock(project: Path, route: str, monkeypatch) -> None:
    """Lock contention: a held lock means nothing is written."""
    monkeypatch.setattr(doc_lock, "DEFAULT_LOCK_TIMEOUT", 0.3)
    client = _viz_client(project)
    target = project / "docs" / ("a.docjson" if route == "save" else "created.docjson")
    before = target.read_bytes() if target.exists() else None
    with doc_lock.doc_write_lock(project, target):
        if route == "save":
            resp = client.put("/api/docs/proj::docs/a", json={"doc": dict(DOC, title="Changed")})
        else:
            resp = client.post("/api/docs", json={"title": "Created"})
    assert resp.status_code == 409 and "nothing was written" in resp.text, resp.text
    assert (target.read_bytes() if target.exists() else None) == before
    if route == "save":
        assert db.get_node(_db_path(str(project)), "proj::docs/a").title == "A"
    else:
        assert db.get_node(_db_path(str(project)), "proj::docs/created") is None


def _text_writes_without_newline(source: str) -> list[int]:
    """Line numbers of ``write_text(...)`` or text-mode ``open(..., "w")`` calls that pass no ``newline=``."""
    hits: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if any(k.arg == "newline" for k in node.keywords):
            continue
        if name == "write_text":
            hits.append(node.lineno)
        elif name in {"open", "fdopen"}:
            modes = [a.value for a in node.args[1:2] if isinstance(a, ast.Constant)]
            modes += [k.value.value for k in node.keywords if k.arg == "mode" and isinstance(k.value, ast.Constant)]
            if any(isinstance(m, str) and ("w" in m or "a" in m) and "b" not in m for m in modes):
                hits.append(node.lineno)
    return hits


@pytest.mark.parametrize("module", WRITER_MODULES)
def test_writer_modules_never_write_text_without_newline(module: str) -> None:
    """Platform newline translation is what turns LF into CRLF on Windows; Linux CI cannot see it run."""
    hits = _text_writes_without_newline((REPO / module).read_text(encoding="utf-8"))
    assert not hits, f"{module}: text-mode write without newline= at line(s) {hits}"


def test_the_guard_catches_a_text_write_without_newline() -> None:
    """The guard flags the shapes it exists for and passes the safe ones."""
    bad = 'p.write_text(t, encoding="utf-8")\nopen(p, "w")\nos.fdopen(fd, "w", encoding="utf-8")\n'
    good = 'p.write_text(t, newline="\\n")\nopen(p, "wb")\nopen(p, "w", newline="")\nopen(p)\n'
    assert _text_writes_without_newline(bad) == [1, 2, 3]
    assert _text_writes_without_newline(good) == []
