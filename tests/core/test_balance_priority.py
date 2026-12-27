"""Pool account order: higher remaining allowance ratio first, rotation within ties."""

from __future__ import annotations

import httpx
import pytest

from hoshimi.core.config import Settings, settings_from_dict, settings_to_dict
from hoshimi.core.context import Services
from hoshimi.core.providers.base import Account, BalanceOutcome, Provider, QuotaWindow
from hoshimi.core.registry import Registry


class _Lane(Provider):
    id = "lane"

    def __init__(self, accounts: list[Account]) -> None:
        super().__init__(httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text="{}"))), accounts)
        self.served_by: list[str] = []

    def stream_raw(self, account: Account, model: str, body: dict):
        self.served_by.append(account.id)
        yield {"type": "text_delta", "text": account.id}
        yield {"type": "finish", "reason": "stop"}


def _accounts(*ids: str) -> list[Account]:
    return [Account({"id": account_id}, provider_id="lane") for account_id in ids]


def _row(account: str, available: int | None, *, windows: list[QuotaWindow] | None = None, is_valid: bool | None = None) -> BalanceOutcome:
    return BalanceOutcome("lane", account, available, windows=windows, is_valid=is_valid)


def test_higher_ratio_first_then_unknown_then_exhausted() -> None:
    lane = _Lane(_accounts("unknown", "half", "full", "empty", "low"))
    rows = [
        _row("unknown", None),
        _row("half", None, windows=[QuotaWindow("5h", remaining=50, total=100)]),
        _row("full", None, windows=[QuotaWindow("5h", remaining=90, total=100)]),
        _row("empty", 0),
        _row("low", None, windows=[QuotaWindow("5h", percent_used=95)]),
    ]
    lane.balance_reader = lambda pid: rows

    order = [account.id for account in lane._prioritize_by_balance(lane._rotated(lane.active_accounts()))]
    assert order == ["full", "half", "low", "unknown", "empty"]


def test_equal_ratios_rotate_across_turns() -> None:
    lane = _Lane(_accounts("a", "b", "c"))
    lane.balance_reader = lambda pid: [
        _row("a", None, windows=[QuotaWindow("5h", remaining=80, total=100)]),
        _row("b", None, windows=[QuotaWindow("5h", percent_used=20)]),
        _row("c", None, windows=[QuotaWindow("5h", remaining=80, total=100)]),
    ]

    order = []
    for _ in range(4):
        stream = lane.stream_using("m", {}, lane.stream_raw)
        list(stream)
        order.append(lane.served_by[-1])

    assert order == ["a", "b", "c", "a"]


def test_lower_ratio_group_waits_until_higher_ratio_group_is_unavailable() -> None:
    lane = _Lane(_accounts("rich-a", "rich-b", "poor"))
    lane.balance_reader = lambda pid: [
        _row("rich-a", None, windows=[QuotaWindow("5h", remaining=80, total=100)]),
        _row("rich-b", None, windows=[QuotaWindow("5h", remaining=80, total=100)]),
        _row("poor", None, windows=[QuotaWindow("5h", remaining=1, total=100)]),
    ]
    order = []
    for _ in range(3):
        list(lane.stream_using("m", {}, lane.stream_raw))
        order.append(lane.served_by[-1])
    assert order == ["rich-a", "rich-b", "rich-a"]


def test_multiple_windows_use_the_tightest_ratio() -> None:
    lane = _Lane(_accounts("weekly-drained", "steady"))
    lane.balance_reader = lambda pid: [
        _row(
            "weekly-drained",
            500,
            windows=[QuotaWindow("5h", remaining=90, total=100), QuotaWindow("1w", remaining=2, total=100)],
        ),
        _row("steady", None, windows=[QuotaWindow("5h", remaining=50, total=100), QuotaWindow("1w", remaining=40, total=100)]),
    ]
    ordered = lane._prioritize_by_balance(lane._rotated(lane.active_accounts()))
    assert [account.id for account in ordered] == ["steady", "weekly-drained"]


def test_missing_reader_or_reader_error_keeps_rotation_order() -> None:
    lane = _Lane(_accounts("a", "b"))
    assert [a.id for a in lane._prioritize_by_balance(lane._rotated(lane.active_accounts()))] == ["a", "b"]
    lane.balance_reader = lambda pid: (_ for _ in ()).throw(RuntimeError("boom"))
    assert [a.id for a in lane._prioritize_by_balance(lane._rotated(lane.active_accounts()))] == ["a", "b"]


def test_settings_default_persistence_and_hot_apply() -> None:
    assert Settings().model_catalog_scope == "provider"
    assert "model_catalog_scope" not in settings_to_dict(Settings())["server"]

    legacy_off = settings_from_dict({"server": {"scope_models_by_provider": False}})
    assert legacy_off.model_catalog_scope == "bare"
    legacy_on = settings_from_dict({"server": {"scope_models_by_provider": True}})
    assert legacy_on.model_catalog_scope == "provider"

    account = settings_from_dict({"server": {"model_catalog_scope": "account"}})
    assert account.model_catalog_scope == "account"
    assert settings_to_dict(account)["server"]["model_catalog_scope"] == "account"
    # The legacy boolean is read but not written back: the new key replaces it at save.
    assert "scope_models_by_provider" not in settings_to_dict(legacy_off)["server"]

    with pytest.raises(ValueError, match="scope_models_by_provider"):
        settings_from_dict({"server": {"scope_models_by_provider": "yes"}})
    with pytest.raises(ValueError, match="model_catalog_scope"):
        settings_from_dict({"server": {"model_catalog_scope": "nope"}})

    lane = _Lane(_accounts("a"))
    registry = Registry({"lane": lane})
    services = Services(settings=Settings(model_catalog_scope="bare"), registry=registry)
    assert registry.model_catalog_scope == "bare"
    assert registry.balance_reader("lane") == []

    services.credits = type("Credits", (), {"balance_snapshot": staticmethod(lambda pid: ([_row("a", 0)], 1.0))})()
    services.apply_settings(Settings(model_catalog_scope="provider"))
    assert registry.model_catalog_scope == "provider"
    assert registry.balance_reader("lane")[0].account == "a"
