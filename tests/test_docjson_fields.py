"""Unit tests for the ``**Label.** value`` line reader behind read_doc's outline fields."""

from __future__ import annotations

import pytest

from axiom_graph.docjson.fields import field_note, matches_where, read_fields


def _values(content: str) -> dict[str, str]:
    """Label (casefolded) -> value, as the reader finds them."""
    return {key: value for key, (_label, value) in read_fields(content).items()}


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param("**Owner.** `ops`", {"owner": "ops"}, id="one-label-backticked-value"),
        pytest.param("**Owner.** ops team", {"owner": "ops team"}, id="plain-value"),
        pytest.param(
            "**Owner.** `ops` — **State.** `open`",
            {"owner": "ops", "state": "open"},
            id="two-labels-em-dash",
        ),
        pytest.param(
            "**Owner.** ops | **State.** open; **Due.** friday",
            {"owner": "ops", "state": "open", "due": "friday"},
            id="pipe-and-semicolon-separators",
        ),
        pytest.param("**Owner.** ops – **State.** open", {"owner": "ops", "state": "open"}, id="en-dash"),
        pytest.param(
            "**Claim.** **`parse` drops the tail.**",
            {"claim": "**`parse` drops the tail.**"},
            id="bold-sentence-value-is-not-a-label",
        ),
        pytest.param(
            "**Claim.** **Plain bold sentence.**",
            {"claim": "**Plain bold sentence.**"},
            id="bold-sentence-without-backticks-mid-line",
        ),
        pytest.param("**Release.**", {"release": ""}, id="label-without-value"),
        pytest.param("**Release.** —", {"release": ""}, id="value-only-a-separator"),
        pytest.param(
            "- **Owner.** ops\n* **Due.** friday\n1. **State.** open",
            {
                "owner": "ops",
                "due": "friday",
                "state": "open",
            },
            id="list-markers",
        ),
        pytest.param("> **Owner.** ops", {"owner": "ops"}, id="blockquote"),
        pytest.param("  **Owner.** ops", {"owner": "ops"}, id="indented"),
        pytest.param("**Owner:** ops", {}, id="colon-is-not-a-label"),
        pytest.param("Text **Owner.** ops", {}, id="mid-line-without-separator"),
        pytest.param("**`code`.** ops", {}, id="backticks-in-label"),
        pytest.param("```\n**Owner.** ops\n```\n**State.** open", {"state": "open"}, id="fenced-block-ignored"),
        pytest.param("~~~md\n**Owner.** ops\n~~~", {}, id="tilde-fence-ignored"),
        pytest.param("**Owner.** ops\n**owner.** dev", {"owner": "ops"}, id="first-occurrence-wins"),
        pytest.param("**Note.** `a` and `b`", {"note": "`a` and `b`"}, id="inner-backticks-kept"),
        pytest.param("**Owner.**   ops  ", {"owner": "ops"}, id="trimmed"),
        pytest.param("| **Owner.** | ops |", {"owner": "ops"}, id="table-row"),
        pytest.param(
            "| **Owner.** | `ops` | **State.** | open |", {"owner": "ops", "state": "open"}, id="table-row-two-cells"
        ),
        pytest.param("| **Owner.** | |", {"owner": ""}, id="table-row-empty-cell"),
        pytest.param("", {}, id="empty-body"),
    ],
)
def test_read_fields_line_rules(content: str, expected: dict[str, str]) -> None:
    """Each line shape reads the labels and values the rules give."""
    assert _values(content) == expected


def test_read_fields_keeps_the_label_as_written() -> None:
    """The key is casefolded; the label keeps its spelling."""
    assert read_fields("**Due Date.** friday") == {"due date": ("Due Date", "friday")}


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        ({"State": "open"}, True),
        ({"state": "open"}, True),
        ({"State": "Open"}, False),
        ({"State": ["closed", "open"]}, True),
        ({"State": ["closed"]}, False),
        ({"State": "open", "Owner": "ops"}, True),
        ({"State": "open", "Owner": "dev"}, False),
        ({"Due": "friday"}, False),
        ({"Release": ""}, True),
    ],
)
def test_matches_where(where: dict, expected: bool) -> None:
    """Labels match case-insensitively, values exactly; a list matches any; all keys must match."""
    found = read_fields("**Owner.** `ops` — **State.** `open`\n**Release.**")
    assert matches_where(found, where) is expected


def test_field_note_shows_requested_fields_in_order_and_skips_missing() -> None:
    """Requested names keep their spelling and order; absent labels are left off; empty values say so."""
    found = read_fields("**Owner.** ops\n**Release.**\n**State.** open")
    assert field_note(found, ["State", "due", "owner", "Release"]) == "  State: open  owner: ops  Release: (empty)"
    assert field_note(found, ["Due"]) == ""
    assert field_note(found, None) == ""
