"""Balances are read on a timer, served from a snapshot, and re-read on demand.

A page that opens must not cost every station a round trip, and a number an
operator reads must have a time beside it: the two halves of that are what
these tests pin.
"""

from __future__ import annotations

import httpx
import pytest

from hoshimi.api.app import create_app
from hoshimi.core.config import ProviderConfig, Settings, save_settings
from hoshimi.core.context import build_services
from hoshimi.core.credits import BALANCE_FIRST_DELAY_SECONDS, BALANCE_INTERVAL_SECONDS, BALANCE_STALE_AFTER_SECONDS, FIRST_CHECKIN_DELAY_SECONDS, CheckinStore, CreditsService
from hoshimi.core.providers.base import Account, BalanceOutcome, Provider
from hoshimi.core.registry import Registry


class _Lane(Provider):
    """A lane whose balance endpoint answers what the test scripts."""

    def __init__(self, provider_id: str, available: int | None, *, calls: list[str] | None = None) -> None:
        super().__init__(httpx.Client(), [Account({"id": f"{provider_id}-0"}, provider_id=provider_id)])
        self.id = provider_id
        self.available = available
        self.calls = calls if calls is not None else []

    def fallback_models(self) -> list[str]:
        return ["m"]

    def stream_raw(self, account: Account, model: str, body: dict):
        yield {"type": "text_delta", "text": "ok"}

    def balance_of(self, account: Account) -> BalanceOutcome | None:
        self.calls.append(account.id)
        return BalanceOutcome(self.id, account.id, self.available, unit="credit")


def _service(*lanes: _Lane) -> CreditsService:
    settings = Settings()
    registry = Registry({lane.id: lane for lane in lanes})
    return CreditsService(settings=settings, registry=registry, store=CheckinStore())


def test_reading_the_snapshot_asks_no_station() -> None:
    lane = _Lane("buddy", 500)
    service = _service(lane)

    rows, at = service.balance_snapshot()

    assert rows == [] and at == 0.0
    assert lane.calls == [], "a page open spent a round trip per account"


def test_the_refresh_interval_is_five_minutes_and_stale_follows_it() -> None:
    assert BALANCE_INTERVAL_SECONDS == 5 * 60
    # Never mark a reading stale before the next scheduled round has had its chance to run.
    assert BALANCE_STALE_AFTER_SECONDS > BALANCE_INTERVAL_SECONDS


def test_the_timer_waits_the_balance_interval_between_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    lane = _Lane("buddy", 500)
    service = _service(lane)
    rounds: list[int] = []
    monkeypatch.setattr(service, "refresh_balances", lambda provider_id=None: (rounds.append(len(rounds)), ([], 1.0))[1])
    waits: list[float] = []

    class _Stop:
        def is_set(self) -> bool:
            return len(rounds) >= 3

        def wait(self, seconds: float) -> bool:
            waits.append(seconds)
            return len(rounds) >= 3

    monkeypatch.setattr(service, "_balance_stop", _Stop())
    service._balance_loop()
    assert len(rounds) == 3
    assert waits[0] == BALANCE_FIRST_DELAY_SECONDS
    assert all(w == BALANCE_INTERVAL_SECONDS for w in waits[1:])
    assert len(waits) >= 3


def test_a_refresh_round_is_what_asks_the_stations() -> None:
    lane = _Lane("buddy", 500)
    service = _service(lane)

    rows, at = service.refresh_balances()

    assert [(row.provider, row.account, row.available) for row in rows] == [("buddy", "buddy-0", 500)]
    assert at > 0
    assert lane.calls == ["buddy-0"]
    # And the snapshot now answers without asking again.
    assert service.balance_snapshot()[0] == rows
    assert lane.calls == ["buddy-0"]


def test_a_narrowed_round_leaves_other_lanes_reading_alone() -> None:
    """The refresh button on one channel must not spend every other station's quota."""
    buddy = _Lane("buddy", 500)
    other = _Lane("zhipu", 900)
    service = _service(buddy, other)
    service.refresh_balances()
    buddy.calls.clear()
    other.calls.clear()
    buddy.available = 400

    rows, _at = service.refresh_balances("buddy")

    assert other.calls == [], "a narrowed round asked a lane it was not for"
    assert buddy.calls == ["buddy-0"]
    # The other lane keeps the reading it already had.
    assert {(row.provider, row.available) for row in rows} == {("buddy", 400)}
    assert {(row.provider, row.available) for row in service.balance_snapshot()[0]} == {("buddy", 400), ("zhipu", 900)}


def test_the_api_serves_the_snapshot_and_refreshes_on_request() -> None:
    lane = _Lane("buddy", 500)
    service = _service(lane)
    settings = Settings()
    settings.providers["buddy"] = ProviderConfig(id="buddy", enabled=True, accounts=[{"id": "buddy-0", "access_token": "t"}])
    save_settings(settings)
    services = build_services(settings)
    services.credits = service
    try:
        from fastapi.testclient import TestClient

        client = TestClient(create_app(services, serve_ui=False), base_url="http://localhost")
        # Nothing read yet: an empty snapshot that says it is stale, never "zero credits".
        opening = client.get("/api/v1/credits").json()
        assert opening["rows"] == [] and opening["balances_stale"] is True and opening["balances_at"] == 0.0
        assert lane.calls == []

        refreshed = client.post("/api/v1/credits/refresh", json={"provider": "buddy"}).json()
        assert [(row["account"], row["available"]) for row in refreshed["rows"]] == [("buddy-0", 500)]
        assert refreshed["at"] > 0

        after = client.get("/api/v1/credits").json()
        assert [(row["account"], row["available"]) for row in after["rows"]] == [("buddy-0", 500)]
        assert after["balances_stale"] is False
    finally:
        services.close()


def test_a_reading_goes_stale_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """The timestamp is what makes an old number honest rather than a lie."""
    lane = _Lane("buddy", 500)
    service = _service(lane)
    service.refresh_balances()
    moment = service.balance_snapshot()[1]

    monkeypatch.setattr("hoshimi.api.routers.credits.time.time", lambda: moment + BALANCE_STALE_AFTER_SECONDS + 1)

    settings = Settings()
    settings.providers["buddy"] = ProviderConfig(id="buddy", enabled=True, accounts=[{"id": "buddy-0", "access_token": "t"}])
    save_settings(settings)
    services = build_services(settings)
    services.credits = service
    try:
        from fastapi.testclient import TestClient

        client = TestClient(create_app(services, serve_ui=False), base_url="http://localhost")
        body = client.get("/api/v1/credits").json()
        assert body["balances_stale"] is True
        assert body["rows"] != [], "a stale reading is still worth showing, with its age"
    finally:
        services.close()


def test_the_timer_reads_once_soon_after_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page opened on a fresh gateway must already have a number to show.

    The check-in sweep waits half a minute so a boot does not stampede the
    stations; a balance read is a page's opening question, so it cannot wait
    for the same delay — the page would show every account with no credit
    beside it and no way to ask for one without a person clicking refresh.
    """
    lane = _Lane("buddy", 500)
    service = _service(lane)
    rounds: list[float] = []
    monkeypatch.setattr(service, "refresh_balances", lambda provider_id=None: (rounds.append(1.0), ([], 0.0))[1])
    # The loop's own wait is what the test measures, so it is recorded rather than slept.
    waits: list[float] = []

    class _Stop:
        def is_set(self) -> bool:
            return len(waits) >= 2

        def wait(self, seconds: float) -> bool:
            waits.append(seconds)
            return self.is_set()

    monkeypatch.setattr(service, "_balance_stop", _Stop())
    service._balance_loop()

    assert waits[0] == BALANCE_FIRST_DELAY_SECONDS
    assert waits[0] < FIRST_CHECKIN_DELAY_SECONDS
    assert rounds, "the first balance round never ran"
