"""Guard: no SQL statement in the package filters ``node_fts`` by a single id.

``node_fts`` is an FTS5 table and FTS5 cannot index its ``id`` column, so a
statement that filters it with ``id = ?`` scans the whole table each time it
runs.  Run once per node in a loop, that makes the loop quadratic.  Deletes go
through ``delete_fts_rows_conn`` / ``replace_fts_rows_conn`` (IN-list, one scan
per chunk), and copies read their text from the ``nodes`` row.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "axiom_graph"

PER_ID_FTS = re.compile(r"\bnode_fts(?:\s+(?:AS\s+)?\w+)?\s+WHERE\s+(?:\w+\.)?id\s*=\s*\?", re.IGNORECASE)


def _string_literals(tree: ast.AST):
    """Yield ``(line, text)`` for every string literal but docstrings, f-strings joined from their literal parts."""
    docstrings = {
        id(body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and (body := node.body)
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        if id(node) in docstrings:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value
        elif isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
            yield node.lineno, text


def per_id_fts_statements(root: Path = PACKAGE) -> list[str]:
    """Return ``file:line`` for every string literal under *root* that filters ``node_fts`` by ``id = ?``."""
    found = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for line, text in _string_literals(tree):
            if PER_ID_FTS.search(text):
                found.append(f"{path.relative_to(root.parent).as_posix()}:{line}")
    return found


def test_the_guard_pattern_flags_each_per_id_form_and_spares_the_bulk_ones() -> None:
    flagged = [
        "DELETE FROM node_fts WHERE id = ?",
        "delete from node_fts where id=?",
        "INSERT INTO node_fts (id, level_1, level_2) SELECT ?, level_1, level_2 FROM node_fts WHERE id = ?",
        "SELECT level_1 FROM node_fts f WHERE f.id = ?",
    ]
    spared = [
        "DELETE FROM node_fts WHERE id IN (?,?)",
        "SELECT level_1, level_2 FROM nodes WHERE id = ?",
        "FROM node_fts JOIN nodes n ON n.id = node_fts.id WHERE node_fts MATCH ?",
        "INSERT INTO node_fts (id, level_1, level_2) VALUES (?, ?, ?)",
    ]
    assert all(PER_ID_FTS.search(s) for s in flagged)
    assert not any(PER_ID_FTS.search(s) for s in spared)


def test_no_statement_in_the_package_filters_node_fts_by_one_id() -> None:
    offenders = per_id_fts_statements()
    assert offenders == [], (
        "node_fts filtered by `id = ?` (use delete_fts_rows_conn / replace_fts_rows_conn): " + ", ".join(offenders)
    )
