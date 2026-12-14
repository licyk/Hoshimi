"""How the engine pool reads a refusal, and what it makes of what an engine answers."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from hoshimi.core.web.backoff import FailureClass, classify, cooldown_seconds, delay_seconds
from hoshimi.core.web.normalize import SearchResult, clean_snippet, normalize_results, normalize_url
from hoshimi.core.web.wire import InvalidResponse, decode


class TestClassify:
    @pytest.mark.parametrize(
        ("status", "text", "expected"),
        [
            (200, "<html>Please complete the captcha</html>", FailureClass.BOT_WALL),
            (403, "Verify you are human to continue", FailureClass.BOT_WALL),
            (200, "This service is not available in your region", FailureClass.REGION),
            (402, "", FailureClass.QUOTA),
            (429, "You have exceeded your quota", FailureClass.QUOTA),
            (401, "", FailureClass.AUTH),
            (403, "", FailureClass.AUTH),
            (429, "", FailureClass.TRANSIENT),
            (502, "bad gateway", FailureClass.TRANSIENT),
            (404, "", FailureClass.UNKNOWN),
            (200, "", FailureClass.UNKNOWN),
        ],
    )
    def test_reads_the_body_before_the_number(self, status: int, text: str, expected: FailureClass) -> None:
        assert classify(status, text) is expected

    def test_a_quota_page_in_a_200_is_a_quota(self) -> None:
        # An engine that answers 200 with "credits exhausted" in the page has refused; the number alone would say fine.
        assert classify(200, "Error: credits exhausted. Top up to continue.") is FailureClass.QUOTA


class TestDelay:
    def test_reads_retry_after_in_its_units(self) -> None:
        assert delay_seconds("Retry-After: 30") == 30
        assert delay_seconds("retry after 2 minutes") == 120
        assert delay_seconds("Retry-After: 500ms") == 5  # clamped up from half a second
        assert delay_seconds("retry-after: 48h") == 48 * 3600

    def test_reads_resets_in(self) -> None:
        assert delay_seconds("Rate limit exceeded. Resets in 90 seconds.") == 90
        assert delay_seconds("resets in 3 days") == 3 * 86_400
        assert delay_seconds("resets in 100 days") == 7 * 86_400  # clamped down: a month is not forever

    def test_reads_resets_at_a_timestamp(self) -> None:
        soon = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        delay = delay_seconds(f"resets at {soon}")
        assert delay is not None and 7000 < delay <= 7200

    def test_a_monthly_quota_is_a_day(self) -> None:
        assert delay_seconds("You have used your quota for this month") == 86_400

    def test_says_nothing_when_the_body_does_not(self) -> None:
        assert delay_seconds("<html>503 Service Unavailable</html>") is None
        assert delay_seconds("") is None


class TestCooldown:
    def test_the_class_decides_when_the_body_is_silent(self) -> None:
        assert cooldown_seconds(401, "") == (FailureClass.AUTH, None)
        assert cooldown_seconds(402, "") == (FailureClass.QUOTA, 45 * 60)
        assert cooldown_seconds(200, "captcha") == (FailureClass.BOT_WALL, 60)
        assert cooldown_seconds(200, "not available in your country") == (FailureClass.REGION, 24 * 3600)
        assert cooldown_seconds(429, "") == (FailureClass.TRANSIENT, None)
        assert cooldown_seconds(404, "") == (FailureClass.UNKNOWN, None)

    def test_the_body_decides_when_it_speaks(self) -> None:
        assert cooldown_seconds(429, "Retry-After: 120") == (FailureClass.TRANSIENT, 120)
        assert cooldown_seconds(200, "captcha. retry after 2 hours") == (FailureClass.BOT_WALL, 7200)

    def test_a_serp_bot_wall_is_ten_minutes_and_takes_the_others_with_it(self) -> None:
        assert cooldown_seconds(200, "captcha", serp=True) == (FailureClass.BOT_WALL, 600)
        # A rate limit on a SERP is still a rate limit.
        assert cooldown_seconds(429, "", serp=True) == (FailureClass.TRANSIENT, None)


class TestNormalizeUrl:
    def test_keeps_the_query_and_drops_tracking(self) -> None:
        assert normalize_url("https://example.org/a?utm_source=x&id=3&fbclid=zzz&sort=new#top") == "https://example.org/a?id=3&sort=new"

    def test_a_bare_address_is_kept_as_it_is(self) -> None:
        assert normalize_url("https://example.org/path?b=2&a=1") == "https://example.org/path?b=2&a=1"

    @pytest.mark.parametrize("raw", ["", "ftp://x/y", "javascript:alert(1)", "/relative", "https:///nohost", "x" * 3000])
    def test_refuses_what_is_not_a_page_address(self, raw: str) -> None:
        assert normalize_url(raw) is None

    def test_an_empty_query_disappears(self) -> None:
        assert normalize_url("https://example.org/a?utm_source=x") == "https://example.org/a"


class TestNormalizeResults:
    def test_the_same_page_once_with_every_engine_named(self) -> None:
        results = [
            SearchResult("A", "https://x.org/1?utm_medium=a", "s", "bing", ("bing",)),
            SearchResult("A again", "https://x.org/1", "s2", "duckduckgo", ("duckduckgo",), "2026-01-01"),
            SearchResult("B", "https://x.org/2", "", "jina"),
        ]
        out = normalize_results(results, 10)
        assert [r.url for r in out] == ["https://x.org/1", "https://x.org/2"]
        assert out[0].engines == ("bing", "duckduckgo")
        assert out[0].title == "A"  # the first engine's copy wins
        assert out[0].published_at == "2026-01-01"

    def test_drops_what_has_no_title_or_address(self) -> None:
        results = [SearchResult("  ", "https://x.org/1", "", "a"), SearchResult("T", "not a url", "", "a"), SearchResult("T", "https://x.org/2", "", "a")]
        assert [r.url for r in normalize_results(results, 10)] == ["https://x.org/2"]

    def test_stops_at_the_limit(self) -> None:
        results = [SearchResult(f"T{i}", f"https://x.org/{i}", "", "a") for i in range(20)]
        assert len(normalize_results(results, 5)) == 5

    def test_bounds_a_snippet_and_cleans_it(self) -> None:
        results = [SearchResult("T", "https://x.org/1", "Sign up  to continue reading. " + "w" * 5000, "a")]
        out = normalize_results(results, 1)[0]
        assert not out.snippet.startswith("Sign up")
        assert len(out.snippet) <= 300
        assert clean_snippet("## Heading\n- [x] done\n> quote\nbody", "a") == "Heading done quote body"
        assert len(clean_snippet("w" * 3000, "doubao")) == 2000


class TestWire:
    def test_reads_every_shape_the_engines_answer_in(self) -> None:
        body = {
            "results": [{"title": "r", "url": "https://r.example/", "snippet": "s"}],
            "data": {"results": [{"title": "d", "link": "https://d.example/", "content": "c"}], "web": [{"link": "https://w.example/", "highlights": ["h1", "h2"]}]},
            "hits": [{"title": "h", "url": "https://h.example/", "summary": "y"}],
            "organic": [{"link": "https://o.example/", "description": "de", "pagemap": {"metatags": [{"article:published_time": "2026-02-02"}]}}],
        }
        results = decode(json.dumps(body), "engine")
        assert [r.url for r in results] == ["https://r.example/", "https://d.example/", "https://w.example/", "https://h.example/", "https://o.example/"]
        assert results[2].snippet == "h1 h2"
        assert results[2].title == "https://w.example/"  # no title: the address stands in
        assert results[4].published_at == "2026-02-02"
        assert all(r.source == "engine" and r.engines == ("engine",) for r in results)

    def test_a_list_of_chunks_is_a_snippet(self) -> None:
        results = decode(b'{"results": [{"url": "https://x.example/", "chunks": [{"text": "a"}, "b"]}]}', "e")
        assert results[0].snippet == "a b"

    @pytest.mark.parametrize("body", [b"not json", b"[1,2]", b'{"code": 401}', b'{"status": 500}'])
    def test_refuses_what_is_not_a_good_answer(self, body: bytes) -> None:
        with pytest.raises(InvalidResponse):
            decode(body, "e")

    def test_code_zero_and_200_are_fine(self) -> None:
        assert decode(b'{"code": 0, "results": [{"url": "https://x.example/", "title": "t"}]}', "e")[0].url == "https://x.example/"
        assert decode(b'{"status": 200, "results": []}', "e") == []

    def test_ignores_entries_that_are_not_hits(self) -> None:
        assert decode(b'{"results": ["junk", 3, null, {"title": "no url"}]}', "e") == []
