"""Shared helpers for MCP tool implementations.

After ADR-019 cycle 3 the only inhabitant of this module is the
``_timed_tool`` wall-clock-logging decorator applied at registration
time in ``axiom_graph.mcp.server``.  All DB-path helpers and the
staleness/mark-clean/file-rescan helpers live in their respective
bounded contexts:

- ``axiom_graph.index.paths.db_path`` / ``require_db`` -- canonical DB path.
- ``axiom_graph.query.api`` -- search, render, list,
  graph, source, sql, drift_query, list_tags, list_undocumented.
- ``axiom_graph.lifecycle.api`` -- build, check, mark_clean, purge,
  history, report, diff, render_site, checkout.
"""

from __future__ import annotations

import functools
import logging
import time

from axiom_graph.mcp import watchdog

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Tool timing decorator
# ---------------------------------------------------------------------------


def _timed_tool(fn):
    """Decorator that logs start/done with wall-clock duration for MCP tools.

    Each call is also registered with :mod:`axiom_graph.mcp.watchdog` for as
    long as it runs: past ``AXIOM_GRAPH_TOOL_WATCHDOG_SECONDS`` (default 60,
    ``0`` disables; read on every call) the watchdog logs a warning and dumps
    every thread's stack.  The watch ends when the call returns or raises.

    Args:
        fn: The tool function to wrap.

    Returns:
        Wrapped function with timing logging.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        name = fn.__name__
        logger.info("tool %s: start", name)
        t0 = time.monotonic()
        watch = watchdog.register(name)
        try:
            result = fn(*args, **kwargs)
            elapsed = time.monotonic() - t0
            logger.info("tool %s: done (%.3fs)", name, elapsed)
            return result
        except Exception as exc:
            elapsed = time.monotonic() - t0
            logger.warning("tool %s: error (%.3fs): %s", name, elapsed, exc)
            raise
        finally:
            watchdog.cancel(watch)

    return wrapper
