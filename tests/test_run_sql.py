"""Behavioural tests for the read-only SQL tool: schema on a failing query, newline escaping, cell cuts."""

from __future__ import annotations

from pathlib import Path

from axiom_graph.index import db
from axiom_graph.mcp_server import axiom_graph_sql
from axiom_graph.models import AxiomNode
from axiom_graph.query.api import run_sql


def _seed(db_path: Path, node_id: str, level_2: str) -> None:
    db.upsert_node(
        db_path,
        AxiomNode(
            id=node_id,
            node_type="atomic_process",
            subtype=None,
            title="f",
            location="mod.py",
            source="ast",
            code_hash="h",
            level_0="f",
            level_1="f",
            level_2=level_2,
        ),
    )


def test_failing_query_lists_tables_and_columns(db_path: Path) -> None:
    """SQLite's message comes first, then each table with its columns; FTS shadow tables are left out."""
    result = run_sql(db_path, "SELECT nope FROM nodes")

    lines = result.splitlines()
    assert lines[0] == "ERROR: no such column: nope"
    nodes_line = next(ln for ln in lines if ln.startswith("  nodes: "))
    assert "id" in nodes_line.split(": ", 1)[1].split(", ")
    assert any(ln.startswith("  edges: ") for ln in lines)
    assert not any(ln.startswith("  node_fts_") for ln in lines)


def test_cells_escape_newlines_and_report_cuts(db_path: Path) -> None:
    """A newline stays inside its cell; cut cells are counted in the header; max_cell_chars=0 cuts nothing."""
    body = "line one\nline two " + "x" * 200
    _seed(db_path, "p::m::f", body)
    _seed(db_path, "p::m::g", "short")
    query = "SELECT id, level_2 FROM nodes WHERE id LIKE 'p::m::%' ORDER BY id"

    cut = run_sql(db_path, query)
    lines = cut.splitlines()
    assert lines[0] == "[2 of 2 rows]  (1 cell cut at 80 chars; max_cell_chars=0 shows every value in full)"
    assert len(lines) == 5
    assert "line one\\nline two" in lines[3] and lines[3].rstrip().endswith("...")

    full = axiom_graph_sql(str(db_path.parent.parent), query, max_cell_chars=0)
    assert full.splitlines()[0] == "[2 of 2 rows]"
    assert body.replace("\n", "\\n") in full

    tiny = run_sql(db_path, "SELECT level_2 FROM nodes WHERE id = 'p::m::g'", max_cell_chars=3).splitlines()
    assert tiny[3].rstrip() == "sho"
