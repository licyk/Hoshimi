"""When one lane's every account refuses, the next lane that carries the model serves.

Two lanes advertise the same id on a real install (CodeBuddy and WorkBuddy both
list ``deepseek-v4.1-flash``). Before this, a bare id resolved to the first lane
and stayed there: once that lane's accounts were all out of allowance the caller
got a 429 while a second lane sat idle with the same model on offer.
"""

from __future__ import annotations

import httpx
import pytest

from hoshimi.core.providers.base import Account, Provider, ProviderError, QuotaExceeded
from hoshimi.core.registry import Registry


class _Lane(Provider):
    """A lane with one account that answers ``refusal`` or serves the model."""

    def __init__(self, provider_id: str, models: list[str], *, refusal: ProviderError | None = None) -> None:
        super().__init__(httpx.Client(), [Account({"id": f"{provider_id}-0"}, provider_id=provider_id)])
        self.id = provider_id
        self.display_name = provider_id
        self._models = models
        self.refusal = refusal
        self.calls = 0

    def fallback_models(self) -> list[str]:
        return list(self._models)

    def stream_raw(self, account: Account, model: str, body: dict):
        self.calls += 1
        if self.refusal is not None:
            raise self.refusal
        yield {"type": "text_delta", "text": f"{self.id}:{model}"}


def _quota(provider: str) -> QuotaExceeded:
    error = QuotaExceeded(429, f"{provider}: allowance gone", retryable=True)
    error.scope = "account"
    return error


def test_the_next_lane_serves_when_every_account_of_the_first_refused() -> None:
    first = _Lane("buddy", ["shared"], refusal=_quota("buddy"))
    second = _Lane("workbuddy", ["shared"])
    registry = Registry({"buddy": first, "workbuddy": second})

    chunks = list(registry.stream("shared", {}))

    assert [chunk["text"] for chunk in chunks] == ["workbuddy:shared"]
    assert first.calls == 1 and second.calls == 1


def test_the_lane_that_served_is_asked_first_next_time() -> None:
    """A working lane must not be re-discovered through the broken one every turn."""
    first = _Lane("buddy", ["shared"], refusal=_quota("buddy"))
    second = _Lane("workbuddy", ["shared"])
    registry = Registry({"buddy": first, "workbuddy": second})

    list(registry.stream("shared", {}))
    list(registry.stream("shared", {}))

    assert first.calls == 1, "the lane that already refused was asked again"
    assert second.calls == 2


def test_a_lane_that_does_not_carry_the_id_is_not_asked() -> None:
    first = _Lane("buddy", ["shared"], refusal=_quota("buddy"))
    other = _Lane("zhipu", ["different"])
    registry = Registry({"buddy": first, "zhipu": other})

    with pytest.raises(ProviderError):
        list(registry.stream("shared", {}))

    assert other.calls == 0


def test_the_callers_own_mistake_does_not_spend_a_second_lane() -> None:
    """A 400 is the request, and every station reads it the same way."""
    bad = ProviderError(400, "buddy: bad request")
    bad.should_retry = False
    first = _Lane("buddy", ["shared"], refusal=bad)
    second = _Lane("workbuddy", ["shared"])
    registry = Registry({"buddy": first, "workbuddy": second})

    with pytest.raises(ProviderError):
        list(registry.stream("shared", {}))

    assert second.calls == 0


def test_a_named_lane_answers_from_that_lane_alone() -> None:
    """``provider/model`` already chose; falling back would answer another station."""
    first = _Lane("buddy", ["shared"], refusal=_quota("buddy"))
    second = _Lane("workbuddy", ["shared"])
    registry = Registry({"buddy": first, "workbuddy": second})

    with pytest.raises(ProviderError):
        list(registry.stream("buddy/shared", {}))

    assert second.calls == 0
