"""Phase timing for long workflows: one start and one done line per phase.

A workflow such as :func:`axiom_graph.index.builder.build` runs a long
sequence of phases, many of which write nothing to the log.  When one of
them stalls, the log stops at the last line an earlier phase wrote and the
stall looks like nothing is happening.  :class:`PhaseTimer` closes that gap:
each phase logs ``<label>: <phase> start`` when it begins and
``<label>: <phase> done (N.NNNs)`` when the next one begins or the workflow
returns, both at INFO.  A phase the workflow leaves by raising logs
``<label>: <phase> failed (N.NNNs): <error>`` at WARNING instead, so the log
shows where it stopped.

Phases are sequential, not nested: :meth:`PhaseTimer.begin` ends the open
phase before it starts the next.  That lets a phase start next to its
``Step`` / ``AutoStep`` marker, even inside an ``if`` or a ``try``, without
re-indenting the workflow body.

:func:`timed_phases` decorates the workflow: it creates the timer for each
call, ends the last phase when the call returns, and logs the failure when it
raises.  The workflow body reads its timer with :func:`current_phases`.

The lines go to a logger under :data:`PHASE_LOGGER` (see
:func:`phase_logger`), so a front end can treat them apart from the rest of
the log: the MCP server writes them to its log at INFO, while the CLI's
terminal handler drops the start and done lines with :class:`QuietPhases`
unless the log level is DEBUG.
"""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any, TypeVar

_F = TypeVar("_F", bound=Callable[..., Any])

_CURRENT: ContextVar[PhaseTimer | None] = ContextVar("axiom_graph_phase_timer", default=None)

#: The parent logger of every workflow's phase lines.
PHASE_LOGGER = "axiom_graph.phases"


def phase_logger(label: str) -> logging.Logger:
    """Return the logger a workflow's phase lines go to.

    Args:
        label: The workflow's line prefix, e.g. ``"build"``.

    Returns:
        The logger ``axiom_graph.phases.<label>``.
    """
    return logging.getLogger(f"{PHASE_LOGGER}.{label}")


class QuietPhases(logging.Filter):
    """A handler filter that drops phase start and done lines but keeps failed ones.

    The start and done lines are logged at INFO and the failed line at
    WARNING, so this keeps every record under :data:`PHASE_LOGGER` at WARNING
    or above, and every record of any other logger.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Return whether *record* should be emitted.

        Args:
            record: The log record.

        Returns:
            ``False`` for a phase line below WARNING, else ``True``.
        """
        if record.levelno >= logging.WARNING:
            return True
        return not (record.name == PHASE_LOGGER or record.name.startswith(PHASE_LOGGER + "."))


class PhaseTimer:
    """Log a start and a done line, with its duration, for each phase of a workflow.

    Args:
        label: The prefix of every line, e.g. ``"build"``.
        log: The logger the lines go to.
        clock: Monotonic clock in seconds; tests may pass a fake one.
    """

    def __init__(
        self,
        label: str,
        log: logging.Logger,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._label = label
        self._log = log
        self._clock = clock
        self._phase: str | None = None
        self._started = 0.0

    @property
    def phase(self) -> str | None:
        """The name of the open phase, or ``None`` when none is open."""
        return self._phase

    def begin(self, name: str) -> None:
        """End the open phase, if any, and start the phase *name*.

        Args:
            name: The phase name; the ``Step`` / ``AutoStep`` marker's name
                where the phase has one, so the log and the workflow view
                agree.
        """
        self.end()
        self._phase = name
        self._started = self._clock()
        self._log.info("%s: %s start", self._label, name)

    def end(self, error: BaseException | None = None) -> None:
        """End the open phase: a done line, or a failed line naming *error*.

        A no-op when no phase is open, so ending twice logs once.

        Args:
            error: The exception the workflow is leaving the phase with, or
                ``None`` when the phase finished.
        """
        if self._phase is None:
            return
        elapsed = self._clock() - self._started
        name, self._phase = self._phase, None
        if error is None:
            self._log.info("%s: %s done (%.3fs)", self._label, name, elapsed)
        else:
            self._log.warning("%s: %s failed (%.3fs): %s: %s", self._label, name, elapsed, type(error).__name__, error)


def timed_phases(label: str, log: logging.Logger) -> Callable[[_F], _F]:
    """Give each call of the decorated workflow its own :class:`PhaseTimer`.

    The body reads the timer with :func:`current_phases`.  The decorator ends
    the open phase when the call returns, and logs it as failed, with the
    error, when the call raises; the exception propagates unchanged.

    Args:
        label: The prefix of every line, e.g. ``"build"``.
        log: The logger the lines go to.

    Returns:
        The decorator.
    """

    def decorator(func: _F) -> _F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            timer = PhaseTimer(label, log)
            token = _CURRENT.set(timer)
            try:
                result = func(*args, **kwargs)
            except BaseException as exc:
                timer.end(error=exc)
                raise
            finally:
                _CURRENT.reset(token)
            timer.end()
            return result

        return wrapper  # type: ignore[return-value]

    return decorator


def current_phases() -> PhaseTimer:
    """Return the timer of the :func:`timed_phases` call in progress.

    Returns:
        The active timer.

    Raises:
        RuntimeError: When no :func:`timed_phases`-decorated call is running.
    """
    timer = _CURRENT.get()
    if timer is None:
        raise RuntimeError("current_phases() called outside a timed_phases-decorated call")
    return timer
