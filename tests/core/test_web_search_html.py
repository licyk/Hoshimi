"""The engines that answer with a result page: the tree reader, and DuckDuckGo's light page, Bing and Baidu."""

from __future__ import annotations

import base64
from typing import Any

import httpx
import pytest

from hoshimi.core.web.backoff import FailureClass
from hoshimi.core.web.engines import Engine
from hoshimi.core.web.errors import EngineRefused
from hoshimi.core.web.html_engines import relevant, search_html
from hoshimi.core.web.htmlparse import parse_html
from hoshimi.core.web.options import SearchOptions

DDG_PAGE = """<table><tr><td><a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.python-httpx.org%2F&amp;rut=x" class='result-link'>HTTPX</a></td></tr>
<tr><td class='result-snippet'>
  A next-generation HTTP client for <b>Python</b>.
</td></tr>
<tr><td><a href="//duckduckgo.com/y.js?ad_domain=x" class='result-link'>Ad</a></td></tr>
<tr><td class='result-snippet'>ad</td></tr></table>"""

BING_TARGET = "https://example.org/second"
BING_PAGE = (
    '<ol id="b_results">'
    '<li class="b_algo"><h2><a href="https://example.org/httpx">HTTPX docs</a></h2><p class="b_lineclamp">HTTPX is a next-generation HTTP client for Python.</p></li>'
    f'<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?!&amp;&amp;p=abc&amp;u=a1{base64.urlsafe_b64encode(BING_TARGET.encode()).decode().rstrip("=")}&amp;ntb=1">Second httpx result</a></h2><p>More about httpx.</p></li>'
    "</ol>"
)

BAIDU_PAGE = (
    '<div class="result" mu="https://example.org/baidu-target">'
    '<h3><a href="https://www.baidu.com/link?url=abc">Baidu httpx result</a></h3>'
    '<div class="content-right">An abstract about httpx.</div></div>'
)

NOISE_PAGE = (
    '<div class="ad"><h3><a href="https://www.baidu.com/other">登录</a></h3></div>'
    '<a href="https://www.baidu.com/help">帮助</a>'
    '<a href="https://docs.example.org/real">The real result about httpx</a>'
)

BOT_WALL_PAGE = "<html><body>请完成安全验证后再继续</body></html>"


def client(html: str, status: int = 200) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status, html=html)))


class TestHtmlParse:
    def test_finds_by_tag_class_and_attribute_and_reads_text(self) -> None:
        root = parse_html('<div class="card big" data-x="1"><p>Hello <b>world</b></p><p>second</p></div>')
        cards = root.find_all("div", cls="card")
        assert len(cards) == 1 and cards[0].attr("data-x") == "1"
        assert [p.text() for p in cards[0].find_all("p")] == ["Hello world", "second"]
        assert cards[0].find("b") is not None and cards[0].find("span") is None

    def test_tolerates_an_unclosed_tag(self) -> None:
        root = parse_html("<ul><li>one<li>two</ul><p>after</p>")
        assert len(root.find_all("li")) == 2
        assert root.find("p") is not None and root.find("p").text() == "after"

    def test_void_elements_do_not_swallow_what_follows_them(self) -> None:
        root = parse_html("<p>a<br>b</p><p>c</p>")
        assert [p.text() for p in root.find_all("p")] == ["ab", "c"]


class TestDuckDuckGo:
    def test_reads_the_light_page_and_unpacks_uddg(self) -> None:
        results = search_html(client(DDG_PAGE), Engine.DUCKDUCKGO, "httpx", 8, SearchOptions())
        assert [(r.title, r.url, r.snippet) for r in results] == [("HTTPX", "https://www.python-httpx.org/", "A next-generation HTTP client for Python.")]

    def test_an_empty_page_answers_202_and_is_a_refusal(self) -> None:
        with pytest.raises(EngineRefused) as caught:
            search_html(client("<html></html>", 202), Engine.DUCKDUCKGO, "q", 8, SearchOptions())
        assert caught.value.kind in (FailureClass.UNKNOWN, FailureClass.TRANSIENT)

    def test_safe_search_is_asked_as_adlt(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, html=DDG_PAGE)

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            search_html(http, Engine.DUCKDUCKGO, "q", 8, SearchOptions(safe_search="strict"))
        assert "adlt=1" in seen[0]


class TestBing:
    def test_reads_cards_and_unpacks_a_signed_link(self) -> None:
        results = search_html(client(BING_PAGE), Engine.BING, "httpx python", 8, SearchOptions())
        assert [(r.title, r.url, r.snippet) for r in results] == [
            ("HTTPX docs", "https://example.org/httpx", "HTTPX is a next-generation HTTP client for Python."),
            ("Second httpx result", BING_TARGET, "More about httpx."),
        ]

    def test_a_page_about_something_else_is_no_answer(self) -> None:
        page = '<li class="b_algo"><h2><a href="https://recipes.example/cake">Chocolate cake</a></h2><p>Bake it for an hour.</p></li>'
        assert search_html(client(page), Engine.BING, "python httpx", 8, SearchOptions()) == []
        assert relevant("python httpx", []) is True

    def test_asks_for_the_market_when_one_is_set(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, html=BING_PAGE)

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            search_html(http, Engine.BING, "httpx python", 8, SearchOptions(region="zh-CN", safe_search="moderate"))
        assert "mkt=zh-CN" in seen[0] and "adlt=moderate" in seen[0]


class TestBaidu:
    def test_prefers_the_card_s_mu_attribute_and_reads_the_abstract(self) -> None:
        results = search_html(client(BAIDU_PAGE), Engine.BAIDU_HTML, "httpx", 8, SearchOptions())
        assert [(r.title, r.url, r.snippet) for r in results] == [("Baidu httpx result", "https://example.org/baidu-target", "An abstract about httpx.")]

    def test_falls_back_to_other_links_when_the_cards_are_not_where_expected(self) -> None:
        results = search_html(client(NOISE_PAGE), Engine.BAIDU_HTML, "httpx", 8, SearchOptions())
        assert [r.url for r in results] == ["https://docs.example.org/real"]

    def test_asks_for_twenty_results(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, html=BAIDU_PAGE)

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            search_html(http, Engine.BAIDU_HTML, "httpx", 8, SearchOptions())
        assert "wd=httpx" in seen[0] and "rn=20" in seen[0]


class TestBotWall:
    @pytest.mark.parametrize(
        ("engine", "page"),
        [(Engine.DUCKDUCKGO, BOT_WALL_PAGE), (Engine.BING, "<html>unusual traffic from your network</html>"), (Engine.BAIDU_HTML, "<html>访问异常</html>")],
    )
    def test_a_captcha_or_verification_page_is_a_bot_wall(self, engine: Engine, page: str) -> None:
        with pytest.raises(EngineRefused) as caught:
            search_html(client(page), engine, "q", 8, SearchOptions())
        assert caught.value.kind is FailureClass.BOT_WALL

    def test_an_http_error_carries_its_class(self) -> None:
        with pytest.raises(EngineRefused) as caught:
            search_html(client("", 503), Engine.BING, "q", 8, SearchOptions())
        assert caught.value.kind is FailureClass.TRANSIENT

    def test_a_request_that_fails_is_transient(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route", request=request)

        with httpx.Client(transport=httpx.MockTransport(handler)) as http, pytest.raises(EngineRefused) as caught:
            search_html(http, Engine.BING, "q", 8, SearchOptions())
        assert caught.value.kind is FailureClass.TRANSIENT


class TestInThePool:
    def test_a_bot_wall_on_duckduckgo_falls_over_to_bing(self) -> None:
        from hoshimi.core.web.service import SearchCache, WebSearchService

        def handler(request: httpx.Request) -> httpx.Response:
            if "duckduckgo" in str(request.url):
                return httpx.Response(200, html=BOT_WALL_PAGE)
            if "bing.com" in str(request.url):
                return httpx.Response(200, html=BING_PAGE)
            return httpx.Response(502)

        options = SearchOptions(engines=(Engine.DUCKDUCKGO, Engine.BING), cache_minutes=0)
        outcome = WebSearchService(cache=SearchCache()).search("httpx python", 8, options, transport=httpx.MockTransport(handler))
        assert [r.source for r in outcome.results] == ["bing", "bing"]
        assert any(f.engine is Engine.DUCKDUCKGO and f.kind is FailureClass.BOT_WALL for f in outcome.failures)

    def test_an_engine_named_in_settings_is_the_only_one_asked(self) -> None:
        from hoshimi.core.web.service import SearchCache, WebSearchService

        seen: list[Any] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, html=BAIDU_PAGE)

        options = SearchOptions.from_dict({"engines": ["baidu-html"], "cache_minutes": 0})
        outcome = WebSearchService(cache=SearchCache()).search("httpx", 8, options, transport=httpx.MockTransport(handler))
        assert len(seen) == 1 and "baidu.com" in seen[0] and outcome.results[0].source == "baidu-html"
