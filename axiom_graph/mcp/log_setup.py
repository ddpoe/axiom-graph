"""The MCP server's logging setup, shared by both ``run`` entry points.

``axiom_graph.mcp.server.run`` and the ``axiom_graph.mcp_server.run`` shim
both call :func:`configure_mcp_logging`, so their log format cannot drift.
The CLI configures its own logging and keeps its own format.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from pathlib import Path

#: The MCP server's log line format.  It carries the pid because several MCP
#: servers may write one ``AXIOM_GRAPH_LOG_FILE``.
MCP_LOG_FORMAT = "%(asctime)s %(process)d %(name)s %(levelname)s %(message)s"

# Set on the root handlers configure_mcp_logging installs, so a second call
# replaces them instead of adding more.
_OWNED = "_axiom_graph_mcp_handler"


def configure_mcp_logging() -> None:
    """Configure the MCP server's logging: stderr, plus a rotating file when asked.

    MCP uses stdio for its transport, so every log line goes to stderr, never
    stdout.  Both handlers use :data:`MCP_LOG_FORMAT`.

    ``logging.basicConfig`` cannot do this: constructing ``MCPServer`` at
    server import already called it, installing a stderr handler with a bare
    ``%(message)s`` format, so a later ``basicConfig`` changes nothing.  This
    replaces that stderr handler (and those an earlier call of this function
    installed) and sets the root level itself.  Other root handlers, such as a
    test harness's, are left alone.

    Env vars:
        AXIOM_GRAPH_LOG_LEVEL: Override the default INFO level (DEBUG, INFO,
            WARNING, ERROR).
        AXIOM_GRAPH_LOG_FILE: If set, also log to this file via a
            RotatingFileHandler (5 MB per file, 2 backups = 15 MB max).
    """
    level_name = os.environ.get("AXIOM_GRAPH_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    root = logging.getLogger()
    for handler in root.handlers[:]:
        if _replaceable(handler):
            root.removeHandler(handler)
            handler.close()
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(logging.Formatter(MCP_LOG_FORMAT))
    setattr(stderr_handler, _OWNED, True)
    root.addHandler(stderr_handler)
    root.setLevel(level)
    log_file = os.environ.get("AXIOM_GRAPH_LOG_FILE")
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=5 * 1024 * 1024,
            backupCount=2,
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(logging.Formatter(MCP_LOG_FORMAT))
        setattr(file_handler, _OWNED, True)
        root.addHandler(file_handler)


def _replaceable(handler: logging.Handler) -> bool:
    """Return whether *handler* is one :func:`configure_mcp_logging` replaces.

    Those are the handlers an earlier call installed, and the stderr handler
    ``MCPServer`` installs at construction: a ``rich`` ``RichHandler``, or a
    plain ``StreamHandler`` on stderr when ``rich`` is missing.

    Args:
        handler: A root logger handler.

    Returns:
        ``True`` when the handler is to be removed.
    """
    if getattr(handler, _OWNED, False):
        return True
    if type(handler).__name__ == "RichHandler":
        return True
    return type(handler) is logging.StreamHandler and handler.stream in (sys.stderr, sys.__stderr__)
