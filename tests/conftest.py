"""Shared fixtures for axiom_graph tests."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from axiom_graph.index import db

_GIT_BACKOFF_SECONDS = (0.2, 0.5)

#: ``i/n`` (1-based): run only shard *i* of *n*. The public repo's CI sets it on
#: each of the runners its Windows and macOS jobs are split across
#: (``.github/workflows/public-ci.yml``).
SHARD_ENV_VAR = "AXIOM_GRAPH_TEST_SHARD"


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """Keep one shard of the selected tests when ``AXIOM_GRAPH_TEST_SHARD`` is ``i/n``.

    Runs after marker and keyword selection, so the shards split the tests that
    run. Shard *i* keeps every *n*-th test in node-id order, starting at the
    *i*-th: the shards are disjoint, together they are the whole run, and each
    holds about the same number of tests. Unset, nothing is deselected.

    Args:
        config: The pytest config, used to report the deselected tests.
        items: The collected tests, narrowed in place.

    Raises:
        pytest.UsageError: The variable is set but is not ``i/n`` with
            ``1 <= i <= n``.
    """
    spec = os.environ.get(SHARD_ENV_VAR, "").strip()
    if not spec:
        return
    try:
        index, count = (int(part) for part in spec.split("/"))
    except ValueError:
        raise pytest.UsageError(f"{SHARD_ENV_VAR} must be i/n, such as 2/3, not {spec!r}") from None
    if not 1 <= index <= count:
        raise pytest.UsageError(f"{SHARD_ENV_VAR}={spec!r}: the shard must be between 1 and {count}")
    order = sorted(range(len(items)), key=lambda k: items[k].nodeid)
    kept = {k for rank, k in enumerate(order) if rank % count == index - 1}
    deselected = [item for k, item in enumerate(items) if k not in kept]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = [item for k, item in enumerate(items) if k in kept]


def _git(cwd: Path, *args: str) -> None:
    """Run a git command for a fixture, retrying a failure twice, and report stderr if it keeps failing.

    Under many parallel workers a git subprocess can fail transiently, for
    example on a file another process holds open; a retry after a short
    pause gets past it.  Every command the fixtures run is safe to repeat.

    Args:
        cwd: Directory to run git in.
        *args: The git arguments.

    Raises:
        RuntimeError: Every attempt exited non-zero; the message holds each
            attempt's exit code and stderr.
    """
    failures = []
    for attempt in range(len(_GIT_BACKOFF_SECONDS) + 1):
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        if result.returncode == 0:
            return
        failures.append(f"attempt {attempt + 1}: exit {result.returncode}: {result.stderr.strip()}")
        if attempt < len(_GIT_BACKOFF_SECONDS):
            time.sleep(_GIT_BACKOFF_SECONDS[attempt])
    raise RuntimeError(f"git {' '.join(args)} failed in {cwd}:\n" + "\n".join(failures))


def seed_section_node(
    conn: sqlite3.Connection,
    section_id: str,
    *,
    heading: str = "",
    content: str = "",
    level: int = 2,
    position: int = 0,
    tags: list[str] | None = None,
    desc_hash: str | None = "hash",
    code_hash: str = "hash",
    location: str = "docs/test.json",
    updated_at: str = "2026-01-01T00:00:00Z",
    subtype: str = "docjson_section",
    source: str = "json_doc_scanner",
) -> None:
    """Insert a DocJSON section node row directly (test fixture helper).

    Replaces the retired ``doc_sections`` table fixtures: sections are plain
    ``nodes`` rows (``subtype='docjson_section'``) with tags in the
    polymorphic ``tags`` table.

    Args:
        conn: Open DB connection (caller commits via context manager).
        section_id: Full section ID (``{doc_id}::{dot.path}``).
        heading: Section heading (stored in ``level_1``).
        content: Section markdown content (stored in ``level_2``).
        level: Heading level 1-6 (``doc_level``).
        position: Sibling position (``doc_position``).
        tags: Optional tag list written to the ``tags`` table.
        desc_hash: Content-mirror hash.
        code_hash: Staleness baseline hash.
        location: Relative DocJSON file path.
        updated_at: ISO timestamp.
        subtype: Node subtype (default ``docjson_section``).
        source: Scanner source (default ``json_doc_scanner``).
    """
    conn.execute(
        """
        INSERT OR REPLACE INTO nodes
            (id, node_type, subtype, title, location, source, code_hash,
             desc_hash, level_0, level_1, level_2, doc_position, doc_level,
             updated_at)
        VALUES (?, 'atomic_process', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            section_id,
            subtype,
            heading or section_id,
            location,
            source,
            code_hash,
            desc_hash,
            section_id,
            heading,
            content,
            position,
            level,
            updated_at,
        ),
    )
    conn.execute("DELETE FROM tags WHERE node_id = ?", (section_id,))
    for tag in tags or []:
        conn.execute(
            "INSERT OR IGNORE INTO tags (node_id, tag) VALUES (?, ?)",
            (section_id, tag),
        )


@pytest.fixture
def mini_project(tmp_path: Path) -> Path:
    """Return a tmp directory initialised with an axiom-graph DB.

    Callers write their own .py files into it and call build() or
    scan_module() directly.
    """
    ag_dir = tmp_path / ".axiom_graph"
    ag_dir.mkdir()
    db.init_db(ag_dir / "graph.db")
    return tmp_path


@pytest.fixture
def db_path(mini_project: Path) -> Path:
    return mini_project / ".axiom_graph" / "graph.db"


@pytest.fixture
def git_project(tmp_path: Path) -> Path:
    """Temp directory with a real git repo + axiom-graph DB.

    Has an initial commit so HEAD exists.  E2E tests write .py files,
    commit, and call builder/staleness functions against real git.
    """
    # No template: no sample hooks are copied, so fewer file operations for
    # a scanner to contend with; no test here relies on a template file.
    _git(tmp_path, "init", "--template=")
    _git(tmp_path, "config", "user.email", "test@test.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / ".gitkeep").touch()
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "init")
    ag_dir = tmp_path / ".axiom_graph"
    ag_dir.mkdir()
    db.init_db(ag_dir / "graph.db")
    return tmp_path


@pytest.fixture
def git_db_path(git_project: Path) -> Path:
    return git_project / ".axiom_graph" / "graph.db"


def seed_section_tuple(conn: sqlite3.Connection, params: tuple) -> None:
    """Seed a section node from a positional legacy-shaped fixture tuple.

    Accepts either the 11-tuple (id, doc_id, heading, level, tags_json,
    content, desc_hash, parent_id, depth, position, updated_at) or the
    6-tuple (id, doc_id, heading, level, position, updated_at).
    """
    import json as _json

    if len(params) == 11:
        (sec_id, _doc, heading, level, tags_json, content, desc_hash, _parent, _depth, position, updated_at) = params
        tags = _json.loads(tags_json) if tags_json else None
    elif len(params) == 6:
        (sec_id, _doc, heading, level, position, updated_at) = params
        tags, content, desc_hash = None, "", "hash"
    else:  # pragma: no cover - fixture authoring error
        raise ValueError(f"unexpected section fixture tuple arity: {len(params)}")
    seed_section_node(
        conn,
        sec_id,
        heading=heading or "",
        content=content or "",
        level=level if level is not None else 2,
        position=position if position is not None else 0,
        tags=tags,
        desc_hash=desc_hash,
        updated_at=updated_at or "2026-01-01T00:00:00Z",
    )


def seed_section_row(conn: sqlite3.Connection, rec: dict) -> None:
    """Seed a section node from a legacy-shaped fixture record dict."""
    import json as _json

    tags_val = rec.get("tags")
    if isinstance(tags_val, str) and tags_val:
        tags = _json.loads(tags_val)
    elif isinstance(tags_val, list):
        tags = tags_val
    else:
        tags = None
    seed_section_node(
        conn,
        rec["id"],
        heading=rec.get("heading") or "",
        content=rec.get("content") or "",
        level=rec.get("level") if rec.get("level") is not None else 2,
        position=rec.get("position") if rec.get("position") is not None else 0,
        tags=tags,
        desc_hash=rec.get("desc_hash"),
        updated_at=rec.get("updated_at") or "2026-01-01T00:00:00Z",
    )
