"""Work the gateway does once, with somewhere to watch it from.

Opening the database is the one thing that can take minutes: an upgraded
install rebuilds the file once (a ``VACUUM`` over forty gigabytes), and the
migrations that follow it run one statement at a time. That work used to happen
inside :func:`hoshimi.core.context.build_services`, before the HTTP socket was
bound — so the browser could not even be told to wait, and the page sat
unresponsive for as long as the rebuild took.

This module is the record of such work: a task with a name, a state, and a
progress figure, that the console prints as it moves and the management API
serves to the page. Nothing here imports the gateway, so both sides can use it
without a cycle.

The two rules it exists to keep:

- a task that is *blocked* on nothing says so, instead of looking like it is
  still working;
- a step that can be done without the database must not wait for it.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Literal

logger = logging.getLogger(__name__)

TaskState = Literal["pending", "running", "done", "failed"]
"""Where a startup task is. ``failed`` carries a message; everything else is a figure."""


@dataclass
class StartupTask:
    """One piece of one-time work, and how far along it is."""

    id: str
    label: str
    state: TaskState = "pending"
    done: float = 0.0
    """Work completed, in whatever unit the task reports (migrations done, bytes rebuilt)."""
    total: float = 0.0
    """Work expected, or ``0`` when it is not known up front."""
    detail: str = ""
    message: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0

    @property
    def fraction(self) -> float | None:
        """How far along, when the total is known; ``None`` for a step of unknown length."""
        if self.total <= 0:
            return None
        return max(0.0, min(1.0, self.done / self.total))

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "state": self.state,
            "done": self.done,
            "total": self.total,
            "fraction": self.fraction,
            "detail": self.detail,
            "message": self.message,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class StartupProgress:
    """The tasks one start-up runs, in the order they were declared."""

    def __init__(self) -> None:
        # Re-entrant: ``begin`` calls ``declare`` while holding it, so a plain
        # Lock would deadlock the first time a task starts.
        self._lock = threading.RLock()
        self._tasks: dict[str, StartupTask] = {}
        self._order: list[str] = []
        self.started_at = time.time()

    def declare(self, task_id: str, label: str) -> StartupTask:
        """Register a step before anything runs, so the page can list it while it waits."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                task = self._tasks[task_id] = StartupTask(id=task_id, label=label)
                self._order.append(task_id)
            return task

    def begin(self, task_id: str, *, total: float = 0.0, detail: str = "") -> None:
        with self._lock:
            task = self._tasks.get(task_id) or self.declare(task_id, task_id)
            task.state, task.total, task.detail = "running", total, detail
            task.done, task.started_at = 0.0, time.time()
        self._console(task_id, total=total, detail=detail)

    def step(self, task_id: str, done: float, *, detail: str = "", total: float | None = None) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            task.done = done
            if total is not None:
                task.total = total
            if detail:
                task.detail = detail
        self._console(task_id, done=done, detail=detail)

    def finish(self, task_id: str, *, detail: str = "") -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            task.state, task.finished_at = "done", time.time()
            if task.total > 0:
                task.done = task.total
            if detail:
                task.detail = detail
        self._console(task_id, done=task.done, finished=True)

    def fail(self, task_id: str, message: str) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            task.state, task.message, task.finished_at = "failed", message, time.time()
        logger.error("%s failed: %s", task.label, message)

    def snapshot(self) -> dict[str, Any]:
        """Every task as the management API returns it, plus whether the start-up is over."""
        with self._lock:
            tasks = [self._tasks[task_id] for task_id in self._order]
            ready = all(task.state in ("done", "failed") for task in tasks)
            return {
                "ready": ready,
                "started_at": self.started_at,
                # A step still pending is what the page should say it is waiting for.
                "waiting_for": next((task.label for task in tasks if task.state in ("pending", "running")), ""),
                "tasks": [task.as_dict() for task in tasks],
            }

    def _console(self, task_id: str, **fields: Any) -> None:
        """One line per move: the console is where an operator watches a long rebuild.

        Written to stderr, not through the root handler: a command that prints
        JSON on stdout (``hoshimi models --json``) must not have a progress line
        land in the middle of its answer.
        """
        task = self._tasks.get(task_id)
        if task is None:
            return
        # Only a terminal gets the running commentary. A command whose stdout is
        # read by another program (``--json``) or captured by a test must not
        # find "database 38%" in front of its answer; the state is still
        # available from ``snapshot`` for anything that asks.
        if not _interactive():
            return
        fraction = task.fraction
        percent = "" if fraction is None else f" {fraction * 100:3.0f}%"
        detail = f" — {fields['detail']}" if fields.get("detail") else ""
        print(f"[startup] {task.label}{percent}{detail}", file=sys.stderr, flush=True)


def _interactive() -> bool:
    """Whether a person is watching this console."""
    try:
        return sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


@dataclass
class Readiness:
    """What is usable yet, so a page can work with what is there instead of failing.

    The catalogue, the channels and the settings are readable while the database
    is still being prepared — they come from ``config.json`` and the network.
    Anything that reads or writes recorded history waits for ``database``.
    """

    database: bool = True
    """The history store is open and migrated; conversations, stats and traces need it.

    True by default: a ``Services`` built directly (tests, embedders) is handed
    an in-memory store that is already open, so nothing waits on anything. Only
    the long start sets it False while the real file is being prepared.
    """
    started_at: float = field(default_factory=time.time)
    waiting_for: str = ""
    """The label of the step still running, for the page to say why it is waiting."""

    def as_dict(self) -> dict[str, Any]:
        return {"database": self.database, "started_at": self.started_at, "waiting_for": self.waiting_for}
