"""An account can be named, whichever kind of credential it carries."""

from __future__ import annotations

from typing import Any


def _add(client: Any, provider: str = "openai", **account: Any) -> str:
    body = {"account": {"api_key": "sk-test", "base_url": "https://relay.example/v1", **account}}
    response = client.post(f"/api/v1/providers/{provider}/accounts", json=body)
    assert response.status_code == 200, response.text
    return response.json()["account"]


def _name_of(client: Any, provider: str, account_id: str) -> str:
    rows = client.get("/api/v1/channels").json()["channels"]
    channel = next(row for row in rows if row["id"] == provider)
    return next(a["name"] for a in channel["accounts"] if a["id"] == account_id)


def test_a_keyed_account_can_be_named_when_it_is_added(client) -> None:
    account_id = _add(client, name="work relay")
    assert _name_of(client, "openai", account_id) == "work relay"


def test_an_unnamed_account_reports_an_empty_name_so_the_page_can_show_its_id(client) -> None:
    account_id = _add(client)
    assert _name_of(client, "openai", account_id) == ""


def test_a_name_can_be_given_and_taken_away_without_touching_the_credential(client) -> None:
    account_id = _add(client)
    renamed = client.patch(f"/api/v1/providers/openai/accounts/{account_id}/name", json={"name": "personal"})
    assert renamed.status_code == 200, renamed.text
    assert _name_of(client, "openai", account_id) == "personal"
    # The credential is exactly as it was: a name is a label, not an edit.
    detail = client.get(f"/api/v1/providers/openai/accounts/{account_id}").json()["account"]
    assert detail["api_key"] == "sk-test" and detail["base_url"] == "https://relay.example/v1"
    cleared = client.patch(f"/api/v1/providers/openai/accounts/{account_id}/name", json={"name": ""})
    assert cleared.status_code == 200
    assert _name_of(client, "openai", account_id) == ""


def test_a_sign_in_account_can_be_named_even_though_its_credential_is_not_editable(client) -> None:
    """Renaming is not editing: a sign-in credential has no form field for the
    operator to change, but what they call the account is theirs."""
    # A lane with no account yet: append one the way a finished sign-in would.
    response = client.post(
        "/api/v1/providers/codex/accounts",
        json={"account": {"access_token": "t", "_hoshimi_login": "browser"}},
    )
    assert response.status_code == 200, response.text
    account_id = response.json()["account"]

    renamed = client.patch(f"/api/v1/providers/codex/accounts/{account_id}/name", json={"name": "my chatgpt"})
    assert renamed.status_code == 200, renamed.text
    assert _name_of(client, "codex", account_id) == "my chatgpt"
    # The same account, still the same id and the same credential.
    detail = client.get(f"/api/v1/providers/codex/accounts/{account_id}").json()
    assert detail["account"]["id"] == account_id
    assert detail["account"]["access_token"] == "t"


def test_a_name_is_refused_when_it_is_not_a_name(client) -> None:
    account_id = _add(client)
    # Too long is refused by the shape of the request itself.
    too_long = client.patch(f"/api/v1/providers/openai/accounts/{account_id}/name", json={"name": "x" * 65})
    assert too_long.status_code == 422, too_long.text
    # A line break is refused by the endpoint, with words the operator can read.
    control = client.patch(f"/api/v1/providers/openai/accounts/{account_id}/name", json={"name": "two\nlines"})
    assert control.status_code == 400, control.text
    assert "name" in control.json()["message"].lower()
    # And neither attempt changed what the account is called.
    assert _name_of(client, "openai", account_id) == ""
