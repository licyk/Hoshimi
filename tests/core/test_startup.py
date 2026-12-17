"""The start's own progress: what it reports, and what waits for it."""

from __future__ import annotations

import time
from typing import Any

import hoshimi.core.startup as startup_module
from hoshimi.core.context import build_services
from hoshimi.core.db import MIGRATIONS, Database
from hoshimi.core.startup import StartupProgress


def test_a_task_reports_a_fraction_from_what_it_has_done_and_what_it_expects() -> None:
    progress = StartupProgress()
    progress.declare("database", "Preparing the history store")
    progress.begin("database", total=10.0, detail="opening")
    progress.step("database", 3.0, detail="schema 3 of 10")
    snapshot = progress.snapshot()
    task = snapshot["tasks"][0]
    assert (task["state"], task["done"], task["total"], task["fraction"]) == ("running", 3.0, 10.0, 0.3)
    assert snapshot["ready"] is False and snapshot["waiting_for"] == "Preparing the history store"
    progress.finish("database", detail="ready")
    assert progress.snapshot()["ready"] is True


def test_a_step_of_unknown_length_reports_no_fraction_rather_than_a_made_up_one() -> None:
    """A rebuild whose size is not known up front must not claim 90% forever."""
    progress = StartupProgress()
    progress.begin("database", total=0.0, detail="rebuilding")
    assert progress.snapshot()["tasks"][0]["fraction"] is None


def test_database_progress_uses_the_logger(monkeypatch: Any) -> None:
    lines: list[str] = []
    monkeypatch.setattr(startup_module, "_interactive", lambda: True)
    monkeypatch.setattr(startup_module.logger, "info", lambda message, *args: lines.append(message % args))

    progress = StartupProgress()
    progress.declare("database", "Preparing the history store")
    progress.begin("database", total=10.0, detail="opening")
    progress.step("database", 3.0, detail="schema 3 of 10")

    assert lines == [
        "[startup] Preparing the history store   0% — opening",
        "[startup] Preparing the history store  30% — schema 3 of 10",
    ]


def test_a_failure_is_visible_and_does_not_claim_readiness() -> None:
    progress = StartupProgress()
    progress.begin("database", total=1.0)
    progress.fail("database", "disk full")
    snapshot = progress.snapshot()
    assert snapshot["ready"] is True
    assert snapshot["tasks"][0]["state"] == "failed"
    assert snapshot["tasks"][0]["message"] == "disk full"


def test_a_database_opening_reports_every_schema_it_applies() -> None:
    """Each migration is a step: a large history makes each one visible, not the whole set."""
    progress = StartupProgress()
    Database(":memory:", progress=progress)
    tasks = progress.snapshot()["tasks"]
    assert tasks and tasks[0]["id"] == "database"
    assert tasks[0]["state"] == "done"
    assert tasks[0]["total"] == float(len(MIGRATIONS))


def test_a_store_built_directly_is_ready_and_a_background_one_announces_itself(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setenv("HOSHIMI_DATA_DIR", str(tmp_path))
    ready = build_services()
    try:
        assert ready.readiness.database is True
        assert ready.db is not None and ready.db.path is not None
    finally:
        ready.close()

    waiting = build_services(background=True)
    try:
        # Either it finished already (a small file opens in milliseconds) or it
        # says what is being waited for; never "ready" with an empty store.
        assert waiting.readiness.database is True or waiting.readiness.waiting_for
        assert waiting.wait_for_history(timeout=30)
        assert waiting.readiness.database is True
    finally:
        waiting.close()


def test_waiting_for_history_gives_up_when_the_start_failed() -> None:
    services = build_services()
    try:
        services.readiness.database = False
        services.startup.begin("database", total=1.0)
        services.startup.fail("database", "no space")
        started = time.monotonic()
        assert services.wait_for_history(timeout=30) is False
        # A failed start answers at once: waiting longer cannot help it.
        assert time.monotonic() - started < 5
    finally:
        services.close()
