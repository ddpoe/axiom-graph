"""The DocJSON content codec: a section's logical text and its on-disk layout.

In memory, at every API boundary and in every hash or stamp, a section's
``content`` is one string: the *logical* text.  On disk it is stored in a
line-based layout so that ``git diff`` shows the lines (and sentences) an
edit changed:

- One line that is not split is stored as a plain string.
- Anything else is an array with one element per line of the text (the
  text split at ``"\\n"``).
- A prose line longer than :data:`SPLIT_THRESHOLD` characters with two or
  more sentences is stored, in its slot, as a nested array of its
  sentences, which a reader joins with one space.

The layout is lossless: :func:`decode_content` of :func:`encode_content`
returns the input byte for byte, for every string.  A line is split only
where exactly one space separates two sentences, so joining with one space
restores it.  Fenced code, table rows, headings, HTML lines and indented
code are never split.  A ``"\\r"`` inside the text stays where it is (it
ends up at the end of its line's element).

Readers accept all three forms (string, flat array, array with nested
sentence arrays); :func:`loads_doc_json` decodes every section of a doc on
load, so the rest of the code only ever sees strings.  The one DocJSON
serialisation (:func:`axiom_graph.index.doc_io.dumps_doc_json`) encodes
through :func:`encode_doc`.

The module also owns what hashing scheme 4 reads: :func:`normalize_content`
(a section's text with layout-only differences removed) and
:func:`canonical_doc_text` (a whole doc in one canonical form), so the
scanner and the staleness hasher share one definition.

This is a primitive module (index layer) with no project imports.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

#: A prose line longer than this many characters is split at sentence ends.
SPLIT_THRESHOLD = 120

#: Words that end with a period without ending a sentence (lower-case, no
#: trailing period).  A wrong split only costs diff granularity, never text.
_ABBREVIATIONS = frozenset(
    {
        "al",
        "approx",
        "cf",
        "ch",
        "dr",
        "e.g",
        "eg",
        "eq",
        "etc",
        "fig",
        "i.e",
        "ie",
        "incl",
        "jr",
        "mr",
        "mrs",
        "ms",
        "no",
        "nos",
        "p",
        "pp",
        "ref",
        "resp",
        "sec",
        "sr",
        "st",
        "viz",
        "vol",
        "vs",
    }
)

#: Characters that may close a sentence after its ``.``/``!``/``?``.
_CLOSERS = frozenset(")]\"'*_")

#: Characters that may open a sentence besides an upper-case letter.
_OPENERS = frozenset("\"'([*_`")

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


class ContentFormatError(ValueError):
    """A ``content`` value is neither a string nor a well-formed line array."""


# ---------------------------------------------------------------------------
# Decode: disk form -> logical string
# ---------------------------------------------------------------------------


def _decode_line(element: Any) -> str:
    """Return the text of one line element (a string, or a list of sentences)."""
    if isinstance(element, str):
        return element
    if isinstance(element, list) and all(isinstance(s, str) for s in element):
        return " ".join(element)
    raise ContentFormatError(
        f"a content line must be a string or a list of strings, got {type(element).__name__}: {element!r:.60}"
    )


def decode_content(value: Any) -> str:
    """Return the logical text of a section's ``content`` value.

    Args:
        value: A string (returned as is), ``None`` (``""``), or an array
            whose elements are lines: a string, or a list of sentence
            strings joined with one space.  The lines are joined with
            ``"\\n"``.

    Returns:
        The logical content string.

    Raises:
        ContentFormatError: *value* is another type, or an array holds
            something other than strings and lists of strings.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_decode_line(element) for element in value)
    raise ContentFormatError(f"content must be a string or an array of lines, got {type(value).__name__}")


def is_content_value(value: Any) -> bool:
    """Return whether *value* is a ``content`` value :func:`decode_content` accepts."""
    try:
        decode_content(value)
    except ContentFormatError:
        return False
    return True


# ---------------------------------------------------------------------------
# Encode: logical string -> disk form
# ---------------------------------------------------------------------------


def _never_split(line: str) -> bool:
    """Return whether *line* is a kind that is never split (heading, table row, HTML, indented code)."""
    if line.startswith(("    ", "\t")):
        return True
    stripped = line.lstrip()
    return stripped.startswith(("#", "|", "<"))


def _is_abbreviation(line: str, start: int, dot: int) -> bool:
    """Return whether the word ending at the period ``line[dot]`` is an abbreviation or an initial."""
    k = dot
    while k > start and not line[k - 1].isspace():
        k -= 1
    word = line[k:dot].lstrip("([\"'*_").lower()
    if word in _ABBREVIATIONS:
        return True
    return len(word) == 1 and word.isalpha()


def split_sentences(line: str) -> list[str] | None:
    """Split one prose line at its sentence ends, or return ``None`` to keep it whole.

    A split point is a single space (with no space either side of it)
    that follows a ``.``, ``!`` or ``?`` (optionally followed by closing
    quotes, brackets or emphasis markers) and precedes an upper-case letter
    or an opening quote, bracket, emphasis marker or backtick.  It is not a
    split point when the period ends a known abbreviation or a one-letter
    initial, when it is inside an inline code span, or when the sentence
    before it is a single word (a list marker such as ``1.``, or a
    ``**Label.**``).  ``" ".join`` of the result is *line*.

    Args:
        line: One line of content (no ``"\\n"``).

    Returns:
        Two or more sentences, or ``None`` when the line is no longer than
        :data:`SPLIT_THRESHOLD`, is a kind never split, or has fewer than
        two sentences.
    """
    if len(line) <= SPLIT_THRESHOLD or _never_split(line):
        return None
    pieces: list[str] = []
    start = 0
    in_code = False
    n = len(line)
    for i, ch in enumerate(line):
        if ch == "`":
            in_code = not in_code
            continue
        if ch != " " or in_code or i == 0 or i + 1 >= n:
            continue
        if line[i - 1].isspace() or line[i + 1].isspace():
            continue
        nxt = line[i + 1]
        if not (nxt.isupper() or nxt in _OPENERS):
            continue
        j = i - 1
        while j > start and line[j] in _CLOSERS:
            j -= 1
        if line[j] not in ".!?":
            continue
        if line[j] == "." and _is_abbreviation(line, start, j):
            continue
        sentence = line[start:i]
        if " " not in sentence.strip():
            continue
        pieces.append(sentence)
        start = i + 1
    if not pieces:
        return None
    pieces.append(line[start:])
    return pieces


def encode_content(text: str) -> str | list:
    """Return the on-disk layout of a section's logical *text*.

    Args:
        text: The logical content string.

    Returns:
        *text* itself when it is one line that is not split; otherwise a
        list with one element per line, where a long prose line with two or
        more sentences is a nested list of its sentences.
        ``decode_content(encode_content(text)) == text`` always.
    """
    lines = text.split("\n")
    out: list[str | list[str]] = []
    fence: str | None = None
    for line in lines:
        m = _FENCE_RE.match(line)
        if fence is not None:
            out.append(line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not line[m.end() :].strip():
                fence = None
            continue
        if m:
            fence = m.group(1)
            out.append(line)
            continue
        sentences = split_sentences(line)
        out.append(sentences if sentences is not None else line)
    if len(out) == 1 and isinstance(out[0], str):
        return out[0]
    return out


# ---------------------------------------------------------------------------
# Whole docs
# ---------------------------------------------------------------------------


def decode_sections(sections: Any) -> None:
    """Decode every well-formed ``content`` in a sections tree to its string, in place.

    A section whose ``content`` is not a value :func:`decode_content`
    accepts is left as it is, so a malformed hand edit reaches the code
    that reports it exactly as before.

    Args:
        sections: A DocJSON ``sections`` list (possibly nested); anything
            else is ignored.
    """
    if not isinstance(sections, list):
        return
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        content = sec.get("content")
        if isinstance(content, list):
            try:
                sec["content"] = decode_content(content)
            except ContentFormatError:
                pass
        decode_sections(sec.get("sections"))


def decode_doc(data: Any) -> Any:
    """Decode every section's ``content`` of a parsed DocJSON value in place and return it.

    Args:
        data: The value ``json.loads`` returned for a DocJSON file.  A
            non-dict is returned unchanged.

    Returns:
        *data*, with every section's content a string.
    """
    if isinstance(data, dict):
        decode_sections(data.get("sections"))
    return data


def _encode_sections(sections: list) -> list:
    """Return a copy of a sections tree with every content in its on-disk layout."""
    out: list = []
    for sec in sections:
        if not isinstance(sec, dict):
            out.append(sec)
            continue
        copy = dict(sec)
        if "content" in copy and is_content_value(copy["content"]) and copy["content"] is not None:
            copy["content"] = encode_content(decode_content(copy["content"]))
        if isinstance(copy.get("sections"), list):
            copy["sections"] = _encode_sections(copy["sections"])
        out.append(copy)
    return out


def encode_doc(data: dict) -> dict:
    """Return a copy of a DocJSON dict with every section's content in its on-disk layout.

    Accepts content in either form (string or array), so a dict loaded
    without decoding still encodes canonically.  Key order is kept; the
    input is not modified.

    Args:
        data: The DocJSON dict.

    Returns:
        A new dict (sections copied, other values shared).
    """
    out = dict(data)
    if isinstance(out.get("sections"), list):
        out["sections"] = _encode_sections(out["sections"])
    return out


# ---------------------------------------------------------------------------
# Hash normalisation (hashing scheme 4)
# ---------------------------------------------------------------------------


def normalize_content(text: str) -> str:
    """Return *text* normalised the narrow way the scheme-4 section hash reads it.

    Only differences no reader sees are removed: CR/LF and lone CR line
    ends (all become ``"\\n"``), whitespace at the end of a line, blank
    lines before the first and after the last non-blank line, and runs of
    blank lines (each run becomes one blank line, a paragraph break).
    Everything else counts: words, punctuation, leading indentation
    (including inside code fences), and list, table and heading lines.
    Soft-wrapped and unwrapped paragraphs stay different.

    Args:
        text: A section's logical content string.

    Returns:
        The normalised text; ``normalize_content(normalize_content(t))``
        equals ``normalize_content(t)``.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    pending_blank = False
    for line in lines:
        line = line.rstrip()
        if not line:
            pending_blank = bool(out)
            continue
        if pending_blank:
            out.append("")
            pending_blank = False
        out.append(line)
    return "\n".join(out)


def _normalized_sections(sections: list) -> list:
    """Return a copy of a sections tree with every decodable content normalised to its string."""
    out: list = []
    for sec in sections:
        if not isinstance(sec, dict):
            out.append(sec)
            continue
        copy = dict(sec)
        content = copy.get("content")
        if content is not None and is_content_value(content):
            copy["content"] = normalize_content(decode_content(content))
        if isinstance(copy.get("sections"), list):
            copy["sections"] = _normalized_sections(copy["sections"])
        out.append(copy)
    return out


def canonical_doc_text(data: dict) -> str:
    """Return the canonical text of a parsed DocJSON doc, the input of the scheme-4 envelope hash.

    Every section's content (string or line array) is decoded and
    normalised with :func:`normalize_content`, and the doc is serialised
    as compact JSON with sorted keys.  The file's line ends, indentation,
    trailing newline, key order and content layout therefore never change
    it; a change to any title, tag, heading, link, stamp or (normalised)
    content does.

    Args:
        data: The parsed DocJSON dict (content decoded or not).  It is not
            modified.

    Returns:
        The canonical JSON text.
    """
    doc = dict(data)
    if isinstance(doc.get("sections"), list):
        doc["sections"] = _normalized_sections(doc["sections"])
    return json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def loads_doc_json(text: str) -> Any:
    """Parse DocJSON *text* and decode every section's content to its string.

    Args:
        text: The file text.

    Returns:
        The parsed value (a dict for a well-formed doc).

    Raises:
        json.JSONDecodeError: *text* is not JSON.
    """
    return decode_doc(json.loads(text))


def read_doc_json(path: Path, errors: str = "strict") -> Any:
    """Read and parse a DocJSON file, decoding every section's content to its string.

    Args:
        path: The DocJSON file.
        errors: The UTF-8 decoding error handler (``"replace"`` for a
            tolerant read).

    Returns:
        The parsed value (a dict for a well-formed doc).

    Raises:
        OSError: The file cannot be read.
        json.JSONDecodeError: The file is not JSON.
    """
    return loads_doc_json(Path(path).read_text(encoding="utf-8", errors=errors))


__all__ = [
    "SPLIT_THRESHOLD",
    "ContentFormatError",
    "canonical_doc_text",
    "decode_content",
    "decode_doc",
    "decode_sections",
    "encode_content",
    "encode_doc",
    "is_content_value",
    "loads_doc_json",
    "normalize_content",
    "read_doc_json",
    "split_sentences",
]
