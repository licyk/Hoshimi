"""The engines that ask for a key: where each is asked, how the key goes, and what makes one usable."""

from __future__ import annotations

import httpx
import pytest

from hoshimi.core.web.engines import Engine
from hoshimi.core.web.keyed_engines import KEYED, body, headers, params
from hoshimi.core.web.options import SearchOptions
from hoshimi.core.web.providers import search_one
from hoshimi.core.web.service import SearchCache, WebSearchService

ANSWER = {"results": [{"title": "T", "url": "https://t.example/", "content": "c"}]}


def echo(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=ANSWER)

    return httpx.MockTransport(handler)


class TestRequests:
    def test_every_keyed_engine_has_a_spec_and_a_request(self) -> None:
        keyed = [engine for engine in Engine if engine in KEYED]
        assert len(keyed) == 16
        options = SearchOptions.from_dict({"extra": {"google": {"cse_id": "cx-1"}}})
        for engine in keyed:
            spec = KEYED[engine]
            assert spec.verb in ("GET", "POST") and spec.auth in ("bearer", "x-api-key", "query")
            if spec.verb == "GET":
                assert params(engine, "q", 8, options, "k")
            else:
                assert body(engine, "q", 8, options)

    def test_the_key_goes_where_the_engine_reads_it(self) -> None:
        assert headers(Engine.EXA, "k")["Authorization"] == "Bearer k"
        assert headers(Engine.PARALLEL, "k")["x-api-key"] == "k"
        assert headers(Engine.GOOGLE, "k") == {}  # in the query parameters
        assert params(Engine.GOOGLE, "q", 8, SearchOptions.from_dict({"extra": {"google": {"cse_id": "cx-1"}}}), "k")["key"] == "k"
        assert headers(Engine.BAIDU, "k")["X-Appbuilder-From"] == "openclaw"
        assert headers(Engine.DOUBAO, "k")["X-Traffic-Tag"] == "hoshimi"
        assert headers(Engine.EXA, "") == {}

    def test_each_engines_own_request_shape(self) -> None:
        options = SearchOptions.from_dict({"language": "zh", "extra": {"google": {"cse_id": "cx-1"}}})
        assert body(Engine.EXA, "q", 8, options) == {"query": "q", "search_type": "auto", "num_results": 8, "contents": {"highlights": {"highlights_per_url": 1}}}
        assert body(Engine.FIRECRAWL, "q", 50, options) == {"query": "q", "limit": 10}
        assert body(Engine.KEENABLE, "q", 8, options) == {"query": "q", "mode": "realtime"}
        assert body(Engine.PARALLEL, "q", 40, options)["advanced_settings"] == {"max_results": 20}
        assert body(Engine.SERPBASE, "q", 8, options) == {"q": "q", "hl": "zh", "gl": "cn", "page": 1}
        assert params(Engine.SERPLY, "q", 40, options) == {"q": "q", "num": 10, "hl": "zh", "gl": "cn"}
        assert body(Engine.OUTCRAWL, "q", 40, options) == {"query": "q", "limit": 20}
        assert params(Engine.GOOGLE, "q", 40, options, "k") == {"q": "q", "key": "k", "cx": "cx-1", "num": 10, "hl": "zh"}
        assert params(Engine.YOU, "q", 40, options) == {"query": "q", "count": 20}
        assert params(Engine.TINYFISH, "q", 8, options) == {"query": "q"}
        assert body(Engine.KIMI, "q", 8, options) == {"text_query": "q", "limit": 8, "timeout_seconds": 30}
        assert body(Engine.DEEPSEEK_TOOLS, "q", 5, options) == {"query": "q", "count": 8}  # 1.5x for what it drops
        assert body(Engine.BAIDU, "q", 8, options) == {
            "messages": [{"content": "q", "role": "user"}],
            "search_source": "baidu_search_v2",
            "resource_type_filter": [{"type": "web", "top_k": 8}],
        }
        assert body(Engine.DOUBAO, "q" * 200, 8, options)["query"] == "q" * 100
        assert body(Engine.METASO, "q", 8, options)["scope"] == "webpage"
        assert body(Engine.METASO, "q", 8, SearchOptions.from_dict({"extra": {"metaso": {"scope": "scholar"}}}))["scope"] == "scholar"
        assert body(Engine.METASO, "q", 8, SearchOptions.from_dict({"extra": {"metaso": {"scope": "nonsense"}}}))["scope"] == "webpage"
        assert body(Engine.YUANBAO, "q", 8, options) == {"query": "q", "mode": 0}

    def test_a_verb_that_does_not_belong_to_the_engine_is_an_error(self) -> None:
        with pytest.raises(KeyError):
            params(Engine.EXA, "q", 8, SearchOptions())
        with pytest.raises(KeyError):
            body(Engine.SERPLY, "q", 8, SearchOptions())


class TestSending:
    @pytest.mark.parametrize("engine", [Engine.EXA, Engine.PARALLEL, Engine.KIMI, Engine.DOUBAO])
    def test_a_keyed_engine_is_asked_and_its_answer_read(self, engine: Engine) -> None:
        seen: list[httpx.Request] = []
        results = search_one(engine, "q", 8, SearchOptions(), "the-key", transport=echo(seen))
        assert [r.title for r in results] == ["T"] and results[0].source == engine.value
        assert len(seen) == 1
        request = seen[0]
        assert str(request.url).startswith(KEYED[engine].endpoint)
        keyed_header = request.headers.get("authorization") or request.headers.get("x-api-key") or ""
        assert "the-key" in keyed_header

    def test_a_get_engine_sends_its_parameters_and_its_key_in_the_query(self) -> None:
        seen: list[httpx.Request] = []
        search_one(Engine.GOOGLE, "q", 8, SearchOptions.from_dict({"extra": {"google": {"cse_id": "cx-1"}}}), "the-key", transport=echo(seen))
        url = str(seen[0].url)
        assert "key=the-key" in url and "cx=cx-1" in url

    def test_you_falls_back_to_its_keyless_address_without_a_key(self) -> None:
        seen: list[httpx.Request] = []
        search_one(Engine.YOU, "q", 8, SearchOptions(), "", transport=echo(seen))
        assert str(seen[0].url).startswith(KEYED[Engine.YOU].keyless_endpoint)


class TestUsable:
    def test_an_engine_that_wants_a_key_is_not_in_the_pool_without_one(self) -> None:
        options = SearchOptions()
        assert not options.enabled(Engine.EXA)
        assert Engine.EXA not in options.pool("q")
        with_key = SearchOptions.from_dict({"keys": {"exa": "k"}})
        assert with_key.enabled(Engine.EXA) and Engine.EXA in with_key.pool("q")

    def test_a_key_in_the_environment_makes_the_engine_usable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("EXA_API_KEY", "env-key")
        assert SearchOptions().enabled(Engine.EXA)

    def test_an_allow_list_naming_an_engine_without_a_key_leaves_it_out(self) -> None:
        options = SearchOptions.from_dict({"engines": ["exa", "jina"]})
        assert options.pool("q") == (Engine.JINA,)


class TestInThePool:
    def test_a_keyed_engine_is_tried_in_turn_and_its_failure_falls_through(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            if "exa" in str(request.url):
                return httpx.Response(402, text="credits exhausted")
            return httpx.Response(200, json=ANSWER)

        options = SearchOptions.from_dict({"keys": {"exa": "k1", "kimi": "k2"}, "cache_minutes": 0, "engines": ["exa", "kimi"]})
        outcome = WebSearchService(cache=SearchCache()).search("q", 8, options, transport=httpx.MockTransport(handler))
        assert outcome.results[0].source == "kimi"
        assert [f.engine for f in outcome.failures] == [Engine.EXA] and outcome.failures[0].kind.value == "quota"

    def test_a_key_is_sent_in_full_and_never_in_the_failure_reason(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert "secret-key" in (request.headers.get("authorization") or "")
            return httpx.Response(401, text="unauthorized")

        options = SearchOptions.from_dict({"keys": {"exa": "secret-key"}, "cache_minutes": 0, "engines": ["exa"]})
        outcome = WebSearchService(cache=SearchCache()).search("q", 8, options, transport=httpx.MockTransport(handler))
        assert outcome.results == []
        assert all("secret-key" not in f.reason for f in outcome.failures)
