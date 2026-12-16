"""Quota profiles: which station a base URL is, what its answer says, and where it may be asked."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from hoshimi.core.providers.base import BalanceOutcome, QuotaWindow
from hoshimi.core.quota_profiles import detect, origin_of, query_quota
from hoshimi.core.quota_profiles.extract import guess_windows, iso_time, number, windows
from hoshimi.core.quota_profiles.profiles import DEEPSEEK, KIMI, MINIMAX, PROFILES, ZHIPU
from hoshimi.core.quota_profiles.safety import UnsafeEndpoint, check_endpoint, host_matches, same_origin


# -- detection ------------------------------------------------------------- #
@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://api.deepseek.com/v1", "deepseek"),
        ("https://api.deepseek.com", "deepseek"),
        ("https://api.siliconflow.cn/v1", "siliconflow"),
        ("https://api.siliconflow.com/v1", "siliconflow"),
        ("https://openrouter.ai/api/v1", "openrouter"),
        ("https://api.novita.ai/v3", "novita"),
        ("https://api.xiaomimimo.com/v1", "mimo"),
        ("https://api.88api.net/v1", "88api"),
        ("https://api.kimi.com/coding/v1", "kimi"),
        ("https://api.kimi.ai/coding", "kimi"),
        ("https://ark.cn-beijing.volces.com/api/plan/v3", "volcengine"),
        ("https://opencode.ai/inference/go/anthropic", "opencode_go"),
        ("https://api.commandcode.ai/provider/v1", "command_code"),
        # Zhipu ships as two stations that share one quota path: the endpoint
        # follows the configured host, so neither key crosses to the other.
        ("https://open.bigmodel.cn/api/v1", "zhipu"),
        ("https://open.bigmodel.cn/api/coding/paas/v4", "zhipu"),
        ("https://open.bigmodel.cn/api/anthropic", "zhipu"),
        ("https://api.z.ai/api/paas/v4", "zhipu"),
        ("https://notbigmodel.cn/v1", None),
        # A station whose product is not the one the profile describes.
        ("https://api.kimi.com/v1", None),
        ("https://ark.cn-beijing.volces.com/api/v3", None),
        ("https://opencode.ai/zen/v1", None),
        ("https://api.commandcode.ai/providers", None),
        # A look-alike host is a different station.
        ("https://api.deepseek.com.evil.example/v1", None),
        ("https://deepseek.com.evil.example", None),
        ("https://notdeepseek.com/v1", None),
        # A local station has no quota.
        ("http://localhost:11434/v1", None),
        ("", None),
        ("not a url", None),
    ],
)
def test_detection_matches_host_labels_and_path_shape(url: str, expected: str | None) -> None:
    profile = detect(url)
    assert (profile.id if profile is not None else None) == expected


def test_every_profile_has_a_distinct_id_and_a_safe_endpoint() -> None:
    ids = [profile.id for profile in PROFILES]
    assert len(ids) == len(set(ids))
    for profile in PROFILES:
        url = profile.endpoint.replace("{origin}", "https://example.test")
        assert check_endpoint(url) == url
        assert profile.windows, profile.id


@pytest.mark.parametrize(
    "url,host,expected",
    [
        ("https://api.deepseek.com/v1", "api.deepseek.com", True),
        ("https://API.DeepSeek.COM/v1", "api.deepseek.com", True),
        ("https://api.deepseek.com./v1", "api.deepseek.com", True),
        ("https://sub.88api.ai/x", "88api.ai", True),
        ("https://api.deepseek.com.evil.example", "api.deepseek.com", False),
        ("https://notdeepseek.com", "deepseek.com", False),
        ("https://example.com/api.deepseek.com", "api.deepseek.com", False),
        ("", "api.deepseek.com", False),
    ],
)
def test_host_matching_is_on_label_boundaries(url: str, host: str, expected: bool) -> None:
    assert host_matches(url, (host,)) is expected


@pytest.mark.parametrize(
    "url,allowed",
    [
        ("https://api.test/v1/quota", True),
        ("http://localhost:8080/v1/quota", True),
        ("http://127.0.0.1:8080/v1/quota", True),
        ("http://api.test/v1/quota", False),
        ("file:///etc/passwd", False),
        ("https://user:pass@api.test/v1", False),
        ("", False),
    ],
)
def test_an_endpoint_must_be_safe_before_a_key_is_sent_to_it(url: str, allowed: bool) -> None:
    if allowed:
        assert check_endpoint(url) == url
    else:
        with pytest.raises(UnsafeEndpoint):
            check_endpoint(url)


def test_same_origin_compares_scheme_host_and_port() -> None:
    assert same_origin("https://a.test/x", "https://a.test/y")
    assert same_origin("https://a.test:443/x", "https://a.test/y")
    assert not same_origin("https://a.test/x", "http://a.test/x")
    assert not same_origin("https://a.test/x", "https://b.test/x")
    assert not same_origin("https://a.test:8443/x", "https://a.test/x")


def test_origin_of() -> None:
    assert origin_of("https://api.test:8443/v1/chat") == "https://api.test:8443"
    assert origin_of("https://API.test/v1") == "https://api.test"
    assert origin_of("nonsense") == ""


# -- reading an answer ----------------------------------------------------- #
def test_a_missing_path_is_none_never_zero() -> None:
    """The difference between "does not say" and "has nothing left" is the whole answer."""
    assert windows({"balance_infos": []}, DEEPSEEK.windows[0]) == []
    assert windows({}, DEEPSEEK.windows[0]) == []
    body = {"balance_infos": [{"currency": "CNY", "total_balance": "0"}]}
    assert windows(body, DEEPSEEK.windows[0])[0]["remaining"] == 0.0


def test_two_of_three_fields_give_the_third() -> None:
    used_total = windows({"data": {"used": 3, "limit": 10}}, KIMI.windows[0].__class__("x", used=("data", "used"), total=("data", "limit")))
    assert used_total[0]["remaining"] == 7.0
    remaining_total = windows({"data": {"remaining": 4, "total": 10}}, KIMI.windows[0].__class__("x", remaining=("data", "remaining"), total=("data", "total")))
    assert remaining_total[0]["used"] == 6.0


def test_a_collection_yields_one_window_per_item_and_keeps_its_name() -> None:
    body = {"data": {"limits": [{"name": "5h", "used": 3, "limit": 10}, {"name": "weekly", "used": 40, "limit": 100}]}}
    found = windows(body, KIMI.windows[0])
    assert [w["name"] for w in found] == ["5h", "weekly"]
    assert [w["remaining"] for w in found] == [7.0, 60.0]


def test_an_unnamed_collection_item_still_gets_a_name() -> None:
    body = {"data": {"limits": [{"used": 1, "limit": 2}]}}
    assert windows(body, KIMI.windows[0])[0]["name"] == "5h 1"


def test_numbers_are_read_strictly() -> None:
    assert number(12) == 12.0
    assert number("12.5") == 12.5
    assert number("1,200") == 1200.0
    assert number(True) is None
    assert number("10 requests") is None
    assert number(None) is None
    assert number({}) is None


def test_reset_times_are_normalised_from_either_epoch_unit() -> None:
    assert iso_time(1796000000).startswith("2026-")
    assert iso_time(1796000000000) == iso_time(1796000000)
    assert iso_time("2026-01-01T00:00:00Z") == "2026-01-01T00:00:00Z"
    assert iso_time(0) == ""
    assert iso_time(-1) == ""
    assert iso_time(None) == ""


def test_guess_windows_reads_the_names_stations_agree_on_and_nothing_else() -> None:
    assert guess_windows({"data": {"quota": 500000, "used_quota": 12000}})[0]["remaining"] == 500000.0
    assert guess_windows({"data": {"balance": "5.5", "totalBalance": "20"}})[0]["total"] == 20.0
    assert guess_windows({"error": "not found"}) == []
    assert guess_windows([]) == []


# -- querying -------------------------------------------------------------- #
def _client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_a_known_profile_is_used_and_its_endpoint_is_asked() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        assert request.headers["authorization"] == "Bearer sk-test"
        return httpx.Response(200, json={"balance_infos": [{"currency": "CNY", "total_balance": "12.34"}]})

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://api.deepseek.com/v1", key="sk-test")
    assert reading is not None and reading.source == "profile"
    assert asked == ["https://api.deepseek.com/user/balance"]
    assert reading.available == 12
    assert reading.windows[0]["unit"] == "CNY"


def test_a_rejected_credential_stops_the_chain_and_says_the_key_is_invalid() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(401, json={"error": "invalid key"})

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://api.deepseek.com/v1", key="bad")
    assert reading is not None and reading.is_valid is False
    assert "401" in reading.message
    # The station answered; nothing else was tried.
    assert asked == ["https://api.deepseek.com/user/balance"]


def test_an_unknown_station_is_probed_on_its_own_origin_and_nothing_else() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.path == "/api/user/self":
            return httpx.Response(200, json={"data": {"quota": 500000, "used_quota": 12000}})
        return httpx.Response(404, json={"error": "not found"})

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://relay.example/v1", key="sk-test")
    assert reading is not None and reading.source == "probe"
    assert reading.endpoint == "https://relay.example/api/user/self"
    assert all(url.startswith("https://relay.example") for url in asked), asked


def test_a_remembered_endpoint_is_used_without_probing() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, json={"data": {"quota": 10}})

    reading = query_quota(
        _client(handler),
        provider="p",
        account="a",
        base_url="https://relay.example/v1",
        key="k",
        known_endpoints={"https://relay.example": "https://relay.example/api/known"},
    )
    assert reading is not None and reading.source == "probe"
    assert asked == ["https://relay.example/api/known"]


def test_an_error_page_is_not_mistaken_for_a_quota_answer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>Sign in</html>", headers={"content-type": "text/html"})

    assert query_quota(_client(handler), provider="p", account="a", base_url="https://relay.example/v1", key="k") is None


def test_a_station_with_no_quota_api_answers_none_rather_than_zero() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "not found"})

    assert query_quota(_client(handler), provider="p", account="a", base_url="https://relay.example/v1", key="k") is None


def test_rate_limit_headers_are_the_last_resort() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={})

    reading = query_quota(
        _client(handler),
        provider="p",
        account="a",
        base_url="https://relay.example/v1",
        key="k",
        headers={"x-ratelimit-remaining-requests": "42", "x-ratelimit-limit-requests": "100"},
    )
    assert reading is not None and reading.source == "headers"
    assert reading.windows[0]["remaining"] == 42.0 and reading.windows[0]["total"] == 100.0


def test_an_unknown_profile_id_is_reported_not_ignored() -> None:
    reading = query_quota(_client(lambda r: httpx.Response(200, json={})), provider="p", account="a", base_url="https://x.test", key="k", configured={"profile": "nope"})
    assert reading is not None and "nope" in reading.message


def test_an_oversized_answer_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"pad":"' + b"a" * (3 * 1024 * 1024) + b'"}', headers={"content-type": "application/json"})

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://api.deepseek.com/v1", key="k")
    assert reading is not None and reading.windows == [] and "larger" in reading.message


def test_a_rooted_endpoint_may_not_leave_the_accounts_own_origin() -> None:
    """A profile cannot use ``{origin}`` to move a key to another host."""
    from hoshimi.core.quota_profiles.profiles import QuotaProfile, WindowSpec
    from hoshimi.core.quota_profiles.query import query_with_profile

    profile = QuotaProfile(id="x", hosts=("a.test",), endpoint="https://elsewhere.test/q", windows=(WindowSpec("b", remaining=("q",)),))
    with pytest.raises(UnsafeEndpoint):
        query_with_profile(_client(lambda r: httpx.Response(200, json={})), profile, "https://a.test/v1", "k")


# -- the outcome the rest of the gateway reads ----------------------------- #
def test_balance_outcome_keeps_its_old_fields_and_adds_the_new_ones() -> None:
    old = BalanceOutcome("p", "a", 5)
    assert old.as_dict() == {"provider": "p", "account": "a", "available": 5, "unit": "credit", "message": "", "windows": [], "plan": "", "is_valid": None, "source": "native"}
    new = BalanceOutcome("p", "a", 5, unit="USD", windows=[QuotaWindow("5h", used=3, total=10)], plan="Pro", is_valid=True, source="profile")
    assert new.available == 5 and new.unit == "USD" and new.plan == "Pro" and new.source == "profile"
    assert new.windows[0].as_dict()["remaining"] is None
    assert new.as_dict()["windows"][0]["name"] == "5h"


# -- Zhipu: the plan endpoint, as the station actually answers it ----------- #
# Shapes below are the ones the reference implementation captured from
# open.bigmodel.cn and api.z.ai: the plan endpoint reports *percentages* per
# window (never absolute counts), classifies a window by ``unit`` (3 = five
# hours, 6 = weekly), and answers a pay-as-you-go key with HTTP 200 and a
# business error saying there is no plan.
def _zhipu_plan_body(limits: list[dict[str, Any]], level: str = "pro") -> dict[str, Any]:
    return {"code": 200, "msg": "操作成功", "success": True, "data": {"level": level, "limits": limits}}


def test_zhipu_sends_the_key_without_a_bearer_prefix_and_follows_the_configured_station() -> None:
    asked: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, json=_zhipu_plan_body([{"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 12.0, "nextResetTime": 1_796_000_000_000}]))

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://open.bigmodel.cn/api/v1", key="zp-key")
    assert reading is not None and reading.source == "profile"
    assert asked == [("https://open.bigmodel.cn/api/monitor/usage/quota/limit", "zp-key")]
    assert [w["name"] for w in reading.windows] == ["5h"] and reading.plan == "pro"

    asked.clear()
    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://api.z.ai/api/paas/v4", key="zp-key")
    assert reading is not None
    assert asked == [("https://api.z.ai/api/monitor/usage/quota/limit", "zp-key")]


def test_zhipu_windows_are_classified_by_unit_not_by_reset_order() -> None:
    """Issue #3036 in the reference implementation: near the week's end the weekly
    bucket resets *before* the five-hour one, so reset order would swap them."""
    spec = ZHIPU.windows[0]
    body = _zhipu_plan_body(
        [
            {"type": "TOKENS_LIMIT", "unit": 6, "number": 7, "percentage": 42.0, "nextResetTime": 1_000_003_600_000},
            {"type": "TIME_LIMIT", "percentage": 7.0},
            {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 1.0, "nextResetTime": 1_000_018_000_000},
        ]
    )
    found = windows(body, spec)
    assert [(w["name"], w["percent_used"]) for w in found] == [("5h", 1.0), ("weekly", 42.0)]
    assert found[0]["resets_at"] == iso_time(1_000_018_000_000) and found[1]["resets_at"] == iso_time(1_000_003_600_000)
    # A percentage is all the station says: no absolute number is invented.
    assert all(w["remaining"] is None and w["total"] is None and w["used"] is None for w in found)


def test_zhipu_falls_back_to_reset_order_when_unit_is_missing_or_unknown() -> None:
    spec = ZHIPU.windows[0]
    # A five-hour bucket at 0% carries no reset time; the weekly one does.
    body = _zhipu_plan_body([{"type": "TOKENS_LIMIT", "percentage": 25.0, "nextResetTime": 2_000_000_000_000}, {"type": "TOKENS_LIMIT", "percentage": 0.0}])
    found = windows(body, spec)
    assert [(w["name"], w["percent_used"], w["resets_at"]) for w in found] == [("5h", 0.0, ""), ("weekly", 25.0, iso_time(2_000_000_000_000))]

    body = _zhipu_plan_body(
        [
            {"type": "TOKENS_LIMIT", "unit": 9, "percentage": 53.0, "nextResetTime": 2_000_000_000_000},
            {"type": "TOKENS_LIMIT", "unit": 9, "percentage": 44.0, "nextResetTime": 1_000_000_000_000},
        ]
    )
    assert [(w["name"], w["percent_used"]) for w in windows(body, spec)] == [("5h", 44.0), ("weekly", 53.0)]


def test_zhipu_old_plan_single_tier_case_insensitive_type_and_junk_percentage() -> None:
    spec = ZHIPU.windows[0]
    assert [
        (w["name"], w["percent_used"])
        for w in windows(_zhipu_plan_body([{"type": "tokens_limit", "percentage": 2.0, "nextResetTime": 1_774_967_594_803}, {"type": "TIME_LIMIT", "percentage": 0.0}]), spec)
    ] == [("5h", 2.0)]
    found = windows(
        _zhipu_plan_body(
            [
                {"type": "TOKENS_LIMIT", "percentage": "invalid", "nextResetTime": 1_000_000_000_000},
                {"type": "Tokens_Limit", "percentage": None, "nextResetTime": 2_000_000_000_000},
            ]
        ),
        spec,
    )
    assert [(w["name"], w["percent_used"]) for w in found] == [("5h", 0.0), ("weekly", 0.0)]
    assert windows(_zhipu_plan_body([{"type": "TIME_LIMIT", "percentage": 5.0}]), spec) == []
    assert len(windows(_zhipu_plan_body([{"type": "TOKENS_LIMIT", "percentage": float(i), "nextResetTime": i * 1_000_000_000_000} for i in (1, 2, 3)]), spec)) == 2


ZHIPU_NO_PLAN = {"code": 500, "msg": "当前用户不存在coding plan", "success": False}


def test_a_pay_as_you_go_zhipu_key_falls_back_to_the_account_balance() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.url.host}{request.url.path}")
        assert request.headers.get("authorization") == "zp-key"
        if request.url.path == "/api/monitor/usage/quota/limit":
            return httpx.Response(200, json=ZHIPU_NO_PLAN)
        return httpx.Response(
            200,
            json={"code": 200, "msg": "操作成功", "success": True, "data": {"balance": 14.68002004, "availableBalance": 14.68002004, "frozenBalance": 0.0}},
        )

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://open.bigmodel.cn/api/v1", key="zp-key")
    assert reading is not None and reading.source == "profile" and reading.plan == ""
    assert asked == ["open.bigmodel.cn/api/monitor/usage/quota/limit", "open.bigmodel.cn/api/biz/account/query-customer-account-report"]
    assert reading.available == 14 and reading.unit == "CNY"
    assert [(w["name"], w["remaining"]) for w in reading.windows] == [("balance", 14.68002004)]
    # The international station is billed in USD, on its own host.
    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://api.z.ai/api/paas/v4", key="zp-key")
    assert asked[-1] == "api.z.ai/api/biz/account/query-customer-account-report" and reading is not None and reading.unit == "USD"


def test_a_balance_without_available_balance_reads_the_plain_balance() -> None:
    """``availableBalance`` is what is left after holds; an account without the field still has ``balance``."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("quota/limit"):
            return httpx.Response(200, json=ZHIPU_NO_PLAN)
        return httpx.Response(200, json={"success": True, "data": {"balance": "7.5", "frozenBalance": 1.0}})

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://open.bigmodel.cn/api/v1", key="k")
    assert reading is not None and reading.available == 7


def test_a_balance_answer_that_carries_no_number_is_an_error_not_a_fallback_to_zero() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("quota/limit"):
            return httpx.Response(200, json=ZHIPU_NO_PLAN)
        return httpx.Response(200, json={"code": 500, "msg": "账户查询失败", "success": False})

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://open.bigmodel.cn/api/v1", key="k")
    assert reading is not None and reading.available is None and "账户查询失败" in reading.message


@pytest.mark.parametrize(
    "msg",
    [
        "The current user does not have a coding plan",
        "Coding Plan not exist",
        "no coding plan",
    ],
)
def test_the_no_plan_answer_is_recognised_in_english_too(msg: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("quota/limit"):
            return httpx.Response(200, json={"code": 500, "msg": msg, "success": False})
        return httpx.Response(200, json={"data": {"availableBalance": 3}})

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://api.z.ai/api/paas/v4", key="k")
    assert reading is not None and reading.available == 3


@pytest.mark.parametrize(
    "body",
    [
        {"code": 1001, "msg": "令牌已过期或验证不正确", "success": False},
        {"code": 500, "msg": "coding plan 查询超时", "success": False},
    ],
)
def test_any_other_plan_error_is_reported_and_does_not_fall_back(body: dict[str, Any]) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(200, json=body)

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://open.bigmodel.cn/api/v1", key="k")
    assert reading is not None and reading.windows == [] and reading.message
    assert asked == ["/api/monitor/usage/quota/limit"]


def test_a_rejected_zhipu_key_stops_before_the_balance_is_asked() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(401, json={"error": {"code": "1000", "message": "身份验证失败。"}})

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://open.bigmodel.cn/api/v1", key="bad")
    assert reading is not None and reading.is_valid is False
    assert asked == ["/api/monitor/usage/quota/limit"]


def test_a_balance_that_is_zero_is_a_balance_not_a_broken_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("quota/limit"):
            return httpx.Response(200, json=ZHIPU_NO_PLAN)
        return httpx.Response(200, json={"success": True, "data": {"balance": 0, "availableBalance": 0}})

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://open.bigmodel.cn/api/v1", key="k")
    assert reading is not None and reading.available == 0 and reading.is_valid is not False


def test_a_percentage_only_window_is_carried_through_to_the_api_row() -> None:
    """A plan station that reports percentages has no number for ``available``;
    the windows still reach the page, with the percentage beside them."""
    reading = query_quota(
        _client(lambda r: httpx.Response(200, json=_zhipu_plan_body([{"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 12.0}]))),
        provider="p",
        account="a",
        base_url="https://open.bigmodel.cn/api/v1",
        key="k",
    )
    assert reading is not None and reading.available is None
    window = QuotaWindow(**{**reading.windows[0], "unit": reading.windows[0]["unit"]})
    assert window.percent_used == 12.0
    assert window.as_dict()["percent_used"] == 12.0
    assert QuotaWindow("5h", used=3, total=10).as_dict()["percent_used"] is None


# -- MiniMax: the Coding Plan's own answer, as measured on api.minimax.cn ----- #
# ``sk-cp-`` keys are the Coding Plan; ``/v1/quotas`` is a 404 on both domains
# and ``/v1/api/openplatform/coding_plan/remains`` answers on the configured
# host as well as on api.minimaxi.com. The whole plan is one item (``general``):
# a five-hour bucket and, when the plan has one, a weekly bucket, each as a
# percentage *remaining*.
MINIMAX_REMAINS = {
    "model_remains": [
        {
            "start_time": 1797232807042,
            "end_time": 1797250807042,
            "remains_time": 17999993,
            "current_interval_total_count": 0,
            "current_interval_usage_count": 0,
            "model_name": "general",
            "current_weekly_total_count": 0,
            "current_weekly_usage_count": 0,
            "weekly_start_time": 1797018724430,
            "weekly_end_time": 1797623524430,
            "weekly_remains_time": 390717381,
            "current_interval_status": 1,
            "current_interval_remaining_percent": 100,
            "current_weekly_status": 2,
            "current_weekly_remaining_percent": 0,
        },
        {"model_name": "video", "current_interval_remaining_percent": 50, "current_weekly_status": 1, "current_weekly_remaining_percent": 50},
    ],
    "base_resp": {"status_code": 0, "status_msg": "success"},
}


def test_minimax_reads_the_coding_plan_from_its_own_host_with_one_item_per_plan() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.url.host}{request.url.path}")
        assert request.headers["authorization"] == "Bearer sk-cp-test"
        return httpx.Response(200, json=MINIMAX_REMAINS)

    reading = query_quota(_client(handler), provider="p", account="a", base_url="https://api.minimax.cn/v1", key="sk-cp-test")
    assert reading is not None and reading.source == "profile"
    assert asked == ["api.minimax.cn/v1/api/openplatform/coding_plan/remains"]
    # Remaining percentages become percentages used, the way the reference
    # implementation shows them; the video bucket is not the plan and is skipped.
    assert [(w["name"], w["percent_used"]) for w in reading.windows] == [("5h", 0.0), ("weekly", 100.0)]
    assert reading.windows[0]["resets_at"] == iso_time(1797250807042) and reading.windows[1]["resets_at"] == iso_time(1797623524430)
    assert all(w["remaining"] is None for w in reading.windows)


def test_minimax_weekly_bucket_is_shown_when_exhausted_and_dropped_when_the_plan_has_none() -> None:
    spec = MINIMAX.windows
    exhausted = {**MINIMAX_REMAINS, "model_remains": [{**MINIMAX_REMAINS["model_remains"][0], "current_weekly_status": 2, "current_weekly_remaining_percent": 0}]}
    assert [w["name"] for w in windows(exhausted, spec[0])] + [w["name"] for w in windows(exhausted, spec[1])] == ["5h", "weekly"]
    # status 3 = no weekly limit; the station leaves the percentage at 100 and it must not be shown.
    none = {**MINIMAX_REMAINS, "model_remains": [{**MINIMAX_REMAINS["model_remains"][0], "current_weekly_status": 3, "current_weekly_remaining_percent": 100}]}
    assert [w["name"] for w in windows(none, spec[0])] + [w["name"] for w in windows(none, spec[1])] == ["5h"]


def test_minimax_base_resp_error_is_reported() -> None:
    body = {"base_resp": {"status_code": 1004, "status_msg": "login fail"}, "model_remains": None}
    reading = query_quota(_client(lambda r: httpx.Response(200, json=body)), provider="p", account="a", base_url="https://api.minimax.cn/v1", key="k")
    assert reading is not None and reading.windows == [] and "login fail" in reading.message
