"""The DocJSON content codec: logical strings round-trip through the line-based layout."""

from __future__ import annotations

import json

import pytest
from axiom_annotations import workflow

from axiom_graph.index import doc_content
from axiom_graph.index.doc_io import dumps_doc_json

_LONG_PROSE = (
    "The first sentence of this paragraph says something about the indexer. "
    "The second sentence adds a detail about staleness. "
    "The third one closes it."
)

_ROUND_TRIP_CASES = {
    "empty": "",
    "one-short-line": "Just one line.",
    "trailing-newline": "One line.\n",
    "only-newlines": "\n\n",
    "crlf-inside": "First line.\r\nSecond line.\r\n",
    "trailing-spaces": "A line with trailing spaces.   \nNext.  ",
    "double-space-after-period": "Old style.  Two spaces separate these sentences. " + "x" * 120,
    "single-long-line": _LONG_PROSE,
    "long-line-trailing-space": _LONG_PROSE + " ",
    "paragraphs": _LONG_PROSE + "\n\n" + _LONG_PROSE + "\n",
    "fenced-code": "Intro.\n\n```python\n" + _LONG_PROSE + "\n```\n\n" + _LONG_PROSE,
    "tilde-fence": "~~~\n" + _LONG_PROSE + "\n~~~",
    "table": "| a | b |\n|---|---|\n| " + _LONG_PROSE + " | x |",
    "heading": "### " + _LONG_PROSE,
    "html": "<p>" + _LONG_PROSE + "</p>",
    "indented-code": "    " + _LONG_PROSE,
    "abbreviations": "Use a tool, e.g. The Builder, i.e. The agent, vs. Others, as in Fig. 3 by J. Smith et al. "
    + "and so on until the line is long enough to qualify for splitting at all.",
    "inline-code": "Call `foo. Bar` and `x. Y` in the middle of a long line that runs past the threshold. Then stop.",
    "list-items": "1. " + _LONG_PROSE + "\n- **Label.** " + _LONG_PROSE,
    "tabs-and-unicode": "Tab\there. Ünïcödé — dashes. " + _LONG_PROSE,
}


@workflow(purpose="Every content string round-trips byte-exact through the on-disk layout, and dumps are idempotent")
@pytest.mark.parametrize("text", list(_ROUND_TRIP_CASES.values()), ids=list(_ROUND_TRIP_CASES))
def test_codec_round_trip_is_lossless_and_dump_is_idempotent(text):
    """decode(encode(s)) == s, and dump(load(dump(doc))) == dump(doc)."""
    encoded = doc_content.encode_content(text)
    assert doc_content.decode_content(encoded) == text
    assert doc_content.decode_content(json.loads(json.dumps(encoded))) == text

    doc = {"title": "T", "sections": [{"id": "s", "heading": "S", "content": text}]}
    dumped = dumps_doc_json(doc)
    reloaded = doc_content.loads_doc_json(dumped)
    assert reloaded["sections"][0]["content"] == text
    assert dumps_doc_json(reloaded) == dumped
    # Total over both input forms: an undecoded (on-disk) dict dumps the same.
    assert dumps_doc_json(json.loads(dumped)) == dumped


def test_layout_one_line_is_a_string_and_lines_are_elements():
    """A single unsplit line stays a string; multi-line text becomes one element per line."""
    assert doc_content.encode_content("Short.") == "Short."
    assert doc_content.encode_content("a\nb\n") == ["a", "b", ""]


def test_long_prose_line_splits_into_nested_sentences():
    """A long prose line with several sentences becomes a nested array of its sentences."""
    encoded = doc_content.encode_content("Intro line.\n" + _LONG_PROSE)
    assert encoded[0] == "Intro line."
    assert encoded[1] == [
        "The first sentence of this paragraph says something about the indexer.",
        "The second sentence adds a detail about staleness.",
        "The third one closes it.",
    ]


@pytest.mark.parametrize(
    "line",
    [
        "### " + _LONG_PROSE,
        "| " + _LONG_PROSE + " |",
        "<div>" + _LONG_PROSE,
        "    " + _LONG_PROSE,
        "Short one. Two.",
        "Old style.  Two spaces never split here because the join must be exact, and nothing else in this line "
        "ends a sentence.",
    ],
    ids=["heading", "table", "html", "indented", "short", "double-space"],
)
def test_lines_that_never_split(line):
    """Headings, table rows, HTML, indented code, short lines and double-spaced ends stay whole."""
    assert doc_content.split_sentences(line) is None


def test_fenced_code_is_never_split():
    """Lines inside a fence keep their text whole, even long multi-sentence prose."""
    encoded = doc_content.encode_content("```\n" + _LONG_PROSE + "\n```")
    assert encoded == ["```", _LONG_PROSE, "```"]


def test_abbreviations_and_labels_do_not_split():
    """e.g., i.e., vs., initials and a bold label keep their sentence together."""
    line = (
        "**Label.** Tools such as e.g. Search and i.e. Build compare A vs. B as J. Smith described in a long line "
        "that runs past the threshold. Then a real sentence."
    )
    assert doc_content.split_sentences(line) == [
        "**Label.** Tools such as e.g. Search and i.e. Build compare A vs. B as J. Smith described in a long line "
        "that runs past the threshold.",
        "Then a real sentence.",
    ]


@pytest.mark.parametrize("bad", [5, {"a": 1}, ["ok", 3], ["ok", ["s", 2]]])
def test_malformed_content_is_rejected(bad):
    """decode_content refuses values that are not a string or a line array."""
    with pytest.raises(doc_content.ContentFormatError):
        doc_content.decode_content(bad)


def test_loads_decodes_nested_sections():
    """loads_doc_json decodes child sections and leaves malformed content as it was."""
    text = json.dumps(
        {
            "sections": [
                {"id": "a", "content": ["x", ["y.", "Z."]], "sections": [{"id": "b", "content": ["p", "q"]}]},
                {"id": "c", "content": [1, 2]},
            ]
        }
    )
    data = doc_content.loads_doc_json(text)
    assert data["sections"][0]["content"] == "x\ny. Z."
    assert data["sections"][0]["sections"][0]["content"] == "p\nq"
    assert data["sections"][1]["content"] == [1, 2]
