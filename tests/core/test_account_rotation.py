"""One account's refusal is another account's turn — for the model it named.

Measured on this install (2026-12-04): ``buddy`` holds two CodeBuddy accounts,
and the first one answers HTTP 429 for ``deepseek-v4.1-flash`` while
``deepseek-v4-flash`` still serves on the *same* account, and the second
account serves both. So the refusal is neither about the credential nor about
the whole account: it is one account, for one model. Three consequences are
pinned here, and each of them used to be a wasted turn:

* a 429 that names an account rotates to the next account instead of being
  raised at once;
* the hold it leaves behind is scoped to that model, so the account keeps
  serving every other id;
* a turn asks *every* account that advertises the model before it fails, and
  the next turn starts where the last one ended, so the pool takes turns
  rather than always beginning at the first account.
"""

from __future__ import annotations

import httpx
import pytest

from hoshimi.core.providers.base import (
    Account,
    Provider,
    ProviderError,
    QuotaExceeded,
    RequestThrottled,
)


class _Lane(Provider):
    """Accounts that refuse one id on demand, so the pool's order is visible."""

    id = "lane"

    def __init__(self, accounts: list[Account], refused: dict[tuple[str, str], ProviderError] | None = None) -> None:
        super().__init__(httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text="{}"))), accounts)
        self.refused = refused or {}
        self.calls: list[tuple[str, str]] = []

    def stream_raw(self, account: Account, model: str, body: dict) -> object:
        self.calls.append((account.id, model))
        refusal = self.refused.get((account.id, model))

        def run() -> object:
            if refusal is not None:
                raise refusal
            yield {"type": "text_delta", "text": f"{account.id}:{model}"}
            yield {"type": "finish", "reason": "stop"}

        return run()


def _accounts(*ids: str) -> list[Account]:
    return [Account({"id": account_id}, provider_id="lane") for account_id in ids]


def _throttled(provider: str = "lane") -> RequestThrottled:
    """The refusal CodeBuddy actually sends, scope and all."""

    error = RequestThrottled(429, f"{provider}: 您的使用量已超出频率限制，将在 2026-12-05 21:04:05 UTC+8 重置", retryable=True)
    error.scope = "account_model"
    error.detail.update(upstream_type="rate_limited", scope="account_model")
    return error


def test_a_model_scoped_429_rotates_to_the_next_account() -> None:
    """The reported defect: the first account was asked, refused, and that was that."""
    lane = _Lane(_accounts("first", "second"), {("first", "deepseek-v4.1-flash"): _throttled()})

    chunks = list(lane.stream("deepseek-v4.1-flash", {}))

    assert [chunk["text"] for chunk in chunks if chunk["type"] == "text_delta"] == ["second:deepseek-v4.1-flash"]
    assert lane.calls == [("first", "deepseek-v4.1-flash"), ("second", "deepseek-v4.1-flash")]


def test_the_hold_is_scoped_to_the_model_that_was_refused() -> None:
    """The same account still serves every other id — that is what was measured."""
    lane = _Lane(_accounts("first", "second"), {("first", "deepseek-v4.1-flash"): _throttled()})

    list(lane.stream("deepseek-v4.1-flash", {}))
    held = lane.cooler.snapshot()

    assert [(row["account"], row.get("model")) for row in held] == [("first", "deepseek-v4.1-flash")]
    assert not lane.cooler.blocked("lane", "first", model="deepseek-v4-flash")
    # And it is skipped for the refused id without spending a round trip on it.
    lane.calls.clear()
    chunks = list(lane.stream("deepseek-v4.1-flash", {}))
    assert lane.calls == [("second", "deepseek-v4.1-flash")]
    assert chunks[0]["text"] == "second:deepseek-v4.1-flash"


def test_every_account_is_asked_before_the_turn_fails() -> None:
    """Three accounts and a ceiling of three used to hide the fourth."""
    refused = {(account_id, "m"): _throttled() for account_id in ("a", "b", "c", "d")}
    lane = _Lane(_accounts("a", "b", "c", "d"), refused)

    with pytest.raises(ProviderError):
        list(lane.stream("m", {}))

    assert [account for account, _model in lane.calls] == ["a", "b", "c", "d"]


def test_the_next_turn_starts_where_the_last_one_ended() -> None:
    """Taking turns is the point: the second account is not asked twice in a row."""
    lane = _Lane(_accounts("first", "second"))

    first = [chunk["text"] for chunk in lane.stream("m", {}) if chunk["type"] == "text_delta"]
    second = [chunk["text"] for chunk in lane.stream("m", {}) if chunk["type"] == "text_delta"]

    assert first == ["first:m"]
    assert second == ["second:m"]
    # And it wraps around rather than parking on the last account.
    third = [chunk["text"] for chunk in lane.stream("m", {}) if chunk["type"] == "text_delta"]
    assert third == ["first:m"]


def test_a_capacity_wait_does_not_burn_the_pool_or_hold_an_account() -> None:
    """Concurrency pressure is not the account's fault: wait, do not rotate away."""
    wait = RequestThrottled(429, "lane: model concurrency limit exceeded", retryable=True, retry_after=0.0)
    wait.scope = "model"
    wait.capacity = True
    lane = _Lane(_accounts("only"), {("only", "m"): wait})
    lane.backoff_retries = 1
    lane.admission.reconfigure({"max_concurrency": 4, "queue_timeout_seconds": 0})

    with pytest.raises(RequestThrottled):
        list(lane.stream("m", {}))

    assert lane.cooler.snapshot() == []


def test_a_quota_hold_still_covers_the_whole_account() -> None:
    """An exhausted allowance is the account's, not one model's."""
    quota = QuotaExceeded(402, "lane: allowance gone", retryable=True)
    quota.scope = "account"
    lane = _Lane(_accounts("full", "spare"), {("full", "m"): quota})

    list(lane.stream("m", {}))

    assert lane.cooler.blocked("lane", "full", model="other")
