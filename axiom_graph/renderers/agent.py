"""Cortex agent renderer — formats AxiomNode / AxiomEdge data as plain text.

All functions return str. Designed for CLI output and MCP tool responses.

Functions
---------
render_level_0(nodes)   — one line per node: ``{id}``
render_level_1(nodes)   — one line per node: ``{id}  {level_1}  @ location`` (functions + docs)
render_level_2(nodes)   — full level_2 block per node
render_steps(nodes)     — numbered step list for nodes that have level_steps
render_graph(node, edges, direction) — ASCII tree of connected edges
render_doc_graph(node, edges, ...) — a doc's edges, grouped by the section each attaches to
"""

from __future__ import annotations

from collections.abc import Mapping

from axiom_graph.models import AxiomEdge, AxiomNode


# ---------------------------------------------------------------------------
# Level renderers
# ---------------------------------------------------------------------------


def render_level_0(nodes: list[AxiomNode]) -> str:
    """One line per node: just the id."""
    if not nodes:
        return "(no nodes)"
    return "\n".join(n.id for n in nodes)


#: Subtypes whose nodes come from a documentation file rather than code.
#: ``docjson`` covers the markdown scanner and pre-ADR-021 envelopes.
_DOC_SUBTYPES = frozenset({"docjson", "docjson_doc", "docjson_section"})


def render_level_1(nodes: list[AxiomNode], badges: Mapping[str, str] | None = None) -> str:
    """One line per node: ``{id}  {level_1}  @ {location}`` (functions and docs).

    Args:
        nodes: The nodes to list.
        badges: Optional ``{node_id: suffix}``: a node's suffix (a read's
            ``"  [STATUS]"`` tag) ends its line.  Nodes absent from it, and
            every node when it is ``None``, render unchanged.

    Returns:
        The listing, or ``"(no nodes)"``.
    """
    if not nodes:
        return "(no nodes)"
    # Align level_1 by padding id to the longest id length
    max_id = max(len(n.id) for n in nodes)
    lines = []
    for n in nodes:
        line = f"{n.id:<{max_id}}  {n.level_1}"
        if n.subtype in _DOC_SUBTYPES:
            # Doc ids carry their docs root, but the file path also gives
            # the extension and the exact file to open.
            loc = n.level_3_location or n.location
        elif n.level_3_location and "#L" in n.level_3_location:
            # Function-level nodes carry a line range, e.g. #L10-L45
            loc = n.level_3_location
        else:
            loc = None
        if loc:
            line += f"  @ {loc}"
        if badges:
            line += badges.get(n.id, "")
        lines.append(line)
    return "\n".join(lines)


def render_level_2(nodes: list[AxiomNode]) -> str:
    """Full detail block per node: id, level_1 header, then level_2 body."""
    if not nodes:
        return "(no nodes)"
    parts = []
    for n in nodes:
        header = f"=== {n.id} ==="
        subheader = f"  {n.level_1}"
        if n.level_2:
            body = _indent(n.level_2, "  ")
        else:
            body = "  (no detail)"
        if n.level_3_location:
            body += f"\n  @ {n.level_3_location}"
        parts.append("\n".join([header, subheader, body]))
    return "\n\n".join(parts)


def render_steps(nodes: list[AxiomNode]) -> str:
    """Numbered step list for nodes that have level_steps set."""
    nodes_with_steps = [n for n in nodes if n.level_steps]
    if not nodes_with_steps:
        return "(no nodes with step markers)"
    parts = []
    for n in nodes_with_steps:
        lines = [f"=== {n.id} ==="]
        for step in n.level_steps:  # type: ignore[union-attr]
            prefix = f"  [{step.step_num}] {step.name}"
            lines.append(prefix)
            lines.append(f"       purpose : {step.purpose}")
            if step.inputs:
                lines.append(f"       inputs  : {step.inputs}")
            if step.outputs:
                lines.append(f"       outputs : {step.outputs}")
            if step.critical:
                lines.append(f"       CRITICAL: {step.critical}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Graph renderer
# ---------------------------------------------------------------------------


def render_graph(
    node: AxiomNode,
    edges: list[AxiomEdge],
    direction: str = "out",
    node_lookup: dict[str, AxiomNode] | None = None,
    badges: Mapping[str, str] | None = None,
) -> str:
    """ASCII tree showing edge_type and connected node ids.

    For depth > 1, renders a proper BFS tree rather than a flat list of
    multi-hop edges, so the traversal path is visually clear.

    Parameters
    ----------
    node:
        The root node of the traversal.
    edges:
        Edges returned by ``db.query_edges()``.
    direction:
        ``"out"``, ``"in"``, or ``"both"``.
    node_lookup:
        Optional mapping of node_id → AxiomNode.  When provided, function-
        level nodes (those with ``#L`` in their location) get a
        ``@ path#L10-L45`` suffix on every tree line.
    badges:
        Optional mapping of node_id → suffix (a read's ``"  [STATUS]"``
        tag), appended to the root line and to every tree line naming
        that node.
    """
    badges = badges or {}

    def _fmt(nid: str) -> str:
        """Return ``nid  @ location`` for function nodes when lookup is set, then the node's badge."""
        if node_lookup and nid in node_lookup:
            loc = node_lookup[nid].level_3_location
            if loc and "#L" in loc:
                return f"{nid}  @ {loc}{badges.get(nid, '')}"
        return f"{nid}{badges.get(nid, '')}"

    root_loc = ""
    if node.level_3_location and "#L" in node.level_3_location:
        root_loc = f"  @ {node.level_3_location}"
    lines = [f"[{node.node_type}] {node.id}{root_loc}{badges.get(node.id, '')}"]

    if not edges:
        lines.append("  (no edges)")
        return "\n".join(lines)

    # Build adjacency maps for tree rendering
    # out_adj: from_id -> list[(edge_type, to_id)]
    # in_adj:  to_id   -> list[(edge_type, from_id)]
    out_adj: dict[str, list[tuple[str, str]]] = {}
    in_adj: dict[str, list[tuple[str, str]]] = {}
    for e in edges:
        out_adj.setdefault(e.from_id, []).append((e.edge_type, e.to_id))
        in_adj.setdefault(e.to_id, []).append((e.edge_type, e.from_id))

    def _render_tree_out(current_id: str, visited: set[str], indent: str) -> list[str]:
        result = []
        for etype, child_id in out_adj.get(current_id, []):
            result.append(f"{indent}--[{etype}]--> {_fmt(child_id)}")
            if child_id not in visited:
                visited.add(child_id)
                result.extend(_render_tree_out(child_id, visited, indent + "    "))
        return result

    def _render_tree_in(current_id: str, visited: set[str], indent: str) -> list[str]:
        result = []
        for etype, parent_id in in_adj.get(current_id, []):
            result.append(f"{indent}<--[{etype}]-- {_fmt(parent_id)}")
            if parent_id not in visited:
                visited.add(parent_id)
                result.extend(_render_tree_in(parent_id, visited, indent + "    "))
        return result

    root_id = node.id

    if direction in ("out", "both"):
        out_lines = _render_tree_out(root_id, {root_id}, "  ")
        if out_lines:
            lines.append("  outgoing:")
            lines.extend(out_lines)

    if direction in ("in", "both"):
        in_lines = _render_tree_in(root_id, {root_id}, "  ")
        if in_lines:
            lines.append("  incoming:")
            lines.extend(in_lines)

    return "\n".join(lines)


def _plural(n: int, word: str) -> str:
    """``"1 section"`` / ``"3 sections"``."""
    return f"{n} {word}{'' if n == 1 else 's'}"


def render_doc_graph(
    node: AxiomNode,
    edges: list[AxiomEdge],
    *,
    members: frozenset[str],
    sections: int,
    internal: int,
    direction: str = "out",
    node_lookup: dict[str, AxiomNode] | None = None,
    badges: Mapping[str, str] | None = None,
) -> str:
    """ASCII tree of a doc's edges, grouped under the doc node or section each attaches to.

    The doc mode of :func:`render_graph`: the root line is the same, then a
    line with the doc's section count and how many internal edges (both ends
    inside the doc) were left out, then ``outgoing:`` / ``incoming:`` blocks
    in which each doc member an edge attaches to heads its own group, its
    edges indented below it and any further hops nested under those.

    Args:
        node: The doc node.
        edges: The doc's edges with an end outside it (``doc_edges``).
        members: Ids of the doc's node and sections, at least those *edges* name.
        sections: How many sections the doc has.
        internal: How many internal edges were left out.
        direction: ``"out"``, ``"in"``, or ``"both"``.
        node_lookup: Optional ``{node_id: AxiomNode}``; function-level nodes
            get a ``@ path#L10-L45`` suffix.
        badges: Optional ``{node_id: suffix}`` appended to the lines naming that node.

    Returns:
        The rendered tree.
    """
    badges = badges or {}

    def _fmt(nid: str) -> str:
        """Return ``nid  @ location`` for function nodes when lookup is set, then the node's badge."""
        if node_lookup and nid in node_lookup:
            loc = node_lookup[nid].level_3_location
            if loc and "#L" in loc:
                return f"{nid}  @ {loc}{badges.get(nid, '')}"
        return f"{nid}{badges.get(nid, '')}"

    lines = [f"[{node.node_type}] {node.id}{badges.get(node.id, '')}"]
    lines.append(f"  {_plural(sections, 'section')}; {_plural(internal, 'internal edge')} left out")
    if not edges:
        lines.append("  (no edges)")
        return "\n".join(lines)

    out_adj: dict[str, list[tuple[str, str]]] = {}
    in_adj: dict[str, list[tuple[str, str]]] = {}
    for e in edges:
        out_adj.setdefault(e.from_id, []).append((e.edge_type, e.to_id))
        in_adj.setdefault(e.to_id, []).append((e.edge_type, e.from_id))
    # Doc members in the order the edges first name them (doc_edges groups by member).
    ordered = [nid for nid in dict.fromkeys(n for e in edges for n in (e.from_id, e.to_id)) if nid in members]

    def _tree(adj: dict, current: str, visited: set[str], indent: str, arrow: str) -> list[str]:
        result = []
        for etype, other in adj.get(current, []):
            result.append(f"{indent}{arrow.format(etype)} {_fmt(other)}")
            if other not in visited and other not in members:
                visited.add(other)
                result.extend(_tree(adj, other, visited, indent + "    ", arrow))
        return result

    blocks = (("outgoing", out_adj, "--[{}]-->", ("out", "both")), ("incoming", in_adj, "<--[{}]--", ("in", "both")))
    for label, adj, arrow, wanted in blocks:
        if direction not in wanted:
            continue
        block: list[str] = []
        visited: set[str] = set()
        for member in ordered:
            sub = _tree(adj, member, visited, "      ", arrow)
            if sub:
                block.append(f"    {_fmt(member)}")
                block.extend(sub)
        if block:
            lines.append(f"  {label}:")
            lines.extend(block)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _indent(text: str, prefix: str) -> str:
    return "\n".join(prefix + line for line in text.splitlines())
