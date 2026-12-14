"""The engine pool: what it tries in what order, what it remembers of what refused, and what it tells the model."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from hoshimi.core.web.backoff import FailureClass
from hoshimi.core.web.engines import Engine, facts
from hoshimi.core.web.options import PUBLIC_SEARXNG, SearchOptions
from hoshimi.core.web.runtime import Cooldown, EngineRuntime
from hoshimi.core.web.service import SearchCache, WebSearchService


def searx_json(titles: list[str]) -> dict[str, Any]:
    return {"results": [{"title": title, "url": f"https://{title}.example/", "content": f"about {title}"} for title in titles]}


def transport(handler: Any) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


class TestOptions:
    def test_the_default_pool_is_the_metasearch_first_then_the_direct_apis_then_the_scrape(self) -> None:
        assert SearchOptions().pool("httpx") == (Engine.SEARXNG, Engine.DEGOOG, Engine.JINA, Engine.ANYSEARCH, Engine.TAVILY, Engine.DUCKDUCKGO, Engine.BING, Engine.BAIDU_HTML)

    def test_an_allow_list_narrows_the_pool_and_keeps_the_order_named(self) -> None:
        pool = SearchOptions.from_dict({"engines": ["jina", "searxng"]}).pool("x")
        assert pool == (Engine.JINA, Engine.SEARXNG)

    def test_disabled_engines_are_gone(self) -> None:
        pool = SearchOptions.from_dict({"disabled": "searxng, degoog"}).pool("x")
        assert Engine.SEARXNG not in pool and Engine.DEGOOG not in pool and Engine.DUCKDUCKGO in pool

    def test_an_explicit_order_comes_first_and_the_rest_follow(self) -> None:
        pool = SearchOptions.from_dict({"order": ["duckduckgo", "jina"]}).pool("x")
        assert pool[:2] == (Engine.DUCKDUCKGO, Engine.JINA)
        assert set(pool[2:]) == {Engine.SEARXNG, Engine.DEGOOG, Engine.ANYSEARCH, Engine.TAVILY, Engine.BING, Engine.BAIDU_HTML}

    def test_a_query_about_money_leans_on_the_engines_that_know_it(self) -> None:
        pool = SearchOptions().pool("apple stock earnings")
        assert pool.index(Engine.TAVILY) < pool.index(Engine.DUCKDUCKGO)

    def test_unknown_engines_and_junk_read_as_nothing(self) -> None:
        options = SearchOptions.from_dict({"engines": ["nope", 3, "searxng"], "keys": {"nope": "x", "tavily": " a , b , a "}, "cache_minutes": "x"})
        assert options.engines == (Engine.SEARXNG,)
        assert options.keys == {Engine.TAVILY: ("a", "b")}
        assert options.cache_minutes == SearchOptions().cache_minutes
        assert SearchOptions.from_dict("not a dict") == SearchOptions()

    def test_a_key_can_come_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TAVILY_API_KEY", "from-env")
        assert SearchOptions().keys_for(Engine.TAVILY) == ("from-env",)
        assert SearchOptions.from_dict({"keys": {"tavily": "explicit"}}).keys_for(Engine.TAVILY) == ("explicit",)


class TestRuntime:
    def test_a_bot_wall_keeps_that_engine_out_until_its_time_is_up(self) -> None:
        now = [0.0]
        runtime = EngineRuntime(clock=lambda: now[0])
        options = SearchOptions()
        runtime.record(Engine.DUCKDUCKGO, 0, 0.1, False, failure=FailureClass.BOT_WALL)
        with pytest.raises(Cooldown):
            runtime.attempts(Engine.DUCKDUCKGO, options)
        now[0] = 601.0
        assert runtime.attempts(Engine.DUCKDUCKGO, options) == [(0, "")]

    def test_a_quota_keeps_the_key_out_for_its_time_and_another_key_still_works(self) -> None:
        now = [0.0]
        runtime = EngineRuntime(clock=lambda: now[0])
        options = SearchOptions.from_dict({"keys": {"tavily": "k1\nk2"}})
        runtime.sync(options)
        runtime.record(Engine.TAVILY, 0, 0.1, False, failure=FailureClass.QUOTA)
        attempts = runtime.attempts(Engine.TAVILY, options)
        assert [key for _, key in attempts] == ["k2"]
        now[0] = 45 * 60 + 1.0
        assert {key for _, key in runtime.attempts(Engine.TAVILY, options)} == {"k1", "k2"}

    def test_keys_rotate(self) -> None:
        runtime = EngineRuntime(clock=lambda: 1.0)
        options = SearchOptions.from_dict({"keys": {"tavily": "k1,k2,k3"}})
        assert runtime.attempts(Engine.TAVILY, options)[0][1] == "k1"
        assert runtime.attempts(Engine.TAVILY, options)[0][1] == "k2"
        assert runtime.attempts(Engine.TAVILY, options)[0][1] == "k3"
        assert runtime.attempts(Engine.TAVILY, options)[0][1] == "k1"

    def test_diagnostics_say_what_is_cooling(self) -> None:
        runtime = EngineRuntime(clock=lambda: 1.0)
        runtime.record(Engine.DUCKDUCKGO, 0, 0.1, False, failure=FailureClass.BOT_WALL)
        runtime.record(Engine.JINA, 0, 0.1, True)
        states = {d.engine: d for d in runtime.diagnostics(SearchOptions())}
        assert states[Engine.DUCKDUCKGO].cooling_down and states[Engine.DUCKDUCKGO].cooldown_reason is FailureClass.BOT_WALL
        assert states[Engine.JINA].statistics.successes == 1 and not states[Engine.JINA].cooling_down


class TestService:
    def test_falls_over_from_a_refusing_searxng_to_jina(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if (
                "searx" in str(request.url)
                or "opnxng" in str(request.url)
                or "priv.au" in str(request.url)
                or "searx.be" in str(request.url)
                or "tiekoetter" in str(request.url)
                or "inetol" in str(request.url)
                or "paulgo" in str(request.url)
            ):
                return httpx.Response(502, text="bad gateway")
            if "degoog" in str(request.url) or "dggoog" in str(request.url) or "degoog.org" in str(request.url):
                return httpx.Response(200, json={"results": []})
            if "jina" in str(request.url) or "s.jina.ai" in str(request.url):
                return httpx.Response(200, json=searx_json(["FromJina"]))
            return httpx.Response(500)

        options = SearchOptions.from_dict({"cache_minutes": 0})
        service = WebSearchService(cache=SearchCache())
        outcome = service.search("httpx", 5, options, transport=transport(handler))
        assert [r.title for r in outcome.results] == ["FromJina"]
        assert any(f.engine is Engine.SEARXNG for f in outcome.failures)
        assert any("jina" in url for url in calls)

    def test_searxng_tries_the_instances_in_turn_and_stops_at_the_first_with_results(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            if PUBLIC_SEARXNG[1] in str(request.url):
                return httpx.Response(200, json=searx_json(["Second"]))
            return httpx.Response(503)

        options = SearchOptions.from_dict({"engines": ["searxng"], "cache_minutes": 0})
        outcome = WebSearchService().search("httpx", 5, options, transport=transport(handler))
        assert [r.title for r in outcome.results] == ["Second"]
        assert seen == [f"{PUBLIC_SEARXNG[0]}/search?q=httpx&format=json", f"{PUBLIC_SEARXNG[1]}/search?q=httpx&format=json"]

    def test_an_engines_own_instance_comes_before_the_public_ones(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, json=searx_json(["Mine"]))

        options = SearchOptions.from_dict({"engines": ["searxng"], "searxng_url": "https://mine.example/", "cache_minutes": 0})
        outcome = WebSearchService().search("q", 3, options, transport=transport(handler))
        assert seen == ["https://mine.example/search?q=q&format=json"] and outcome.results[0].title == "Mine"

    def test_when_every_engine_refuses_the_answer_is_no_results_with_the_reasons(self) -> None:
        options = SearchOptions.from_dict({"cache_minutes": 0})
        outcome = WebSearchService().search("q", 3, options, transport=transport(lambda request: httpx.Response(502, text="bad")))
        assert outcome.results == []
        # The pool is the engines that can be asked without a key: an engine that wants one is not in it.
        assert {f.engine for f in outcome.failures} == {e for e in Engine if facts(e).keyless}
        assert all(f.reason == "HTTP 502" for f in outcome.failures if f.engine not in (Engine.SEARXNG, Engine.DEGOOG))

    def test_a_cooling_engine_is_skipped_without_being_asked(self) -> None:
        now = [0.0]
        runtime = EngineRuntime(clock=lambda: now[0])
        runtime.record(Engine.JINA, 0, 0.1, False, failure=FailureClass.QUOTA)
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            if "jina" in str(request.url):
                raise AssertionError("a cooling engine must not be asked")
            return httpx.Response(200, json=searx_json(["Ok"]))

        options = SearchOptions.from_dict({"engines": ["jina", "anysearch"], "cache_minutes": 0})
        outcome = WebSearchService(runtime=runtime).search("q", 3, options, transport=transport(handler))
        assert outcome.results[0].title == "Ok" and not any("jina" in url for url in seen)

    def test_an_auth_refusal_moves_to_the_next_key(self) -> None:
        seen_keys: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_keys.append(request.headers.get("authorization") or request.headers.get("x-tavily-access-mode") or "")
            if "k2" in seen_keys[-1]:
                return httpx.Response(200, json={"results": [{"title": "T", "url": "https://t.example/", "content": "c"}]})
            return httpx.Response(401)

        options = SearchOptions.from_dict({"engines": ["tavily"], "keys": {"tavily": "k1\nk2"}, "cache_minutes": 0})
        outcome = WebSearchService().search("q", 3, options, transport=transport(handler))
        assert outcome.results[0].title == "T" and any("k2" in key for key in seen_keys)

    def test_an_answer_is_kept_for_its_few_minutes(self) -> None:
        now = [0.0]
        service = WebSearchService(cache=SearchCache(ttl_seconds=300.0, _clock=lambda: now[0]))
        hits = [0]

        def handler(request: httpx.Request) -> httpx.Response:
            hits[0] += 1
            return httpx.Response(200, json=searx_json(["A"]))

        options = SearchOptions.from_dict({"engines": ["searxng"], "cache_minutes": 5, "searxng_url": "https://mine.example/"})
        first = service.search("q", 3, options, transport=transport(handler))
        second = service.search("q", 3, options, transport=transport(handler))
        assert hits[0] == 1 and second.cache_hit and first.results[0].title == second.results[0].title
        now[0] = 301.0
        third = service.search("q", 3, options, transport=transport(handler))
        assert hits[0] == 2 and not third.cache_hit
