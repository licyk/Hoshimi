"""Asking one engine. Each knows where it is, what to send, and how to read what comes back.

Ported from hanafubuki-agent ``service/providers/`` (``rest.rs``, ``instances.rs``, ``duckduckgo.rs``). Every engine
answers in its own JSON shape, read by :mod:`hoshimi.core.web.wire`; the one that answers in HTML (DuckDuckGo's light
page) is read here.
"""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from hoshimi.core.net.policy import NetworkPolicy, proxy_route
from hoshimi.core.web.backoff import FailureClass, classify, cooldown_seconds
from hoshimi.core.web.engines import Engine, facts
from hoshimi.core.web.normalize import SearchResult, normalize_results
from hoshimi.core.web.options import PUBLIC_DEGOOG, PUBLIC_SEARXNG, SearchOptions
from hoshimi.core.web.wire import InvalidResponse, decode

TIMEOUT = 30.0
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


class EngineRefused(Exception):
    """One engine refused, or answered something that is not results. Carries how to treat the refusal."""

    def __init__(self, kind: FailureClass, message: str, *, seconds: float | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.seconds = seconds


class _Client:
    """An HTTP client with the gateway's proxy routing, or the transport a test handed in."""

    def __init__(self, url: str, transport: Any, network: NetworkPolicy) -> None:
        self._transport = transport
        self._network = network
        self._url = url
        self._client: httpx.Client | None = None

    def __enter__(self) -> httpx.Client:
        if self._transport is not None:
            self._client = httpx.Client(transport=self._transport, timeout=TIMEOUT, follow_redirects=True)
        else:
            proxy, _ = proxy_route(httpx.URL(self._url), self._network)
            self._client = httpx.Client(proxy=proxy, timeout=TIMEOUT, follow_redirects=True, trust_env=False)
        return self._client

    def __exit__(self, *exc: object) -> None:
        if self._client is not None:
            self._client.close()


def _refuse_from_response(response: httpx.Response, engine: Engine) -> EngineRefused:
    """The refusal a non-2xx answer is, with its cooldown; the body is read only to classify it."""
    text = ""
    try:
        text = response.text[:4000]
    except httpx.HTTPError:
        pass
    kind, seconds = cooldown_seconds(response.status_code, text, serp=facts(engine).serp)
    if kind is FailureClass.UNKNOWN:
        kind = classify(response.status_code, "")
    return EngineRefused(kind, f"HTTP {response.status_code}", seconds=seconds)


def _get_json(client: httpx.Client, url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None, engine: Engine) -> Any:
    try:
        response = client.get(url, params=params, headers=_headers(headers))
    except httpx.HTTPError as exc:
        raise EngineRefused(FailureClass.TRANSIENT, f"{exc.__class__.__name__}: {exc}") from None
    if response.status_code >= 400:
        raise _refuse_from_response(response, engine)
    try:
        return response.json()
    except ValueError:
        raise EngineRefused(FailureClass.UNKNOWN, "the answer was not JSON") from None


def _post_json(client: httpx.Client, url: str, *, body: dict[str, Any], headers: dict[str, str] | None = None, engine: Engine) -> Any:
    try:
        response = client.post(url, json=body, headers=_headers(headers))
    except httpx.HTTPError as exc:
        raise EngineRefused(FailureClass.TRANSIENT, f"{exc.__class__.__name__}: {exc}") from None
    if response.status_code >= 400:
        raise _refuse_from_response(response, engine)
    try:
        return response.json()
    except ValueError:
        raise EngineRefused(FailureClass.UNKNOWN, "the answer was not JSON") from None


def _headers(extra: dict[str, str] | None) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if extra:
        headers.update(extra)
    return headers


def _results(payload: Any, engine: Engine, count: int) -> list[SearchResult]:
    try:
        rows = decode(payload, engine.value)
    except InvalidResponse as exc:
        raise EngineRefused(FailureClass.UNKNOWN, f"the answer was not results ({exc})") from None
    return normalize_results(rows, count)


# -- metasearch instances --------------------------------------------------------------------- #
def _search_instances(client: httpx.Client, engine: Engine, query: str, count: int, options: SearchOptions) -> list[SearchResult]:
    if engine is Engine.SEARXNG:
        bases = [options.searxng_url] if options.searxng_url else []
        bases += list(options.instances.get(Engine.SEARXNG, ())) + list(PUBLIC_SEARXNG)
    elif engine is Engine.DEGOOG:
        bases = list(options.instances.get(Engine.DEGOOG, ())) + list(PUBLIC_DEGOOG)
    else:
        raise EngineRefused(FailureClass.UNKNOWN, f"{engine.value} is not an instance engine")
    last: EngineRefused | None = None
    empty: list[SearchResult] | None = None
    for base in bases:
        base = base.rstrip("/")
        path = "/search" if engine is Engine.SEARXNG else ("/api/search" if not base.endswith("/api") else "/search")
        url = base + path
        params: dict[str, Any] = {"q": query, "format": "json"} if engine is Engine.SEARXNG else {"q": query, "type": "web"}
        try:
            payload = _get_json(client, url, params=params, engine=engine)
        except EngineRefused as exc:
            if exc.kind is FailureClass.AUTH:
                raise
            last = exc
            continue
        found = _results(payload, engine, count)
        if found:
            return found
        empty = found
    if empty is not None:
        return empty
    raise last or EngineRefused(FailureClass.UNKNOWN, f"no {engine.value} instance answered")


# -- direct JSON APIs ------------------------------------------------------------------------- #
def _search_jina(client: httpx.Client, query: str, count: int, key: str) -> list[SearchResult]:
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload = _get_json(client, "https://s.jina.ai/", params={"q": query}, headers=headers, engine=Engine.JINA)
    return _results(payload, Engine.JINA, count)


def _search_anysearch(client: httpx.Client, query: str, count: int) -> list[SearchResult]:
    payload = _post_json(client, facts(Engine.ANYSEARCH).endpoint, body={"query": query, "max_results": count}, engine=Engine.ANYSEARCH)
    return _results(payload, Engine.ANYSEARCH, count)


def _search_tavily(client: httpx.Client, query: str, count: int, key: str) -> list[SearchResult]:
    headers = {"Authorization": f"Bearer {key}"} if key else {"x-tavily-access-mode": "keyless"}
    payload = _post_json(client, facts(Engine.TAVILY).endpoint, body={"query": query, "max_results": count}, headers=headers, engine=Engine.TAVILY)
    return _results(payload, Engine.TAVILY, count)


# -- DuckDuckGo's light page (HTML) ------------------------------------------------------------ #
class _DuckDuckGo(HTMLParser):
    """Results of DuckDuckGo's light page: a ``result-link`` anchor, then a ``result-snippet`` cell."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self.field: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        classes = str(attr.get("class") or "").split()
        if tag == "a" and "result-link" in classes:
            href = str(attr.get("href") or "")
            target = parse_qs(urlparse(href).query).get("uddg", [""])[0] if "duckduckgo.com/l/" in href else href
            if target.startswith("//"):
                target = "https:" + target
            self.results.append({"title": "", "url": target, "snippet": ""})
            self.field = "title"
        elif tag == "td" and "result-snippet" in classes and self.results:
            self.field = "snippet"

    def handle_endtag(self, tag: str) -> None:
        if (tag == "a" and self.field == "title") or (tag == "td" and self.field == "snippet"):
            self.field = None

    def handle_data(self, data: str) -> None:
        if self.field and self.results:
            self.results[-1][self.field] += data


def _search_duckduckgo(client: httpx.Client, query: str, count: int) -> list[SearchResult]:
    try:
        response = client.get(facts(Engine.DUCKDUCKGO).endpoint, params={"q": query}, headers={**_headers(None), "Accept": "text/html"})
    except httpx.HTTPError as exc:
        raise EngineRefused(FailureClass.TRANSIENT, f"{exc.__class__.__name__}: {exc}") from None
    if response.status_code >= 400 or response.status_code == 202:
        # DuckDuckGo answers 202 with an empty page when it has had enough asks.
        raise _refuse_from_response(response, Engine.DUCKDUCKGO)
    parser = _DuckDuckGo()
    parser.feed(response.text)
    rows = [SearchResult(title=row["title"], url=row["url"], snippet=row["snippet"], source=Engine.DUCKDUCKGO.value, engines=(Engine.DUCKDUCKGO.value,)) for row in parser.results if row["url"].startswith("http") and "duckduckgo.com/y.js" not in row["url"]]
    return normalize_results(rows, count)


def search_one(engine: Engine, query: str, count: int, options: SearchOptions, key: str = "", *, transport: Any = None, network: NetworkPolicy | None = None) -> list[SearchResult]:
    """Ask one engine once (one key, one instance round). Raises :class:`EngineRefused` when it refuses."""
    network = network or NetworkPolicy()
    if engine in (Engine.SEARXNG, Engine.DEGOOG):
        base = options.searxng_url or (PUBLIC_SEARXNG[0] if engine is Engine.SEARXNG else PUBLIC_DEGOOG[0])
        with _Client(base, transport, network) as client:
            return _search_instances(client, engine, query, count, options)
    if engine is Engine.DUCKDUCKGO:
        with _Client(facts(engine).endpoint, transport, network) as client:
            return _search_duckduckgo(client, query, count)
    if engine is Engine.JINA:
        with _Client(facts(engine).endpoint, transport, network) as client:
            return _search_jina(client, query, count, key)
    if engine is Engine.ANYSEARCH:
        with _Client(facts(engine).endpoint, transport, network) as client:
            return _search_anysearch(client, query, count)
    if engine is Engine.TAVILY:
        with _Client(facts(engine).endpoint, transport, network) as client:
            return _search_tavily(client, query, count, key)
    raise EngineRefused(FailureClass.UNKNOWN, f"{engine.value} is not supported by this gateway")
