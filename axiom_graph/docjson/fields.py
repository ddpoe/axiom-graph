"""Read ``**Label.** value`` lines out of a section body.

A doc whose rows keep their state in labelled lines (``**Owner.** `ops` --
**State.** `open```) can be outlined by those labels without storing them
anywhere: ``read_doc(outline=True, fields=[...], where={...})`` reads them
from each section's indexed body with the functions here.  Pure text
functions, no index access.

The rules:

- A label is bold text ending in a period, ``**Label.**``, that starts a
  line (after optional list markers or blockquote ``>``) or follows a
  separator (``—``, ``–``, ``|``, ``;``) on the same line.  Its text has no
  backticks or asterisks, so a bold sentence that is another label's value
  is not a label.
- The value is the rest of the line up to the next label on it, trimmed,
  with one leading separator, one trailing separator and one pair of
  enclosing backticks removed, so a table row ``| **Owner.** | ops |``
  reads ``ops``.  A label with nothing after it has the empty value.
- Lines inside fenced code blocks are skipped, and the first occurrence of
  a label wins.  Labels match case-insensitively; values match exactly.
"""

from __future__ import annotations

import re

#: Characters that separate two labelled values on one line.
_SEPARATORS = "—–|;"

#: ``**Label.**`` -- short text without backticks or asterisks, ending in a period inside the bold.
_LABEL = r"\*\*(?P<label>[^\s*`][^*`\n]{0,59}?)\.\*\*"

#: A label at the start of a line, after optional list markers or blockquote ``>``.
_LINE_START_LABEL = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+|>\s*)*" + _LABEL)

#: A label following a separator on the same line.
_SEPARATED_LABEL = re.compile(r"[" + _SEPARATORS + r"][ \t]*" + _LABEL)

#: Opens or closes a fenced code block.
_FENCE = re.compile(r"^\s*(```|~~~)")

#: A section's fields: casefolded label -> (label as written, value).
Fields = dict[str, tuple[str, str]]


def _normalise(raw: str) -> str:
    """Trim a raw value, drop one leading and one trailing separator, then one pair of enclosing backticks.

    The leading separator is a table row's cell border: ``| **Owner.** | ops |``
    reads ``ops``.

    Args:
        raw: The line text between a label and the next label (or line end).

    Returns:
        The value as ``where`` compares it.
    """
    value = raw.strip()
    if value and value[0] in _SEPARATORS:
        value = value[1:].lstrip()
    if value and value[-1] in _SEPARATORS:
        value = value[:-1].rstrip()
    if len(value) >= 2 and value[0] == value[-1] == "`" and "`" not in value[1:-1]:
        value = value[1:-1].strip()
    return value


def _line_labels(line: str) -> list[tuple[int, int, str]]:
    """Find the labels on one line.

    Args:
        line: One line of a section body.

    Returns:
        ``(bold start, bold end, label text)`` per label, in line order.
    """
    found: list[tuple[int, int, str]] = []
    pos = 0
    m = _LINE_START_LABEL.match(line)
    if m:
        found.append((m.start("label") - 2, m.end(), m.group("label")))
        pos = m.end()
    for m in _SEPARATED_LABEL.finditer(line, pos):
        found.append((m.start("label") - 2, m.end(), m.group("label")))
    return found


def read_fields(content: str) -> Fields:
    """Read the ``**Label.** value`` fields of one section body.

    Only the text given is read (a section's own body, not its children).

    Args:
        content: The section's Markdown body.

    Returns:
        Casefolded label -> ``(label as written, value)``; the first
        occurrence of a label wins.
    """
    fields: Fields = {}
    fence: str | None = None
    for line in content.splitlines():
        fm = _FENCE.match(line)
        if fm:
            if fence is None:
                fence = fm.group(1)
            elif fm.group(1) == fence:
                fence = None
            continue
        if fence is not None:
            continue
        labels = _line_labels(line)
        for i, (_start, end, label) in enumerate(labels):
            stop = labels[i + 1][0] if i + 1 < len(labels) else len(line)
            key = label.casefold()
            if key not in fields:
                fields[key] = (label, _normalise(line[end:stop]))
    return fields


def matches_where(fields: Fields, where: dict[str, str | list[str]]) -> bool:
    """Whether a section's fields satisfy a ``where`` filter.

    Args:
        fields: The section's fields (:func:`read_fields`).
        where: Label -> wanted value, or a list of values any of which
            will do.  Every label must match; a section without the label
            does not.

    Returns:
        ``True`` when every label is present with a wanted value.
    """
    for label, wanted in where.items():
        entry = fields.get(label.casefold())
        if entry is None:
            return False
        values = [wanted] if isinstance(wanted, str) else wanted
        if entry[1] not in values:
            return False
    return True


def field_note(fields: Fields, names: list[str] | None) -> str:
    """The text an outline line shows for the requested fields.

    Args:
        fields: The section's fields (:func:`read_fields`).
        names: The requested labels, in the order to show them; ``None``
            shows nothing.

    Returns:
        ``"  Name: value"`` per requested label the section has, the name
        spelled as requested and an empty value shown as ``(empty)``;
        ``""`` when it has none of them.
    """
    parts: list[str] = []
    for name in names or []:
        entry = fields.get(name.casefold())
        if entry is not None:
            parts.append(f"  {name}: {entry[1] or '(empty)'}")
    return "".join(parts)
