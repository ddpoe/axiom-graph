"""A process-wide watchdog for MCP tool calls that run too long.

``axiom_graph.mcp._helpers._timed_tool`` registers every tool call here.  A
call still running after ``AXIOM_GRAPH_TOOL_WATCHDOG_SECONDS`` (default 60,
``0`` disables) gets one WARNING naming the tool, the elapsed time, the pid
and the calling thread (labelled as the dump labels it), then a stack dump of every thread written by :mod:`faulthandler`.  The
dump goes to the ``AXIOM_GRAPH_LOG_FILE`` log file when that is set, else to
stderr, never to stdout: stdout carries the MCP stdio protocol.

One daemon thread serves every in-flight call, so concurrent calls each keep
their own deadline.  ``faulthandler.dump_traceback_later`` is not used: it has
one process-wide slot, and each new call would cancel the previous call's
timer.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import struct
import sys
import threading
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

#: Env var holding the watchdog threshold in seconds; ``0`` disables it.
WATCHDOG_ENV = "AXIOM_GRAPH_TOOL_WATCHDOG_SECONDS"
#: Threshold used when the env var is unset or not a number.
DEFAULT_THRESHOLD_SECONDS = 60.0
# How long a returning call waits for its own dump, already under way, to end.
_SETTLE_TIMEOUT_SECONDS = 30.0
# Hex digits faulthandler pads a thread id to: two per byte of a C unsigned long.
_ULONG_HEX_DIGITS = struct.calcsize("L") * 2


@dataclass(eq=False)
class _Call:
    """One registered tool call."""

    name: str
    started: float
    deadline: float
    thread_id: int = 0
    firing: bool = False
    settled: threading.Event = field(default_factory=threading.Event)


_cond = threading.Condition()
_pending: set[_Call] = set()
_thread: threading.Thread | None = None


def threshold_seconds() -> float:
    """Return the watchdog threshold, read from the environment on every call.

    Reading it per call, rather than once per process, lets a test or an
    operator change it without restarting the server.

    Returns:
        The threshold in seconds; ``0.0`` (or any value at or below zero)
        means the watchdog is off.  An unset or unparsable value gives
        :data:`DEFAULT_THRESHOLD_SECONDS`.
    """
    raw = os.environ.get(WATCHDOG_ENV, "").strip()
    if not raw:
        return DEFAULT_THRESHOLD_SECONDS
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_THRESHOLD_SECONDS


def register(name: str) -> _Call | None:
    """Start watching one tool call, made on the calling thread.

    Args:
        name: The tool name, used in the warning.

    Returns:
        A token to pass to :func:`cancel` when the call ends, or ``None`` when
        the watchdog is disabled.
    """
    threshold = threshold_seconds()
    if threshold <= 0:
        return None
    now = time.monotonic()
    call = _Call(name=name, started=now, deadline=now + threshold, thread_id=threading.get_ident())
    with _cond:
        _ensure_thread()
        _pending.add(call)
        _cond.notify()
    return call


def cancel(call: _Call | None) -> None:
    """Stop watching a call that returned or raised.

    A call whose dump is already being written waits for that dump to end, so
    the dump shows the stack the call was stuck in and finishes before the
    call's result goes back.

    Args:
        call: The token :func:`register` returned (``None`` is a no-op).
    """
    if call is None:
        return
    with _cond:
        if call in _pending:
            _pending.discard(call)
            _cond.notify()
            return
        firing = call.firing
    if firing:
        call.settled.wait(_SETTLE_TIMEOUT_SECONDS)


def in_flight() -> list[str]:
    """Return the names of the calls being watched, in no particular order.

    Returns:
        One tool name per registered call that has not returned or fired.
    """
    with _cond:
        return [c.name for c in _pending]


def _ensure_thread() -> None:
    """Start the watchdog thread if it is not running.  Caller holds ``_cond``."""
    global _thread
    if _thread is None or not _thread.is_alive():
        _thread = threading.Thread(target=_run, name="axiom-graph-tool-watchdog", daemon=True)
        _thread.start()


def _run() -> None:
    """Watchdog loop: sleep until the earliest deadline, then report each call past it."""
    while True:
        with _cond:
            while not _pending:
                _cond.wait()
            now = time.monotonic()
            due = [c for c in _pending if c.deadline <= now]
            if not due:
                _cond.wait(min(c.deadline for c in _pending) - now)
                continue
            for call in due:
                _pending.discard(call)
                call.firing = True
        for call in due:
            try:
                _report(call)
            except Exception:  # never let one bad dump stop the watchdog
                logger.exception("tool %s: watchdog report failed", call.name)
            finally:
                call.settled.set()


def thread_label(thread_id: int) -> str:
    """Return a thread id written the way :mod:`faulthandler` labels it in a dump.

    The dump heads each thread ``Thread 0x<id>``, the id in hex padded to two
    digits per byte of a C ``unsigned long``, so the warning's label can be
    searched for in the dump that follows it.

    Args:
        thread_id: A :func:`threading.get_ident` value.

    Returns:
        The id as ``0x`` plus zero-padded lower-case hex.
    """
    return f"0x{thread_id:0{_ULONG_HEX_DIGITS}x}"


def _report(call: _Call) -> None:
    """Log the warning for one overdue call, then dump every thread's stack."""
    elapsed = time.monotonic() - call.started
    destination = os.environ.get("AXIOM_GRAPH_LOG_FILE") or "stderr"
    logger.warning(
        "tool %s: still running after %.1fs (pid %d, thread %s); dumping all thread stacks to %s",
        call.name,
        elapsed,
        os.getpid(),
        thread_label(call.thread_id),
        destination,
    )
    _dump_stacks(destination)
    logger.info("tool %s: stack dump written to %s", call.name, destination)


def _dump_stacks(destination: str) -> None:
    """Write every thread's stack to the log file or to stderr.

    Args:
        destination: ``"stderr"``, or the ``AXIOM_GRAPH_LOG_FILE`` path.  The
            log file is written through the root logger's file handler for it
            when there is one (under its lock, after a flush, so log lines and
            the dump do not interleave), else opened for append.
    """
    if destination == "stderr":
        faulthandler.dump_traceback(file=_stderr_fd(), all_threads=True)
        return
    handler = _file_handler_for(destination)
    if handler is not None:
        handler.acquire()
        try:
            handler.flush()
            stream = handler.stream
            if stream is not None:
                faulthandler.dump_traceback(file=stream, all_threads=True)
                return
        finally:
            handler.release()
    with open(destination, "a", encoding="utf-8") as fh:
        faulthandler.dump_traceback(file=fh, all_threads=True)


def _file_handler_for(path: str) -> logging.FileHandler | None:
    """Return the root logger's file handler writing *path*, if there is one."""
    target = os.path.normcase(os.path.abspath(path))
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.FileHandler) and os.path.normcase(handler.baseFilename) == target:
            return handler
    return None


def _stderr_fd() -> int:
    """Return stderr's file descriptor, flushing ``sys.stderr`` first; fd 2 when it has none."""
    stream = sys.stderr
    if stream is not None:
        try:
            stream.flush()
            return stream.fileno()
        except (AttributeError, OSError, ValueError):
            pass
    return 2
