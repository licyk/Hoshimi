"""Asking one engine. Each knows where it is, what to send, and how to read what comes back.

Ported from hanafubuki-agent ``service/providers/`` (``rest.rs``, ``instances.rs``, ``duckduckgo.rs``). Every engine
answers in its own JSON shape, read by :mod:`hoshimi.core.web.wire`; the ones that answer with a result page are in
:mod:`hoshimi.core.web.html_engines`.
"""

from __future__ import annotations

from typing import Any

import httpx

from hoshimi.core.net.policy import NetworkPolicy
from hoshimi.core.web.backoff import FailureClass
from hoshimi.core.web.engines import Engine, facts
from hoshimi.core.web.errors import EngineRefused
from hoshimi.core.web.html_engines import search_html
from hoshimi.core.web.httpclient import USER_AGENT, Client, refuse_from_response
from hoshimi.core.web.keyed_engines import KEYED, body
from hoshimi.core.web.keyed_engines import headers as keyed_headers
from hoshimi.core.web.keyed_engines import params as keyed_params
from hoshimi.core.web.normalize import SearchResult, normalize_results
from hoshimi.core.web.options import PUBLIC_DEGOOG, PUBLIC_SEARXNG, SearchOptions
from hoshimi.core.web.wire import InvalidResponse, decode

__all__ = ["USER_AGENT", "EngineRefused", "search_one"]

_HTML_ENGINES = (Engine.DUCKDUCKGO, Engine.BING, Engine.BAIDU_HTML)


def _headers(extra: dict[str, str] | None) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if extra:
        headers.update(extra)
    return headers


def _get_json(client: httpx.Client, url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None, engine: Engine) -> Any:
    try:
        response = client.get(url, params=params, headers=_headers(headers))
    except httpx.HTTPError as exc:
        raise EngineRefused(FailureClass.TRANSIENT, f"{exc.__class__.__name__}: {exc}") from None
    if response.status_code >= 400:
        raise refuse_from_response(response, engine)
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
        raise refuse_from_response(response, engine)
    try:
        return response.json()
    except ValueError:
        raise EngineRefused(FailureClass.UNKNOWN, "the answer was not JSON") from None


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


def _search_keyed(client: httpx.Client, engine: Engine, query: str, count: int, options: SearchOptions, key: str) -> list[SearchResult]:
    """One of the engines in :mod:`hoshimi.core.web.keyed_engines`: its own address, key header and request."""
    spec = KEYED[engine]
    headers = keyed_headers(engine, key)
    if spec.verb == "GET":
        url = spec.keyless_endpoint if not key and spec.keyless_endpoint else spec.endpoint
        payload = _get_json(client, url, params=keyed_params(engine, query, count, options, key), headers=headers, engine=engine)
    else:
        payload = _post_json(client, spec.endpoint, body=body(engine, query, count, options), headers=headers, engine=engine)
    return _results(payload, engine, count)


def search_one(engine: Engine, query: str, count: int, options: SearchOptions, key: str = "", *, transport: Any = None, network: NetworkPolicy | None = None) -> list[SearchResult]:
    """Ask one engine once (one key, one instance round). Raises :class:`EngineRefused` when it refuses."""
    network = network or NetworkPolicy()
    if engine in _HTML_ENGINES:
        with Client(facts(engine).endpoint, transport, network) as client:
            return search_html(client, engine, query, count, options)
    if engine in (Engine.SEARXNG, Engine.DEGOOG):
        base = options.searxng_url or (PUBLIC_SEARXNG[0] if engine is Engine.SEARXNG else PUBLIC_DEGOOG[0])
        with Client(base, transport, network) as client:
            return _search_instances(client, engine, query, count, options)
    if engine is Engine.JINA:
        with Client(facts(engine).endpoint, transport, network) as client:
            return _search_jina(client, query, count, key)
    if engine is Engine.ANYSEARCH:
        with Client(facts(engine).endpoint, transport, network) as client:
            return _search_anysearch(client, query, count)
    if engine is Engine.TAVILY:
        with Client(facts(engine).endpoint, transport, network) as client:
            return _search_tavily(client, query, count, key)
    if engine in KEYED:
        with Client(KEYED[engine].endpoint, transport, network) as client:
            return _search_keyed(client, engine, query, count, options, key)
    raise EngineRefused(FailureClass.UNKNOWN, f"{engine.value} is not supported by this gateway")
