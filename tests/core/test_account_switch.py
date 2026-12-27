"""One account can be switched off while its lane stays on.

An account the operator turned off is not asked anything: no inference, no
catalogue read, no renewal, no check-in, no balance read. The lane itself is
still listed, so the switch stays reachable.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest

from hoshimi.core.config import ProviderConfig, Settings
from hoshimi.core.credits import CHECKIN_FILE_NAME, CheckinStore, CreditsService
from hoshimi.core.providers.base import Account, BalanceOutcome, ClaimOutcome, Provider, ProviderError
from hoshimi.core.refresh import Refresher
from hoshimi.core.registry import Registry


class Lane(Provider):
    """A lane that records which account every kind of request went to."""

    id = "lane"
    display_name = "Lane"

    def __init__(self, accounts: list[dict[str, Any]]) -> None:
        super().__init__(httpx.Client(), [Account(dict(raw), index=index, provider_id="lane") for index, raw in enumerate(accounts)])
        self.asked: list[tuple[str, str]] = []
        self.catalog_asked: list[str] = []

    def fallback_models(self) -> list[str]:
        return []

    def fetch_models(self) -> list[str]:
        self.catalog_asked.extend(account.id for account in self.active_accounts())
        return [f"{account.id}-model" for account in self.active_accounts()]

    def stream_raw(self, account: Account, model: str, body: dict[str, Any]) -> Any:
        self.asked.append((account.id, model))
        yield {"type": "text_delta", "text": account.id}

    def refresh_account(self, account: Account) -> bool:
        self.asked.append((account.id, "refresh"))
        return False

    def claim_daily(self, account: Account) -> ClaimOutcome | None:
        self.asked.append((account.id, "claim"))
        return ClaimOutcome(self.id, account.id, "claimed", covers_today=True)

    def balance_of(self, account: Account) -> BalanceOutcome | None:
        self.asked.append((account.id, "balance"))
        return BalanceOutcome(self.id, account.id, 10)


def _lane(*accounts: dict[str, Any]) -> Lane:
    return Lane(list(accounts))


# -- the flag itself ------------------------------------------------------- #
def test_an_account_is_on_unless_the_config_says_otherwise() -> None:
    assert Account({"id": "a"}, provider_id="lane").enabled is True
    assert Account({"id": "a", "enabled": True}, provider_id="lane").enabled is True
    assert Account({"id": "a", "enabled": False}, provider_id="lane").enabled is False
    # Only a real boolean switches it; a stray value must not read as "off".
    assert Account({"id": "a", "enabled": "false"}, provider_id="lane").enabled is True
    assert Account({"id": "a", "enabled": 0}, provider_id="lane").enabled is True


def test_the_flag_follows_the_account_data_it_is_read_from() -> None:
    account = Account({"id": "a"}, provider_id="lane")
    assert account.enabled is True
    account.data["enabled"] = False
    assert account.enabled is False


def test_active_accounts_are_the_switched_on_ones_in_order() -> None:
    lane = _lane({"id": "a"}, {"id": "b", "enabled": False}, {"id": "c"})
    assert [account.id for account in lane.active_accounts()] == ["a", "c"]
    assert [account.id for account in lane.accounts] == ["a", "b", "c"]


# -- inference ------------------------------------------------------------- #
def test_a_switched_off_account_is_never_asked_to_serve() -> None:
    lane = _lane({"id": "off", "enabled": False}, {"id": "on"})
    assert [chunk["text"] for chunk in lane.stream("on-model", {})] == ["on"]
    assert lane.asked == [("on", "on-model")]


def test_a_switched_off_account_is_not_offered_as_a_candidate() -> None:
    lane = _lane({"id": "off", "enabled": False}, {"id": "on"})
    assert [account.id for account in lane._stream_candidates("m")] == ["on"]


def test_a_turn_that_fails_on_an_enabled_account_does_not_fall_back_to_a_disabled_one() -> None:
    lane = _lane({"id": "off", "enabled": False}, {"id": "on"})
    # No second pass: with one candidate left the pool would only retry the
    # same account after a backoff, which is not what this test is about.
    lane.backoff_retries = 0

    def send(account: Account, model: str, body: dict[str, Any]) -> Any:
        lane.asked.append((account.id, model))
        raise ProviderError(503, "station is down")
        yield  # pragma: no cover - never reached

    with pytest.raises(ProviderError):
        list(lane.stream_using("m", {}, send))
    assert lane.asked == [("on", "m")]


def test_a_lane_with_every_account_off_says_so_instead_of_claiming_it_has_none() -> None:
    lane = _lane({"id": "a", "enabled": False})
    with pytest.raises(ProviderError) as caught:
        list(lane.stream("m", {}))
    assert "switched off" in str(caught.value)
    assert "No accounts configured" not in str(caught.value)
    assert lane.asked == []


def test_a_lane_with_no_accounts_at_all_still_says_it_has_none() -> None:
    lane = Lane([])
    with pytest.raises(ProviderError, match="No accounts configured"):
        list(lane.stream("m", {}))


# -- the catalogue --------------------------------------------------------- #
def test_a_switched_off_account_contributes_no_models() -> None:
    lane = _lane({"id": "off", "enabled": False}, {"id": "on"})
    assert lane.models() == ["on-model"]
    assert lane.catalog_asked == ["on"]


def test_a_lane_with_every_account_off_advertises_nothing() -> None:
    lane = _lane({"id": "a", "enabled": False})
    assert lane.models() == []
    assert lane.catalog_asked == []


# -- renewal, check-in, balances ------------------------------------------ #
def _services(lane: Lane) -> tuple[Settings, Registry, Refresher, CreditsService]:
    settings = Settings(providers={"lane": ProviderConfig(id="lane", accounts=[dict(account.data) for account in lane.accounts])})
    registry = Registry({"lane": lane})
    return settings, registry, Refresher(settings=settings, registry=registry), CreditsService(settings=settings, registry=registry, store=CheckinStore())


def test_a_switched_off_account_is_not_renewed(tmp_path: Any) -> None:
    lane = _lane({"id": "off", "enabled": False, "refresh_token": "rt"}, {"id": "on", "refresh_token": "rt"})
    _settings, _registry, refresher, credits = _services(lane)
    credits.store = CheckinStore(tmp_path / CHECKIN_FILE_NAME)
    assert [row.account for row in refresher.run_once(force=True)] == ["on"]
    assert lane.asked == [("on", "refresh")]


def test_a_switched_off_account_is_not_claimed_for(tmp_path: Any) -> None:
    lane = _lane({"id": "off", "enabled": False}, {"id": "on"})
    _settings, _registry, _refresher, credits = _services(lane)
    credits.store = CheckinStore(tmp_path / CHECKIN_FILE_NAME)
    assert [row.account for row in credits.claim()] == ["on"]
    assert lane.asked == [("on", "claim")]


def test_a_switched_off_account_is_not_asked_for_its_balance() -> None:
    lane = _lane({"id": "off", "enabled": False}, {"id": "on"})
    _settings, _registry, _refresher, credits = _services(lane)
    assert [row.account for row in credits.balance()] == ["on"]
    assert lane.asked == [("on", "balance")]


def test_a_balance_read_before_the_switch_is_dropped_from_the_next_round() -> None:
    lane = _lane({"id": "off"}, {"id": "on"})
    _settings, _registry, _refresher, credits = _services(lane)
    assert {row.account for row in credits.refresh_balances()[0]} == {"off", "on"}
    lane.accounts[0].data["enabled"] = False
    rows, _at = credits.refresh_balances()
    assert {row.account for row in rows} == {"on"}


def test_a_renewal_status_row_still_reports_a_switched_off_account() -> None:
    lane = _lane({"id": "off", "enabled": False, "refresh_token": "rt", "expires_at": str(int(time.time() * 1000))})
    _settings, _registry, refresher, _credits = _services(lane)
    rows = refresher.status()
    assert [row["account"] for row in rows] == ["off"]
    assert rows[0]["enabled"] is False


# -- lanes that read their catalogue differently --------------------------- #
def test_a_lane_that_lists_models_from_its_first_account_uses_an_active_one() -> None:
    from hoshimi.core.providers.openai_compat import OpenAiCompatProvider

    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"data": [{"id": "m"}]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        lane = OpenAiCompatProvider(
            client,
            [Account({"id": "off", "access_token": "off-token", "enabled": False}, provider_id="lane"), Account({"id": "on", "access_token": "on-token"}, provider_id="lane")],
        )
        lane.base_url = "https://example.test"
        lane.models_path = "/models"
        assert lane.fetch_models() == ["m"]
    assert seen == ["Bearer on-token"]


def test_eac_and_qoder_and_codearts_list_from_an_active_account() -> None:
    from hoshimi.core.providers.codearts import CodeArtsProvider
    from hoshimi.core.providers.eac import EacProvider
    from hoshimi.core.providers.qodercli import QoderCliProvider

    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization", ""))
        if "qoder" in str(request.url):
            return httpx.Response(200, json={"app": []})
        return httpx.Response(200, json={"data": []})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        off = Account({"id": "off", "base_url": "https://relay.test/v1", "access_token": "off-token", "enabled": False}, provider_id="eac")
        on = Account({"id": "on", "base_url": "https://relay.test/v1", "access_token": "on-token"}, provider_id="eac")
        EacProvider(client, [off, on]).fetch_models()
        assert seen and "off-token" not in seen[0] and "on-token" in seen[0]

        seen.clear()
        CodeArtsProvider(
            client,
            [
                Account({"id": "off", "access_key_id": "off-ak", "secret_access_key": "off-sk", "enabled": False}, provider_id="codearts"),
                Account({"id": "on", "access_key_id": "on-ak", "secret_access_key": "on-sk"}, provider_id="codearts"),
            ],
        ).fetch_models()
        assert any("on-ak" in header for header in seen) and all("off-ak" not in header for header in seen)

        qoder_off = Account({"id": "off", "access_token": "off-jt", "uid": "u", "enabled": False}, provider_id="qodercli")
        qoder_on = Account({"id": "on", "access_token": "on-jt", "uid": "u"}, provider_id="qodercli")
        provider = QoderCliProvider(client, [qoder_off, qoder_on])
        provider.fetch_models()
        assert qoder_off.get("access_token") == "off-jt"


def test_agg_candidates_and_declared_models_skip_switched_off_accounts() -> None:
    from hoshimi.core.providers.agg import AggProvider

    lane = AggProvider(
        httpx.Client(),
        [
            Account({"id": "off", "base_url": "https://off.example/v1", "api_key": "k1", "models": ["only-off"], "enabled": False}, provider_id="agg"),
            Account({"id": "on", "base_url": "https://on.example/v1", "api_key": "k2"}, provider_id="agg"),
        ],
    )
    assert [account.id for account in lane._stream_candidates("only-off")] == ["on"]


def test_keyless_lanes_fall_back_to_their_free_pool_when_every_account_is_off() -> None:
    from hoshimi.core.providers.kilo import KiloProvider
    from hoshimi.core.providers.opencode import OpencodeProvider

    for cls in (KiloProvider, OpencodeProvider):
        lane = cls(httpx.Client(), [Account({"id": "key", "api_key": "secret", "enabled": False}, provider_id=cls.id)])
        active = lane.active_accounts()
        assert len(active) == 1 and active[0].anonymous is True
        assert lane._stream_candidates("m")[0].anonymous is True


def test_copilot_does_not_offer_auto_when_its_only_free_account_is_off() -> None:
    from hoshimi.core.providers.configured import CopilotProvider
    from hoshimi.core.providers.copilot import AUTO_MODEL_ID

    free = Account({"id": "free", "access_token": "token", "base_url": "https://api.example.githubcopilot.com", "enabled": False}, provider_id="github-copilot")
    lane = CopilotProvider(httpx.Client(), [free])
    assert lane.models() == []
    assert AUTO_MODEL_ID not in lane.specs()


def test_native_messages_never_reaches_a_switched_off_account() -> None:
    from hoshimi.core.native_messages import MessagesRequest

    seen: list[str] = []

    class MessagesLane(Lane):
        def messages_endpoint(self, account: Account, model: str, *, count_only: bool = False) -> str | None:
            return "https://example.test/v1/messages"

    lane = MessagesLane([{"id": "off", "enabled": False}, {"id": "on"}])

    def fake_stream(provider: Provider, account: Account, model: str, context: Any) -> Any:
        seen.append(account.id)
        yield {"type": "messages_response", "data": {}}

    import hoshimi.core.registry as registry_mod

    original = registry_mod.stream_native_messages
    registry_mod.stream_native_messages = fake_stream
    try:
        registry = Registry({"lane": lane})
        context = MessagesRequest(body={"model": "lane/m", "messages": []}, count_only=False)
        gen = registry.native_messages("lane/m", context)
        out = list(gen) if gen is not None else []
    finally:
        registry_mod.stream_native_messages = original
    assert seen == ["on"]
    assert out == [{"type": "messages_response", "data": {}}]


# -- persistence & login --------------------------------------------------- #
def test_a_relogin_keeps_an_account_switched_off() -> None:
    import json

    from hoshimi.core.login import LoginManager
    from hoshimi.core.login.manager import LoginSession
    from hoshimi.core.paths import config_file_path

    raw = {"id": "selected", "access_token": "old", "refresh_token": "old-refresh", "enabled": False, "models": ["model"]}
    settings = Settings(providers={"openai": ProviderConfig(id="openai", accounts=[raw])})
    from hoshimi.core.config import save_settings

    save_settings(settings)
    manager = LoginManager(settings, client=httpx.Client())
    session = LoginSession(id="attempt", provider="openai", replace_account_id="selected", original_account=dict(raw))

    def flow(_client: Any, report: Any) -> dict[str, Any]:
        report("https://login.example")
        return {"access_token": "new", "account_id": "different-user"}

    try:
        manager._run(session, flow)
        assert session.status == "succeeded", session.message
        accounts = json.loads(config_file_path().read_text(encoding="utf-8"))["providers"]["openai"]["accounts"]
        assert len(accounts) == 1 and accounts[0]["enabled"] is False and accounts[0]["access_token"] == "new"
    finally:
        manager.close()
