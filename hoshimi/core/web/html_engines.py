"""The engines that answer with a result page rather than JSON: DuckDuckGo's light page, Bing and Baidu.

Ported from hanafubuki-agent ``service/providers/html.rs``: the URL and its query parameter, the card / anchor /
snippet selectors, the signed-link decoding, the bot-wall markers, and Bing's relevance check (a Bing SERP served
abroad can come back with reshuffled filler results that have nothing to do with the query).
"""

from __future__ import annotations

import base64
import itertools
import re
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from hoshimi.core.web.backoff import FailureClass
from hoshimi.core.web.engines import Engine
from hoshimi.core.web.errors import EngineRefused
from hoshimi.core.web.htmlparse import Node, parse_html
from hoshimi.core.web.httpclient import USER_AGENT, refuse_from_response
from hoshimi.core.web.normalize import SearchResult, normalize_results
from hoshimi.core.web.options import SearchOptions

_DDG_URL = "https://lite.duckduckgo.com/lite/"
_BING_URL = "https://www.bing.com/search"
_BAIDU_URL = "https://www.baidu.com/s"

_BASE = {
    Engine.DUCKDUCKGO: "https://duckduckgo.com",
    Engine.BING: "https://www.bing.com",
    Engine.BAIDU_HTML: "https://www.baidu.com",
}

_SAFE_ADLT = {"off": "-1", "moderate": "0", "strict": "1"}
_BING_ADLT = {"off": "off", "moderate": "moderate", "strict": "strict"}

_BOT_WALL = ("captcha", "unusual traffic", "robot check", "访问异常", "安全验证")

# The search page's own furniture, never a result.
_IGNORED_HOSTS = (
    "bing.com",
    "baidu.com",
    "bdstatic.com",
    "so.com",
    "360.cn",
    "qhimg.com",
    "sogou.com",
    "sogoucdn.com",
    "toutiao.com",
    "zjurl.cn",
    "bytedance.com",
    "snssdk.com",
    "ixigua.com",
    "microsoft.com",
    "msn.com",
    "msn.cn",
    "google.com",
    "gstatic.com",
    "googleusercontent.com",
    "mozilla.org",
    "apple.com",
    "adobe.com",
)
_IGNORED_TITLES = {"登录", "注册", "首页", "更多", "下载", "帮助", "反馈", "设置"}


def _request(engine: Engine, query: str, options: SearchOptions) -> tuple[str, dict[str, str]]:
    """Where to ask, and what to send."""
    if engine is Engine.DUCKDUCKGO:
        return _DDG_URL, {"q": query, "adlt": _SAFE_ADLT.get(options.safe_search, "-1")}
    if engine is Engine.BING:
        params = {"q": query, "adlt": _BING_ADLT.get(options.safe_search, "off")}
        if options.region:
            params["mkt"] = options.region
        return _BING_URL, params
    if engine is Engine.BAIDU_HTML:
        return _BAIDU_URL, {"wd": query, "rn": "20"}
    raise EngineRefused(FailureClass.UNKNOWN, f"{engine.value} is not an HTML engine")


def _decode_url(href: str, engine: Engine) -> str | None:
    """The result an anchor points at: a redirector's own wrapper is unpacked when it has one."""
    base = _BASE.get(engine, "https://duckduckgo.com/")
    target = urljoin(base, href)
    parsed = urlparse(target)
    query = parse_qs(parsed.query)
    if engine is Engine.DUCKDUCKGO:
        if query.get("uddg"):
            return query["uddg"][0]
        return target
    if engine is Engine.BING and parsed.path.startswith("/ck/a"):
        wrapped = (query.get("u") or [""])[0]
        if wrapped:
            encoded = wrapped.removeprefix("a1").rstrip("=")
            try:
                decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8", errors="replace")
            except ValueError:
                decoded = ""
            if decoded.startswith(("https://", "http://")):
                return decoded
    return target


def _result(engine: Engine, title: str, url: str, snippet: str) -> SearchResult:
    return SearchResult(title=title, url=url, snippet=snippet, source=engine.value, engines=(engine.value,))


def _parse(html: str, engine: Engine) -> list[SearchResult]:
    """The results on the page of one engine."""
    document = parse_html(html)
    if engine is Engine.DUCKDUCKGO:
        snippets = [node.text() for node in document.find_all(cls="result-snippet")]
        out: list[SearchResult] = []
        for index, link in enumerate(document.find_all("a", cls="result-link")):
            href = link.attr("href")
            url = _decode_url(href, engine) if href else None
            # DuckDuckGo's own ad redirector (``/y.js``) is not a result.
            if url and "duckduckgo.com/y.js" not in url:
                out.append(_result(engine, link.text(), url, snippets[index] if index < len(snippets) else ""))
        return out
    if engine is Engine.BING:
        cards, anchor_sel, snippet_sel = document.find_all("li", cls="b_algo"), "h2", "p"
    else:
        cards, anchor_sel, snippet_sel = [node for node in document.find_all("div") if "result" in node.classes()], "h3", None
    found: list[SearchResult] = []
    for card in cards:
        holder = card.find(anchor_sel)
        link = holder.find("a") if holder is not None else card.find("a")
        if link is None:
            continue
        href = (card.attr("mu") if engine is Engine.BAIDU_HTML else None) or link.attr("href")
        if not href:
            continue
        url = _decode_url(href, engine)
        if url is None:
            continue
        if snippet_sel:
            snippet_node = card.find(snippet_sel)
        else:
            snippet_node = card.find(cls="content-right") or card.find(cls="c-abstract")
        found.append(_result(engine, link.text(), url, snippet_node.text() if snippet_node is not None else ""))
    if found:
        return found
    return _loose_links(document, engine)


def _loose_links(document: Node, engine: Engine) -> list[SearchResult]:
    """When the page's cards were not where expected: any link out that is not the search page's own."""
    out: list[SearchResult] = []
    for link in document.find_all("a"):
        href = link.attr("href")
        if not href:
            continue
        parsed = urlparse(href)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            continue
        host = parsed.hostname.lower()
        if any(host == ignored or host.endswith(f".{ignored}") for ignored in _IGNORED_HOSTS):
            continue
        title = link.text()
        if not title or title in _IGNORED_TITLES:
            continue
        out.append(_result(engine, title, href, ""))
        if len(out) >= 25:
            break
    return out


def _tokens(query: str) -> list[str]:
    """The words a relevant result should mention: the query's alphanumeric runs, and its CJK bigrams."""
    tokens = [token for token in re.split(r"[^0-9a-z]+", query.lower()) if len(token) >= 2]
    tokens += ["".join(pair) for pair in itertools.pairwise(query) if all("\u4e00" <= char <= "\u9fff" for char in pair)]
    tokens = sorted(set(tokens))
    if any(not token.isdigit() for token in tokens):
        tokens = [token for token in tokens if not token.isdigit()]
    return tokens


def relevant(query: str, results: list[SearchResult]) -> bool:
    """Whether a Bing page is about the query at all: enough of its results mention enough of the query's words.

    Bing serves a region's market; asked from elsewhere it can answer with a page of results that match nothing
    the user asked. Treating such a page as an empty answer lets the next engine try instead.
    """
    tokens = _tokens(query)
    if not tokens or not results:
        return True
    matched: set[str] = set()
    hits = 0
    for result in results:
        text = f"{result.title} {result.snippet} {result.url}".lower()
        found = [token for token in tokens if token in text]
        if found:
            hits += 1
            matched.update(found)
    return hits >= max(1, -(-len(results) // 3)) and (len(matched) >= min(len(tokens), 2) or len(matched) * 2 >= len(tokens))


def search_html(client: httpx.Client, engine: Engine, query: str, count: int, options: SearchOptions) -> list[SearchResult]:
    """Ask one HTML engine once and read its page. Raises :class:`EngineRefused` when it refuses."""
    url, params = _request(engine, query, options)
    try:
        response = client.get(url, params=params, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
    except httpx.HTTPError as exc:
        raise EngineRefused(FailureClass.TRANSIENT, f"{exc.__class__.__name__}: {exc}") from None
    if response.status_code >= 400 or (engine is Engine.DUCKDUCKGO and response.status_code == 202):
        # DuckDuckGo answers 202 with an empty page when it has had enough asks.
        raise refuse_from_response(response, engine)
    html = response.text
    lower = html.lower()
    if any(marker in lower for marker in _BOT_WALL):
        raise EngineRefused(FailureClass.BOT_WALL, f"{engine.value} answered with a bot wall")
    results = _parse(html, engine)
    if engine is Engine.BING and not relevant(query, results):
        results = []
    return normalize_results(results, count)
