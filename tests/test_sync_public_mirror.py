"""Tests for scripts/sync_public_mirror.py's release CI on the public repo, and for test shards.

``scripts/`` is held back from the public mirror, so the script's tests skip
there; the shard test runs everywhere.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "sync_public_mirror.py"

needs_script = pytest.mark.skipif(not SCRIPT.exists(), reason="scripts/ is held back from the public tree")


def _load_mirror():
    spec = importlib.util.spec_from_file_location("sync_public_mirror", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _repo(root: Path, files: dict[str, str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _git(root, "init", "-q", "-b", "master")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "x")


@pytest.fixture
def public_and_private(tmp_path, monkeypatch):
    """A bare public origin with a master, its clone, and a private repo to sync from."""
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "t")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "t@t")
    origin, clone, private = tmp_path / "origin.git", tmp_path / "public", tmp_path / "private"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    seed = tmp_path / "seed"
    _repo(seed, {"README.md": "last release"})
    _git(seed, "push", "-q", str(origin), "HEAD:master")
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    _repo(
        private,
        {
            "pyproject.toml": '[tool.poetry]\nversion = "9.1.0"\n',
            "README.md": "the release under test",
            "axiom_graph/x.py": "x = 1\n",
            "docs/internal.docjson": "{}",
        },
    )
    mirror = _load_mirror()
    monkeypatch.setattr(mirror, "_component_tags", lambda repo_root: ["axiom-graph-v9.1.0"])
    return mirror, origin, clone, private


def _args(target: Path, **flags) -> argparse.Namespace:
    base = {"target": target, "dry_run": False, "allow_dirty": False, "push": False, "tag": False, "branch": None}
    return argparse.Namespace(**{**base, **flags})


def _files_on(repo: Path, ref: str) -> list[str]:
    return _git(repo, "ls-tree", "-r", "--name-only", ref).splitlines()


@needs_script
def test_ci_pushes_the_shipped_tree_to_a_disposable_branch_and_leaves_the_clone_on_master(public_and_private):
    """ci pushes only the shipped tree, on a branch fresh from public master; master is untouched."""
    mirror, origin, clone, private = public_and_private

    mirror.cmd_ci(private, _args(clone))

    assert _files_on(origin, "ci/9.1.0") == ["README.md", "axiom_graph/x.py", "pyproject.toml"]
    assert _git(origin, "show", "ci/9.1.0:README.md") == "the release under test"
    assert _git(origin, "rev-parse", "ci/9.1.0~1") == _git(origin, "rev-parse", "master")
    assert _files_on(origin, "master") == ["README.md"]
    assert _git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "master"
    assert _git(clone, "status", "--porcelain") == ""

    mirror.cmd_ci(private, _args(clone))  # a second run replaces the branch

    assert _git(origin, "rev-list", "--count", "master..ci/9.1.0") == "1"


@needs_script
def test_ci_takes_another_ci_branch_and_never_master(public_and_private):
    """--branch pushes beside the release's ci/<version>; a branch outside ci/ is refused."""
    mirror, origin, clone, private = public_and_private

    mirror.cmd_ci(private, _args(clone, branch="ci/matrix-change"))

    assert _files_on(origin, "ci/matrix-change") == ["README.md", "axiom_graph/x.py", "pyproject.toml"]
    for branch in ("master", "ci/"):
        with pytest.raises(SystemExit, match="ci/<name> branch"):
            mirror.cmd_ci(private, _args(clone, branch=branch))
    assert _files_on(origin, "master") == ["README.md"]


@needs_script
def test_mirror_runs_only_from_the_clones_master(public_and_private):
    """A clone left on a ci/ branch never gets a release commit."""
    mirror, origin, clone, private = public_and_private
    _git(clone, "checkout", "-q", "-b", "ci/9.1.0")

    with pytest.raises(SystemExit, match="not master"):
        mirror.cmd_mirror(private, _args(clone, push=True))

    assert _files_on(origin, "master") == ["README.md"]


@needs_script
def test_a_release_after_ci_says_it_is_the_tested_tree_and_deletes_the_test_branch(public_and_private, capsys):
    """The release push compares itself with the tested tree, then removes the test branch."""
    mirror, origin, clone, private = public_and_private
    mirror.cmd_ci(private, _args(clone))

    mirror.cmd_mirror(private, _args(clone, push=True))

    out = capsys.readouterr().out
    assert "The release is the tree CI tested on ci/9.1.0." in out
    assert _files_on(origin, "master") == ["README.md", "axiom_graph/x.py", "pyproject.toml"]
    assert _git(origin, "branch", "--list", "ci/9.1.0") == ""
    assert _git(clone, "branch", "--list", "ci/9.1.0") == ""


def _collected(shard: str | None) -> list[str]:
    env = {**os.environ}
    env.pop("AXIOM_GRAPH_TEST_SHARD", None)
    if shard is not None:
        env["AXIOM_GRAPH_TEST_SHARD"] = shard
    out = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_sync_public_mirror.py",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    return [line for line in out.stdout.splitlines() if "::" in line]


def test_shards_split_the_run_into_disjoint_parts_that_make_up_the_whole():
    """AXIOM_GRAPH_TEST_SHARD=i/n keeps every n-th test; the shards together are the whole run."""
    whole = _collected(None)
    first, second = _collected("1/2"), _collected("2/2")

    assert first and second
    assert set(first).isdisjoint(second)
    assert sorted(first + second) == sorted(whole)
