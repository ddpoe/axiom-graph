"""Behavioural tests for keyword search: rank order, filters in every stage, query handling, prefixes, snippets, batches."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from axiom_annotations import workflow

from axiom_graph.db.docs import fts_search_hits, quote_fts_terms
from axiom_graph.index import builder, db
from axiom_graph.index.paths import db_path
from axiom_graph.mcp_server import axiom_graph_search
from axiom_graph.query.api import search_nodes

from tests.fixtures import doc_trees


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A project with one code module whose docstring says ``alphaword``."""
    doc_trees.write_toml(tmp_path, ["docs"], project_id="proj")
    (tmp_path / "docs").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "mod.py").write_text(
        'def func():\n    """Mention alphaword here."""\n    return 1\n', encoding="utf-8"
    )
    return tmp_path


def _search(project: Path, query: str, **kwargs) -> str:
    return search_nodes(db_path(project), query, **kwargs)


def _ids(result: str) -> list[str]:
    """The section and code ids a search result lists, in order.

    Header and snippet lines are skipped, and so are doc envelopes, which
    hold their sections' text and match whatever a section matches.
    """
    ids = [ln.split()[0] for ln in result.splitlines() if ln.startswith("proj::")]
    return [i for i in ids if not re.fullmatch(r"proj::docs/[^:]+", i)]


def test_fts_results_come_back_in_rank_order(project: Path) -> None:
    """The section that says the term most, in the fewest words, is listed first."""
    doc_trees.write_doc(
        project,
        "docs/rank.json",
        title="Rank",
        sections=[
            {"id": "aaa-weak", "heading": "Weak", "content": "ranker " + "filler words here " * 40},
            {"id": "mmm-mid", "heading": "Mid", "content": "ranker ranker " + "filler " * 10},
            {"id": "zzz-strong", "heading": "Strong", "content": "ranker ranker ranker ranker"},
        ],
    )
    builder.build(project)

    result = _search(project, "ranker", scope="docs")

    assert "fts ranked" in result.splitlines()[0]
    assert _ids(result) == [f"proj::docs/rank::{s}" for s in ("zzz-strong", "mmm-mid", "aaa-weak")]


def test_like_or_stage_applies_scope_to_every_term(project: Path) -> None:
    """scope='docs' keeps a code node out of the broad stage even when it matches the first term."""
    doc_trees.write_doc(
        project, "docs/or.json", title="Or", sections=[{"id": "beta", "heading": "Beta", "content": "betaword"}]
    )
    builder.build(project)

    result = _search(project, "alphaword betaword", scope="docs")

    assert "LIKE-OR" in result.splitlines()[0]
    assert _ids(result) == ["proj::docs/or::beta"]


def test_query_fts_rejects_is_reported_and_answered_by_fallback(project: Path) -> None:
    """An unterminated quote names the FTS error in the header; the LIKE stages still answer."""
    doc_trees.write_doc(
        project, "docs/q.json", title="Q", sections=[{"id": "s", "heading": "S", "content": "quoted thing"}]
    )
    builder.build(project)

    result = _search(project, '"quoted thing')

    header = result.splitlines()[0]
    assert "FTS rejected the query" in header
    assert "unterminated string" in header
    assert "LIKE-AND" in header
    assert _ids(result) == ["proj::docs/q::s"]


def test_hyphenated_id_is_quoted_for_fts(project: Path) -> None:
    """A bare D-105 matches through the ranked FTS stage, not a fallback."""
    doc_trees.write_doc(
        project,
        "docs/ids.json",
        title="Ids",
        sections=[
            {"id": "mentions", "heading": "Mentions", "content": "See D-105 for details."},
            {"id": "other", "heading": "Other", "content": "See D-106 instead."},
        ],
    )
    builder.build(project)

    result = _search(project, "D-105")

    assert "fts ranked" in result.splitlines()[0]
    assert _ids(result) == ["proj::docs/ids::mentions"]
    assert quote_fts_terms('D-105 OR "two words" NEAR(a b, 5) scan*') == '"D-105" OR "two words" NEAR(a b, 5) scan*'

    listed = _search(project, "See, details")
    assert "fts ranked" in listed.splitlines()[0]
    assert _ids(listed) == ["proj::docs/ids::mentions"]


def test_prefix_and_exclude_prefix_scope_every_stage(project: Path) -> None:
    """Id prefixes, with or without the project part, narrow ranked and fallback results alike."""
    for path in ("docs/live/a.json", "docs/live/c.json", "docs/pev/b.json"):
        doc_trees.write_doc(
            project, path, title="T", sections=[{"id": "s", "heading": "S", "content": "gammaword here"}]
        )
    builder.build(project)

    ranked = _search(project, "gammaword", prefix="docs/live/")
    assert sorted(_ids(ranked)) == ["proj::docs/live/a::s", "proj::docs/live/c::s"]
    assert "fts ranked" in ranked.splitlines()[0]

    narrowed = _search(project, "gammaword", prefix=["proj::docs/live/"], exclude_prefix="docs/live/c")
    assert _ids(narrowed) == ["proj::docs/live/a::s"]

    fallback = _search(project, "ammawor", exclude_prefix=["docs/live/"])
    assert "LIKE-AND" in fallback.splitlines()[0]
    assert _ids(fallback) == ["proj::docs/pev/b::s"]


def test_snippet_shows_the_matching_text_under_each_hit(project: Path) -> None:
    """snippet=True adds an indented excerpt with the match marked, in the ranked and fallback stages."""
    body = "Opening words. " * 30 + "The needle sits here. " + "Closing words. " * 30
    doc_trees.write_doc(
        project,
        "docs/snip.json",
        title="Snip",
        sections=[
            {"id": "s", "heading": "S", "content": body},
            {"id": "h", "heading": "Haystack title", "content": "An arrow >> in the body, no match."},
        ],
    )
    builder.build(project)

    def _snippet_of(lines: list[str], node_id: str) -> str:
        at = next(i for i, ln in enumerate(lines) if ln.startswith(node_id + " "))
        return lines[at + 1]

    ranked = _search(project, "needle", snippet=True, scope="docs").splitlines()
    excerpt = _snippet_of(ranked, "proj::docs/snip::s")
    assert excerpt.startswith("    ") and ">>needle<<" in excerpt
    assert len(excerpt) < 300

    plain = _search(project, "needle", scope="docs").splitlines()
    assert not any(ln.startswith("    ") for ln in plain)

    # A literal ">>" in the body is not mistaken for the match, which is in the heading.
    titled = _search(project, "haystack", snippet=True, prefix="docs/snip::").splitlines()
    assert ">>Haystack<<" in _snippet_of(titled, "proj::docs/snip::h")

    fallback = _search(project, "eedl", snippet=True, scope="docs").splitlines()
    assert "LIKE-AND" in fallback[0]
    excerpt = _snippet_of(fallback, "proj::docs/snip::s")
    assert excerpt.startswith("    ") and ">>eedl<<" in excerpt


def test_multi_line_summary_keeps_every_hit_and_its_snippet(project: Path) -> None:
    """A summary that spans lines neither drops a later hit nor shifts any snippet off its hit."""
    doc_trees.write_doc(
        project,
        "docs/wrap.json",
        title="Wrap",
        sections=[
            {"id": "first", "heading": "First", "content": "deltaword deltaword deltaword"},
            {"id": "second", "heading": "Second", "content": "deltaword here"},
        ],
    )
    builder.build(project)
    with db._connect(db_path(project)) as conn:
        conn.execute("UPDATE nodes SET level_1 = 'First line\nsecond line' WHERE id = 'proj::docs/wrap::first'")

    lines = _search(project, "deltaword", snippet=True, prefix="docs/wrap::").splitlines()

    assert lines[0].startswith("[2 of 2 results")
    at = {ln.split()[0]: i for i, ln in enumerate(lines) if ln.startswith("proj::")}
    assert set(at) == {"proj::docs/wrap::first", "proj::docs/wrap::second"}
    for node_id, i in at.items():
        nxt = next(ln for ln in lines[i + 1 :] if ln.startswith("    ") or ln.startswith("proj::"))
        assert nxt.startswith("    ") and ">>deltaword<<" in nxt, node_id


@workflow(purpose="search(queries=[...]) answers a list of short ids in one call, exact id or slug matches first")
def test_queries_batch_lists_exact_slug_matches_first(project: Path) -> None:
    """Each query gets its own block; the section whose slug is the query leads it and is not repeated."""
    doc_trees.write_doc(
        project,
        "docs/queue.json",
        title="Queue",
        sections=[
            {
                "id": "cli",
                "heading": "CLI",
                "content": "Findings.",
                "sections": [
                    {"id": "d-105", "heading": "A finding", "content": "Body of the finding."},
                    {"id": "d-7", "heading": "Another finding", "content": "Unrelated."},
                ],
            },
            {"id": "notes", "heading": "Notes", "content": "Follow-up to D-105."},
        ],
    )
    builder.build(project)

    result = axiom_graph_search(str(project), queries=["D-105", "D-7"])

    blocks = result.split("\n\n---\n\n")
    assert len(blocks) == 2
    first = blocks[0].splitlines()
    assert first[0] == "[query 1 of 2: D-105]"
    assert first[1] == "[1 exact match]"
    assert first[2].startswith("proj::docs/queue::cli.d-105")
    assert _ids(blocks[0]) == ["proj::docs/queue::cli.d-105", "proj::docs/queue::notes"]
    assert re.match(r"\[\d+ of \d+ results -- fts ranked", first[3])
    assert _ids(blocks[1])[0] == "proj::docs/queue::cli.d-7"

    assert axiom_graph_search(str(project)).startswith("ERROR")
    assert axiom_graph_search(str(project), "x", queries=["y"]).startswith("ERROR")


def _write_tagged_doc(project: Path, rel_path: str, tags: list[str], sections: list[dict]) -> None:
    """Write a DocJSON file carrying doc-level *tags*."""
    path = project / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"title": path.stem, "tags": tags, "sections": sections}), encoding="utf-8")


_HIDDEN = re.compile(r"; (\d+) match(?:es)? in frozen docs hidden, include_frozen=True shows them\]$")


def _hidden(header: str) -> int:
    """The hidden count a header names, 0 when it names none."""
    m = _HIDDEN.search(header)
    return int(m.group(1)) if m else 0


def _total(header: str) -> int:
    return int(re.match(r"\[\d+ of (\d+) results", header).group(1))


@workflow(purpose="search leaves out the nodes of frozen docs in every stage by default and says how many it hid")
def test_search_hides_frozen_docs_by_default(project: Path) -> None:
    """A frozen doc's sections are dropped from ranked, fallback and exact results, the header counting them."""
    doc_trees.write_toml(
        project, ["docs"], project_id="proj", extra='\n[axiom_graph.staleness]\nfrozen_tags = ["frozen"]\n'
    )
    _write_tagged_doc(
        project,
        "docs/rec.json",
        ["frozen"],
        [
            {"id": "strong", "heading": "Strong", "content": "zetaword zetaword zetaword"},
            {"id": "note-9", "heading": "Old note", "content": "Body of note-9."},
            {"id": "only", "heading": "Only", "content": "omegaword"},
        ],
    )
    # One live doc id extends the frozen one, the other is a string prefix of it.
    _write_tagged_doc(
        project,
        "docs/rec-new.json",
        ["live"],
        [
            {"id": "weak", "heading": "Weak", "content": "zetaword " + "filler words here " * 20},
            {"id": "sup", "heading": "Sup", "content": "superomegawords"},
            {"id": "ref", "heading": "Ref", "content": "Follows up note-9."},
        ],
    )
    _write_tagged_doc(project, "docs/re.json", [], [{"id": "s", "heading": "S", "content": "zetaword filler"}])
    builder.build(project)

    ranked = _search(project, "zetaword", root=project)
    shown = _search(project, "zetaword", root=project, include_frozen=True)
    assert sorted(_ids(ranked)) == ["proj::docs/re::s", "proj::docs/rec-new::weak"]
    assert "fts ranked" in ranked.splitlines()[0]
    assert _ids(shown)[0] == "proj::docs/rec::strong"
    assert _hidden(shown.splitlines()[0]) == 0
    hidden = _hidden(ranked.splitlines()[0])
    assert hidden >= 1
    assert _total(ranked.splitlines()[0]) + hidden == _total(shown.splitlines()[0])

    # Every ranked match is frozen: a LIKE stage answers, and the note counts the ranked matches it hid.
    fallback = _search(project, "omegaword", root=project)
    assert "LIKE-AND" in fallback.splitlines()[0]
    assert _ids(fallback) == ["proj::docs/rec-new::sup"]
    unhidden = _search(project, "omegaword", root=project, include_frozen=True)
    assert "fts ranked" in unhidden.splitlines()[0]
    assert _hidden(fallback.splitlines()[0]) == _total(unhidden.splitlines()[0])

    # Nothing hidden, no note.
    assert "hidden" not in _search(project, "superomegawords", root=project)

    # The batch's exact block leaves the frozen slug out too, and says so.
    batch = search_nodes(db_path(project), queries=["note-9", "zetaword"], root=project)
    assert "proj::docs/rec" not in batch.replace("proj::docs/rec-", "")
    first = batch.split("\n\n---\n\n")[0].splitlines()
    assert first[1] == "[0 exact matches; 1 match in frozen docs hidden, include_frozen=True shows them]"
    full = search_nodes(db_path(project), queries=["note-9"], root=project, include_frozen=True).splitlines()
    assert full[1] == "[1 exact match]"
    assert full[2].startswith("proj::docs/rec::note-9")
    # The frozen section is an exact and a ranked match: counted once, in the exact block, so the two
    # hidden notes add up to what include_frozen=True restores.
    assert "proj::docs/rec-new::ref" in _ids("\n".join(first))
    restored = 1 + _total(full[3])
    assert _total(first[2]) + 1 + _hidden(first[2]) == restored, (first, full)

    # The MCP tool takes the flag.
    assert _ids(axiom_graph_search(str(project), "zetaword", include_frozen=True))[0] == "proj::docs/rec::strong"


def test_frozen_filter_drops_markdown_sections_and_keeps_other_docs(project: Path) -> None:
    """A frozen Markdown doc's ``#`` sections go with it; the db default filters nothing."""
    (project / "docs" / "notes.md").write_text("# Notes\n\n## Kappa\n\nkappaword here\n", encoding="utf-8")
    doc_trees.write_doc(project, "docs/notes-b.json", sections=[{"id": "s", "heading": "S", "content": "kappaword"}])
    builder.build(project)
    path = db_path(project)
    every = [n.id for n in fts_search_hits(path, "kappaword").nodes]
    md_ids = [i for i in every if i == "proj::docs/notes.md" or i.startswith("proj::docs/notes.md#")]
    assert any("#" in i for i in md_ids), "the Markdown section is indexed and matches"

    hits = fts_search_hits(path, "kappaword", frozen_doc_ids=["proj::docs/notes.md"])

    assert sorted(n.id for n in hits.nodes) == sorted(set(every) - set(md_ids))
    assert "proj::docs/notes-b::s" in [n.id for n in hits.nodes]
    assert hits.hidden == len(md_ids)
