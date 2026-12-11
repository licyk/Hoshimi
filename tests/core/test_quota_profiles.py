"""Quota profiles: which station a base URL is, what its answer says, and where it may be asked."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from hoshimi.core.providers.base import BalanceOutcome, QuotaWindow
from hoshimi.core.quota_profiles import detect, origin_of, query_quota
from hoshimi.core.quota_profiles.extract import guess_windows, iso_time, number, windows
from hoshimi.core.quota_profiles.profiles import DEEPSEEK, KIMI, PROFILES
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
        _client(handler), provider="p", account="a", base_url="https://relay.example/v1", key="k",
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
        _client(handler), provider="p", account="a", base_url="https://relay.example/v1", key="k",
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
