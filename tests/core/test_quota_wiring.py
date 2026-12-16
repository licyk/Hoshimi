"""A lane that answers nothing of its own falls through to the quota profiles — and remembers a probe."""

from __future__ import annotations

from typing import Any

import httpx

from hoshimi.core.credits import CheckinStore, CreditsService
from hoshimi.core.db import Database
from hoshimi.core.providers.base import Account, BalanceOutcome, Provider


class Lane(Provider):
    """A lane with no balance endpoint of its own, reached by base URL and key."""

    id = "lane"
    display_name = "Lane"
    base_url = ""

    def stream_raw(self, account: Account, model: str, body: dict[str, Any]):
        yield {}


class NativeLane(Lane):
    """A lane that already answers for itself; the profiles must not be consulted."""

    id = "native"

    def balance_of(self, account: Account) -> BalanceOutcome | None:
        return BalanceOutcome(self.id, account.id, 7, unit="credit")


def _service(tmp_path: Any, handler: Any, lane: Provider) -> tuple[CreditsService, Database]:
    db = Database(tmp_path / "quota.db")
    service = CreditsService(settings=None, registry=None, store=CheckinStore(db=db))
    service._ordered = lambda pid: [(lane.id, lane)]
    return service, db


def _lane(handler: Any, base_url: str = "https://relay.example/v1") -> Lane:
    return Lane(httpx.Client(transport=httpx.MockTransport(handler)), [Account({"id": "a1", "api_key": "sk-test"})], {"base_url": base_url})


def test_each_accounts_own_base_url_decides_its_station_not_the_lanes(tmp_path: Any) -> None:
    """The ``openai`` lane is one lane with a default host, and every account
    on it points somewhere else — a Zhipu key, a MiniMax key, an Intern one.
    The station is the account's, so the profile must be chosen per account."""
    asked: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.url.host, request.url.path))
        if request.url.host == "open.bigmodel.cn":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "msg": "ok",
                    "success": True,
                    "data": {"level": "pro", "limits": [{"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 52, "nextResetTime": 1797233659748}]},
                },
            )
        if request.url.host == "api.minimax.cn":
            return httpx.Response(
                200,
                json={
                    "model_remains": [
                        {
                            "model_name": "general",
                            "end_time": 1797250807042,
                            "current_interval_remaining_percent": 100,
                            "current_weekly_status": 3,
                            "current_weekly_remaining_percent": 100,
                        }
                    ],
                    "base_resp": {"status_code": 0},
                },
            )
        return httpx.Response(404, json={})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    lane = Lane(
        client,
        [
            Account({"id": "glm", "api_key": "z", "base_url": "https://open.bigmodel.cn/api/v1"}),
            Account({"id": "mm", "api_key": "sk-cp-x", "base_url": "https://api.minimax.cn/v1"}),
        ],
        # The lane's own default, which is OpenAI's and belongs to neither.
        {"base_url": "https://api.openai.com/v1"},
    )
    service, db = _service(tmp_path, handler, lane)
    rows = {row.account: row for row in service.balance()}
    db.close()
    assert {name: (row.plan, [(w.name, w.percent_used) for w in row.windows]) for name, row in rows.items()} == {
        "glm": ("pro", [("5h", 52.0)]),
        "mm": ("", [("5h", 0.0)]),
    }
    # Neither account was asked at the lane's default host.
    assert all(host != "api.openai.com" for host, _ in asked), asked


def test_a_lanes_own_endpoint_that_only_knows_sign_ins_falls_through_for_a_key(tmp_path: Any) -> None:
    """A lane's own balance endpoint is for the credential the lane signs in
    with. A key pasted by hand is a different credential — MiniMax's
    ``credit/details`` answers 401 for an ``sk-cp-`` key — and the station's
    documented quota endpoint is what answers for it."""

    class SignInLane(Lane):
        id = "signin"

        def balance_of(self, account: Account) -> BalanceOutcome | None:
            return BalanceOutcome(self.id, account.id, None, message="HTTP 401")

    def handler(request: httpx.Request) -> httpx.Response:
        if "coding_plan/remains" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "model_remains": [
                        {
                            "model_name": "general",
                            "end_time": 1797250807042,
                            "current_interval_remaining_percent": 100,
                            "current_weekly_status": 3,
                            "current_weekly_remaining_percent": 100,
                        }
                    ],
                    "base_resp": {"status_code": 0},
                },
            )
        return httpx.Response(401, json={})

    lane = SignInLane(
        httpx.Client(transport=httpx.MockTransport(handler)),
        [Account({"id": "k1", "api_key": "sk-cp-test", "base_url": "https://api.minimax.cn/v1"})],
        {},
    )
    service, db = _service(tmp_path, handler, lane)
    rows = service.balance()
    db.close()
    assert len(rows) == 1
    assert rows[0].source == "profile", rows[0].message
    assert [(w.name, w.percent_used) for w in rows[0].windows] == [("5h", 0.0)]


def test_a_lane_without_its_own_answer_falls_through_to_a_probe(tmp_path: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/user/self":
            return httpx.Response(200, json={"data": {"quota": 500000, "used_quota": 12000}})
        return httpx.Response(404, json={"error": "not found"})

    service, db = _service(tmp_path, handler, _lane(handler))
    rows = service.balance()
    assert len(rows) == 1
    assert rows[0].source == "probe" and rows[0].available == 500000
    assert rows[0].windows[0].as_dict()["used"] == 12000.0
    # The endpoint that answered is remembered, so the next round costs one request, not twelve.
    assert [r["endpoint"] for r in db.fetchall("SELECT endpoint FROM quota_endpoints")] == ["https://relay.example/api/user/self"]
    db.close()


def test_a_remembered_endpoint_is_reused_and_a_dead_one_is_forgotten(tmp_path: Any) -> None:
    asked: list[str] = []
    alive = {"value": True}

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.path == "/api/user/self" and alive["value"]:
            return httpx.Response(200, json={"data": {"quota": 10}})
        return httpx.Response(404, json={})

    lane = _lane(handler)
    service, db = _service(tmp_path, handler, lane)
    service.balance()
    asked.clear()
    service.balance()
    assert asked == ["https://relay.example/api/user/self"], "the remembered endpoint must be used directly"

    # The station stops answering at the remembered path: the next round probes again.
    alive["value"] = False
    asked.clear()
    assert service.balance() == []
    assert len(asked) > 1
    assert db.fetchall("SELECT * FROM quota_endpoints") == []
    db.close()


def test_a_known_station_is_read_through_its_profile(tmp_path: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.deepseek.com/user/balance"
        return httpx.Response(200, json={"balance_infos": [{"currency": "CNY", "total_balance": "88.50"}]})

    lane = _lane(handler, "https://api.deepseek.com/v1")
    service, db = _service(tmp_path, handler, lane)
    rows = service.balance()
    assert rows[0].source == "profile" and rows[0].available == 88
    assert rows[0].unit == "CNY"
    db.close()


def test_a_lane_that_answers_for_itself_is_left_alone(tmp_path: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a lane with its own balance endpoint must not be probed")

    lane = NativeLane(httpx.Client(transport=httpx.MockTransport(handler)), [Account({"id": "a1", "api_key": "k"})], {"base_url": "https://relay.example/v1"})
    service, db = _service(tmp_path, handler, lane)
    rows = service.balance()
    assert rows[0].source == "native" and rows[0].available == 7
    db.close()


def test_a_lane_with_no_base_url_or_no_key_is_not_asked(tmp_path: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing to identify the station with: it must not be asked")

    no_url = Lane(httpx.Client(transport=httpx.MockTransport(handler)), [Account({"id": "a1", "api_key": "k"})], {})
    service, db = _service(tmp_path, handler, no_url)
    assert service.balance() == []

    no_key = Lane(httpx.Client(transport=httpx.MockTransport(handler)), [Account({"id": "a1"})], {"base_url": "https://relay.example/v1"})
    service._ordered = lambda pid: [("lane", no_key)]
    assert service.balance() == []
    db.close()


def test_a_station_that_fails_does_not_stop_the_sweep(tmp_path: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    service, db = _service(tmp_path, handler, _lane(handler))
    rows = service.balance()
    assert len(rows) == 1 and rows[0].available is None and rows[0].message
    db.close()
