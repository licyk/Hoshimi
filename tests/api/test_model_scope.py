"""`server.model_catalog_scope`: pooled, account-tagged and legacy bare catalogues."""

from __future__ import annotations

from fastapi.testclient import TestClient

from hoshimi.api.app import create_app
from hoshimi.core.config import Settings
from hoshimi.core.context import Services
from hoshimi.core.providers.base import Account
from hoshimi.core.registry import Registry
from tests.conftest import FakeProvider


class _MultiAccountFake(FakeProvider):
    def __init__(self) -> None:
        accounts = [
            Account({"id": "acc-a", "access_token": "a"}, index=0, provider_id="fake"),
            Account({"id": "acc-off", "access_token": "off", "enabled": False}, index=1, provider_id="fake"),
            Account({"id": "acc-b", "access_token": "b", "models": ["fake-2"]}, index=2, provider_id="fake"),
        ]
        super().__init__(accounts=accounts)
        self._account_rows = {"acc-a": {"fake-1": {}, "fake-2": {}}, "acc-b": {"fake-2": {}}}

    def models(self) -> list[str]:
        return ["fake-1", "fake-2"]

    def _stream_candidates(self, model: str):
        return [a for a in self.active_accounts() if model in self._account_rows.get(a.id, {})]


def _app_services() -> Services:
    lane = _MultiAccountFake()
    lane.id = "fake"
    return Services(settings=Settings(check_updates=False), registry=Registry({"fake": lane}))


def test_scoped_catalogue_lists_each_provider_pool_once_with_pool_accounts() -> None:
    with TestClient(create_app(_app_services(), serve_ui=False), base_url="http://localhost") as client:
        openai_rows = client.get("/v1/models").json()["data"]
        assert [(r["id"], r["owned_by"]) for r in openai_rows] == [("fake/fake-1", "fake"), ("fake/fake-2", "fake")]
        assert openai_rows[0]["accounts"] == ["acc-a"]  # acc-off is switched off; acc-b lacks fake-1
        assert openai_rows[1]["accounts"] == ["acc-a", "acc-b"]

        limited = client.get("/v1/models?limit=1").json()["data"]
        assert limited == openai_rows[:1]

        management = client.get("/api/v1/models").json()["data"]
        assert [r["id"] for r in management] == ["fake/fake-1", "fake/fake-2"]
        assert management[0]["accounts"] == ["acc-a"]
        assert management[1]["accounts"] == ["acc-a", "acc-b"]


def test_account_scope_tags_each_account_without_locking_it() -> None:
    services = _app_services()
    with TestClient(create_app(services, serve_ui=False), base_url="http://localhost") as client:
        assert client.patch("/api/v1/settings", json={"server": {"model_catalog_scope": "account"}}).status_code == 200

        openai_rows = client.get("/v1/models").json()["data"]
        assert [(r["id"], r["owned_by"], r["accounts"]) for r in openai_rows] == [
            ("fake/acc-a/fake-1", "fake", ["acc-a"]),
            ("fake/acc-a/fake-2", "fake", ["acc-a"]),
            ("fake/acc-b/fake-2", "fake", ["acc-b"]),
        ]
        management = client.get("/api/v1/models").json()["data"]
        assert [r["id"] for r in management] == ["fake/acc-a/fake-1", "fake/acc-a/fake-2", "fake/acc-b/fake-2"]
        assert management[2]["accounts"] == ["acc-b"]

        # Every spelling routes to the whole pool; replies echo the request as asked.
        for requested in ("fake-2", "fake/fake-2", "fake/acc-a/fake-2", "fake/acc-b/fake-2"):
            reply = client.post("/v1/chat/completions", json={"model": requested, "messages": [{"role": "user", "content": "hi"}], "stream": False})
            assert reply.status_code == 200
            assert reply.json()["model"] == requested


def test_settings_patch_switches_catalogue_immediately_without_rebuilding_pool() -> None:
    services = _app_services()
    providers_before = services.registry.providers["fake"]
    with TestClient(create_app(services, serve_ui=False), base_url="http://localhost") as client:
        assert client.get("/api/v1/settings").json()["server"]["model_catalog_scope"] == "provider"

        patched = client.patch("/api/v1/settings", json={"server": {"model_catalog_scope": "bare"}})
        assert patched.status_code == 200
        assert patched.json()["server"]["model_catalog_scope"] == "bare"
        assert services.registry.providers["fake"] is providers_before
        assert [r["id"] for r in client.get("/v1/models").json()["data"]] == ["fake-1", "fake-2"]
        assert [r["id"] for r in client.get("/api/v1/models").json()["data"]] == ["fake-1", "fake-2"]
        assert [r["accounts"] for r in client.get("/api/v1/models").json()["data"]] == [[], []]

        patched = client.patch("/api/v1/settings", json={"server": {"model_catalog_scope": "provider"}})
        assert patched.status_code == 200
        assert [r["id"] for r in client.get("/v1/models").json()["data"]] == ["fake/fake-1", "fake/fake-2"]


def test_bare_and_prefixed_requests_still_route_to_pool_when_scoped() -> None:
    with TestClient(create_app(_app_services(), serve_ui=False), base_url="http://localhost") as client:
        for requested in ("fake-1", "fake/fake-1"):
            reply = client.post("/v1/chat/completions", json={"model": requested, "messages": [{"role": "user", "content": "hi"}], "stream": False})
            assert reply.status_code == 200
            assert reply.json()["model"] == "fake/fake-1"
            assert "echo:fake-1:" in reply.json()["choices"][0]["message"]["content"]
