"""Shim for backward compat — real implementation moved to ``axiom_graph.mcp.server``.

The ``axiom-graph-mcp`` console script (see ``pyproject.toml``) points at
``axiom_graph.mcp_server:run``, so this shim keeps that entry point valid
after the Phase 4 directory restructure.  Star re-export preserves the
existing ``from axiom_graph.mcp_server import axiom_graph_*`` import paths
used throughout the test suite.

``run`` is redefined locally (not re-exported) so that tests which do
``patch.object(axiom_graph.mcp_server, "mcp", ...)`` continue to see the
patched ``mcp`` reference — the real ``run()`` in ``mcp.server`` closes
over its own module-level ``mcp`` and would ignore the patch otherwise.
"""

from __future__ import annotations

from axiom_graph.mcp.server import *  # noqa: F401,F403
from axiom_graph.mcp.server import mcp  # noqa: F401
from axiom_graph.mcp._helpers import _timed_tool  # noqa: F401
from axiom_graph.mcp.log_setup import configure_mcp_logging


def run() -> None:
    """Start the MCP server (stdio transport).

    Same body as ``axiom_graph.mcp.server.run``, defined here so module-level
    ``patch.object(axiom_graph.mcp_server, "mcp", ...)`` affects the
    mcp reference used here.  The logging setup is the one both share,
    :func:`axiom_graph.mcp.log_setup.configure_mcp_logging`.
    """
    configure_mcp_logging()
    mcp.run(transport="stdio")


__all__ = ["run", "mcp"]


if __name__ == "__main__":
    run()
