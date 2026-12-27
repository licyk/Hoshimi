"""The per-account switch: a dedicated endpoint, everything else refused."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hoshimi.core.config import ProviderConfig
from hoshimi.core.paths import config_file_path


def _install(services: Any, provider: str = "fake", *accounts: dict[str, Any]) -> None:
    candidate = copy.deepcopy(services.settings)
    candidate.providers[provider] = ProviderConfig(id=provider, enabled=True, accounts=list(accounts))
    services.apply_settings(candidate)
    from hoshimi.core.config import save_settings

    save_settings(candidate)


def _channel(client: TestClient, provider: str = "fake") -> dict[str, Any]:
    report = client.get("/api/v1/channels").json()
    return next(row for row in report["channels"] if row["id"] == provider)


def _account_row(client: TestClient, account_id: str, provider: str = "fake") -> dict[str, Any]:
    return next(row for row in _channel(client, provider)["accounts"] if row["id"] == account_id)


# -- the dedicated endpoint ------------------------------------------------ #
def test_the_switch_writes_the_config_and_reports_it_on_the_channel(client: Any, services: Any) -> None:
    _install(services, "fake", {"id": "one", "access_token": "t"}, {"id": "two", "access_token": "t"})
    assert _account_row(client, "one")["enabled"] is True

    response = client.patch("/api/v1/providers/fake/accounts/one/enabled", json={"enabled": False})
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is False

    saved = json.loads(config_file_path().read_text(encoding="utf-8"))
    assert saved["providers"]["fake"]["accounts"] == [
        {"id": "one", "access_token": "t", "enabled": False},
        {"id": "two", "access_token": "t"},
    ]
    assert _account_row(client, "one")["enabled"] is False
    assert _account_row(client, "two")["enabled"] is True

    on = client.patch("/api/v1/providers/fake/accounts/one/enabled", json={"enabled": True})
    assert on.status_code == 200 and on.json()["enabled"] is True
    assert _account_row(client, "one")["enabled"] is True
    saved = json.loads(config_file_path().read_text(encoding="utf-8"))
    assert "enabled" not in saved["providers"]["fake"]["accounts"][0]


def test_the_switch_changes_the_live_pool_without_rebuilding_the_lane(client: Any, services: Any) -> None:
    _install(services, "fake", {"id": "one", "access_token": "t"}, {"id": "two", "access_token": "t"})
    lane = services.registry.providers["fake"]
    lane.cooler.hold("fake", "two", 60, reason="rate_limited")
    lane.accounts[1].needs_login = True
    account = lane.accounts[0]

    assert client.patch("/api/v1/providers/fake/accounts/one/enabled", json={"enabled": False}).status_code == 200
    assert services.registry.providers["fake"] is lane
    assert lane.accounts[0] is account
    assert account.enabled is False
    assert lane.accounts[1].needs_login is True
    assert lane.cooler.blocked("fake", "two") is True
    assert [a.id for a in lane.active_accounts()] == ["two"]

    # A setting stored in settings.providers stays in step for later saves.
    assert services.settings.providers["fake"].accounts[0]["enabled"] is False


def test_the_switch_invalidates_the_cached_catalogue(client: Any, services: Any) -> None:
    _install(services, "fake", {"id": "one", "access_token": "t"}, {"id": "two", "access_token": "t"})
    lane = services.registry.providers["fake"]
    lane._models_cache = ["fake-1", "fake-2"]
    lane._models_expires_at = 9_999_999_999.0
    client.get("/api/v1/providers")
    services.registry.discovery.cached(lane)

    assert client.patch("/api/v1/providers/fake/accounts/one/enabled", json={"enabled": False}).status_code == 200
    assert lane._models_cache is None
    assert services.registry.discovery.cached(lane).specs == {}


def test_switching_the_last_account_off_keeps_the_lane_listed_and_says_so(client: Any, services: Any) -> None:
    _install(services, "fake", {"id": "one", "access_token": "t"})
    assert client.patch("/api/v1/providers/fake/accounts/one/enabled", json={"enabled": False}).status_code == 200

    providers = {row["id"]: row for row in client.get("/api/v1/providers").json()}
    assert "fake" in providers
    assert providers["fake"]["enabled"] is True
    assert providers["fake"]["accounts"] == 1
    assert providers["fake"]["account_ids"] == ["one"]

    fake = _channel(client)
    assert fake["enabled"] is True and fake["configured"] is True
    # Nothing on the lane can serve, so it shows as off — and stays listed.
    assert fake["status"] == "disabled"
    assert [row["id"] for row in fake["accounts"]] == ["one"]

    response = client.post("/v1/chat/completions", json={"model": "fake/fake-1", "stream": False, "messages": [{"role": "user", "content": "hi"}]})
    assert response.status_code == 401
    assert "switched off" in response.json()["error"]["message"]
    assert services.registry.providers["fake"].seen == []


def test_a_switched_off_account_does_not_turn_its_lane_into_needs_attention(client: Any, services: Any) -> None:
    _install(services, "fake", {"id": "off", "access_token": "t"}, {"id": "on", "access_token": "t"})
    lane = services.registry.providers["fake"]
    lane.accounts[0].needs_login = True
    lane.accounts[0].data["expires_at"] = 1_234_567_890_000
    lane.cooler.hold("fake", "off", 60, reason="rate_limited")
    assert _channel(client)["status"] == "attention"

    client.patch("/api/v1/providers/fake/accounts/off/enabled", json={"enabled": False})
    fake = _channel(client)
    assert fake["status"] == "ok"
    row = _account_row(client, "off")
    assert (row["needs_login"], row["cooled_reason"], row["expires_at"]) == (True, "rate_limited", 1_234_567_890_000)
    # The problems banner on the page reads state, so a switched-off row must not report one.
    assert row["enabled"] is False


def test_the_switch_works_for_an_account_named_from_its_position(client: Any, services: Any) -> None:
    _install(services, "fake", {"access_token": "t"})
    response = client.patch("/api/v1/providers/fake/accounts/fake-0/enabled", json={"enabled": False})
    assert response.status_code == 200
    saved = json.loads(config_file_path().read_text(encoding="utf-8"))
    assert saved["providers"]["fake"]["accounts"][0]["enabled"] is False


def test_the_switch_works_for_a_sign_in_account(client: Any, services: Any) -> None:
    _install(services, "openai", {"id": "browser", "access_token": "t", "_hoshimi_login": "browser"})
    response = client.patch("/api/v1/providers/openai/accounts/browser/enabled", json={"enabled": False})
    assert response.status_code == 200, response.text
    assert _account_row(client, "browser", "openai")["enabled"] is False


def test_the_switch_refuses_unknown_accounts_and_non_booleans_without_writing(client: Any, services: Any) -> None:
    _install(services, "fake", {"id": "one", "access_token": "t"})
    before = config_file_path().read_bytes()
    assert client.patch("/api/v1/providers/fake/accounts/ghost/enabled", json={"enabled": False}).status_code == 404
    assert client.patch("/api/v1/providers/unknown/accounts/one/enabled", json={"enabled": False}).status_code == 404
    assert client.patch("/api/v1/providers/fake/accounts/one/enabled", json={"enabled": "false"}).status_code == 422
    assert client.patch("/api/v1/providers/fake/accounts/one/enabled", json={}).status_code == 422
    assert config_file_path().read_bytes() == before


def test_a_failed_write_leaves_the_running_account_on(client: Any, services: Any, monkeypatch: Any) -> None:
    _install(services, "fake", {"id": "one", "access_token": "t"})
    before = copy.deepcopy(services.settings.providers["fake"].accounts)

    def fail(_settings: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("hoshimi.api.routers.providers.save_settings", fail)
    with pytest.raises(OSError):
        client.patch("/api/v1/providers/fake/accounts/one/enabled", json={"enabled": False})
    assert services.registry.providers["fake"].accounts[0].enabled is True
    assert services.settings.providers["fake"].accounts == before


# -- the switch cannot be set anywhere else -------------------------------- #
def test_patch_settings_cannot_carry_an_accounts_switch_at_all(client: Any, services: Any) -> None:
    _install(services, "fake", {"id": "one", "access_token": "t", "enabled": False}, {"id": "two", "access_token": "t"})
    before = config_file_path().read_bytes()

    # A client that replaces `accounts` without knowing about the switch must
    # not silently turn a switched-off account back on.
    replace = client.patch("/api/v1/settings", json={"providers": {"fake": {"accounts": [{"id": "one", "access_token": "t"}, {"id": "two", "access_token": "t"}]}}})
    assert replace.status_code == 200, replace.text
    assert replace.json()["providers"]  # settings view answers normally
    assert services.registry.providers["fake"].accounts[0].enabled is False
    assert services.registry.providers["fake"].accounts[1].enabled is True
    saved = json.loads(config_file_path().read_text(encoding="utf-8"))
    assert saved["providers"]["fake"]["accounts"][0]["enabled"] is False
    before = config_file_path().read_bytes()
    # Even an account that happens to carry `enabled` in config.json.
    carry = client.patch("/api/v1/settings", json={"providers": {"fake": {"accounts": [{"id": "one", "access_token": "t", "enabled": False}]}}})
    assert carry.status_code == 400
    off = client.patch("/api/v1/settings", json={"providers": {"fake": {"accounts": [{"id": "one", "access_token": "t", "enabled": True}]}}})
    assert off.status_code == 400

    assert config_file_path().read_bytes() == before
    assert services.registry.providers["fake"].accounts[0].enabled is False


def test_patch_settings_still_saves_a_providers_accounts_when_it_does_not_touch_the_switch(client: Any, services: Any) -> None:
    _install(services, "fake", {"id": "one", "access_token": "t", "enabled": False})
    # A hand-edited config file may already carry "enabled": false; a settings
    # save that replaces accounts with entries that do not name the switch is
    # adding new accounts, and those start on. (Refusing it would make an old
    # config impossible to save after one account was switched off.)
    response = client.patch("/api/v1/settings", json={"providers": {"fake": {"accounts": [{"id": "fresh", "access_token": "t"}]}}})
    assert response.status_code == 200, response.text
    saved = json.loads(config_file_path().read_text(encoding="utf-8"))
    assert saved["providers"]["fake"]["accounts"] == [{"id": "fresh", "access_token": "t"}]


def test_adding_an_account_cannot_preset_its_switch(client: Any, services: Any) -> None:
    _install(services, "fake")
    before = config_file_path().read_bytes() if config_file_path().exists() else None
    response = client.post("/api/v1/providers/fake/accounts", json={"account": {"access_token": "t", "enabled": False}})
    assert response.status_code == 400
    if before is not None:
        assert config_file_path().read_bytes() == before
    assert "fake" not in services.settings.providers or not services.settings.providers["fake"].accounts


def test_editing_credentials_keeps_the_switch_and_cannot_change_it(client: Any, services: Any) -> None:
    _install(services, "openai", {"id": "mine", "api_key": "old", "enabled": False})
    # A form read must not offer `enabled` as an editable field.
    detail = client.get("/api/v1/providers/openai/accounts/mine").json()
    assert "enabled" not in detail["account"]
    assert [field["key"] for field in detail["form"]["fields"]] != ["enabled"]
    assert all(field["key"] != "enabled" for field in detail["form"]["fields"])

    refused = client.put("/api/v1/providers/openai/accounts/mine", json={"account": {"api_key": "new", "enabled": True}})
    assert refused.status_code == 400

    ok = client.put("/api/v1/providers/openai/accounts/mine", json={"account": {"api_key": "new"}})
    assert ok.status_code == 200, ok.text
    saved = json.loads(config_file_path().read_text(encoding="utf-8"))["providers"]["openai"]["accounts"]
    assert saved == [{"id": "mine", "api_key": "new", "enabled": False, "_hoshimi_login": "config"}]
    assert services.registry.providers["openai"].accounts[0].enabled is False


def test_config_set_cannot_set_an_accounts_switch_either() -> None:
    from typer.testing import CliRunner

    from hoshimi.cli.app import get_app

    runner = CliRunner()
    accounts = json.dumps([{"id": "one", "access_token": "t", "enabled": False}])
    refused = runner.invoke(get_app(), ["config", "set", "providers.cline.accounts", accounts])
    assert refused.exit_code != 0
    assert not config_file_path().exists() or "enabled" not in json.loads(config_file_path().read_text(encoding="utf-8")).get("providers", {}).get("cline", {})

    # Replacing the accounts list without `enabled` keeps an existing switch.
    plain = json.dumps([{"id": "one", "access_token": "t"}])
    assert runner.invoke(get_app(), ["config", "set", "providers.cline.accounts", plain]).exit_code == 0
    raw = json.loads(config_file_path().read_text(encoding="utf-8"))
    raw["providers"]["cline"]["accounts"][0]["enabled"] = False
    config_file_path().write_text(json.dumps(raw), encoding="utf-8")
    assert runner.invoke(get_app(), ["config", "set", "providers.cline.accounts", plain]).exit_code == 0
    saved = json.loads(config_file_path().read_text(encoding="utf-8"))
    assert saved["providers"]["cline"]["accounts"] == [{"id": "one", "access_token": "t", "enabled": False}]
