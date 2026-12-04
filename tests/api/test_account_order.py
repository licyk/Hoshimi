"""Reordering a lane's accounts: the file and the running pool move together."""

from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from hoshimi.api.app import create_app
from hoshimi.core.config import ProviderConfig, Settings, save_settings
from hoshimi.core.context import build_services
from hoshimi.core.providers.base import Account
from hoshimi.core.providers.buddy import CodeBuddyProvider


def _services(accounts: list[dict[str, object]]):
    """A gateway over the test's isolated data directory, with one lane configured."""
    settings = Settings()
    settings.providers["buddy"] = ProviderConfig(id="buddy", enabled=True, accounts=accounts)
    save_settings(settings)
    return build_services(settings)


def _account(account_id: str) -> dict[str, object]:
    return {"id": account_id, "access_token": f"token-{account_id}"}


def test_reordering_writes_the_file_and_rebuilds_the_pool() -> None:
    services = _services([_account("first"), _account("second")])
    try:
        client = TestClient(create_app(services, serve_ui=False), base_url="http://localhost")
        response = client.put("/api/v1/providers/buddy/account-order", json={"accounts": ["second", "first"]})
        assert response.status_code == 200, response.text
        assert response.json()["account_ids"] == ["second", "first"]

        # The file is what a restart rebuilds from, so it has to carry the order.
        assert [row["id"] for row in services.settings.providers["buddy"].accounts] == ["second", "first"]
        # And the running pool moved with it, rather than waiting for a restart.
        assert [account.id for account in services.registry.providers["buddy"].accounts] == ["second", "first"]
    finally:
        services.close()


def test_an_order_that_drops_or_invents_an_account_is_refused() -> None:
    services = _services([_account("first"), _account("second")])
    try:
        client = TestClient(create_app(services, serve_ui=False), base_url="http://localhost")
        for body in ({"accounts": ["first"]}, {"accounts": ["first", "ghost"]}, {"accounts": ["first", "first"]}):
            response = client.put("/api/v1/providers/buddy/account-order", json=body)
            assert response.status_code == 400, (body, response.text)
        # Nothing moved: a refused reorder must not be a partial edit.
        assert [row["id"] for row in services.settings.providers["buddy"].accounts] == ["first", "second"]
    finally:
        services.close()


def test_the_first_account_of_the_new_order_is_asked_first() -> None:
    """The order decides who is tried when nothing has been served yet."""
    accounts = [Account(_account("first"), provider_id="buddy"), Account(_account("second"), provider_id="buddy")]
    seen: list[str] = []

    def answer(account: Account, _model: str, _body: dict[str, object]):
        seen.append(account.id)
        yield {"type": "text_delta", "text": account.id}

    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text="{}"))) as client:
        lane = CodeBuddyProvider(client, accounts)
        assert [chunk["text"] for chunk in lane.stream_using("deepseek-v4.1-flash", {}, answer)] == ["first"]
        assert seen == ["first"]
        # Taking turns: the account that just served does not serve again.
        assert [chunk["text"] for chunk in lane.stream_using("deepseek-v4.1-flash", {}, answer)] == ["second"]
