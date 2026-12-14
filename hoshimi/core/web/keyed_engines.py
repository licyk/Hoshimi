"""The engines that ask for an API key: the world's JSON search APIs, and the ones that serve China.

Ported from hanafubuki-agent ``service/providers/rest.rs`` (the endpoint and request-body table) and ``regional.rs``.
An engine is one row here — where to ask, how the key is sent, what to send — and its answer is read by
:mod:`hoshimi.core.web.wire`, which already knows every JSON shape they answer in.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hoshimi.core.web.engines import Engine


@dataclass(frozen=True)
class KeyedEngine:
    """Where one keyed engine is asked, how the key goes, and what it is sent."""

    endpoint: str
    verb: str
    """``GET`` (parameters) or ``POST`` (a JSON body)."""
    auth: str
    """``bearer`` (``Authorization: Bearer``), ``x-api-key``, or ``query`` (the key in the URL, Google CSE)."""
    keyless_endpoint: str = ""
    """A second address used when there is no key (You's agent search)."""


KEYED: dict[Engine, KeyedEngine] = {
    Engine.EXA: KeyedEngine("https://api.exa.ai/search", "POST", "bearer"),
    Engine.FIRECRAWL: KeyedEngine("https://api.firecrawl.dev/v2/search", "POST", "bearer"),
    Engine.KEENABLE: KeyedEngine("https://api.keenable.ai/v1/search", "POST", "x-api-key"),
    Engine.PARALLEL: KeyedEngine("https://api.parallel.ai/v1/search", "POST", "x-api-key"),
    Engine.SERPBASE: KeyedEngine("https://api.serpbase.dev/google/search", "POST", "x-api-key"),
    Engine.SERPLY: KeyedEngine("https://api.serply.io/v1/search", "GET", "x-api-key"),
    Engine.OUTCRAWL: KeyedEngine("https://api.outcrawl.ai/v1/search", "POST", "bearer"),
    Engine.GOOGLE: KeyedEngine("https://www.googleapis.com/customsearch/v1", "GET", "query"),
    Engine.YOU: KeyedEngine("https://ydc-index.io/v1/search", "GET", "x-api-key", keyless_endpoint="https://api.you.com/v1/agents/search"),
    Engine.TINYFISH: KeyedEngine("https://api.search.tinyfish.ai", "GET", "x-api-key"),
    Engine.KIMI: KeyedEngine("https://api.moonshot.cn/v1/tools/search", "POST", "bearer"),
    Engine.DEEPSEEK_TOOLS: KeyedEngine("https://api.deepseek.com/v1/tools/search", "POST", "bearer"),
    Engine.BAIDU: KeyedEngine("https://qianfan.baidubce.com/v2/ai_search/web_search", "POST", "bearer"),
    Engine.DOUBAO: KeyedEngine("https://open.feedcoopapi.com/search_api/web_search", "POST", "bearer"),
    Engine.METASO: KeyedEngine("https://metaso.cn/api/v1/search", "POST", "bearer"),
    Engine.YUANBAO: KeyedEngine("https://api.wsa.cloud.tencent.com/SearchPro", "POST", "bearer"),
}

# The headers some engines insist on.
EXTRA_HEADERS: dict[Engine, dict[str, str]] = {
    Engine.BAIDU: {"X-Appbuilder-From": "openclaw"},
    Engine.DOUBAO: {"X-Traffic-Tag": "hoshimi"},
}


def _gl(options: Any) -> str:
    """The market code for the language: ``cn`` for Chinese, ``us`` otherwise."""
    return "cn" if getattr(options, "language", "") == "zh" else "us"


def params(engine: Engine, query: str, count: int, options: Any, key: str = "") -> dict[str, Any]:
    """The query parameters of a ``GET`` engine."""
    lang = getattr(options, "language", "en")
    if engine is Engine.SERPLY:
        return {"q": query, "num": min(count, 10), "hl": lang, "gl": _gl(options)}
    if engine is Engine.GOOGLE:
        cse = str(getattr(options, "extra", {}).get(Engine.GOOGLE, {}).get("cse_id", ""))
        return {"q": query, "key": key, "cx": cse, "num": min(count, 10), "hl": lang}
    if engine is Engine.YOU:
        return {"query": query, "count": min(count, 20)}
    if engine is Engine.TINYFISH:
        return {"query": query}
    raise KeyError(f"{engine.value} is not a GET engine")


def body(engine: Engine, query: str, count: int, options: Any) -> dict[str, Any]:
    """The JSON body of a ``POST`` engine."""
    lang = getattr(options, "language", "en")
    if engine is Engine.EXA:
        return {"query": query, "search_type": "auto", "num_results": count, "contents": {"highlights": {"highlights_per_url": 1}}}
    if engine is Engine.FIRECRAWL:
        return {"query": query, "limit": min(count, 10)}
    if engine is Engine.KEENABLE:
        return {"query": query, "mode": "realtime"}
    if engine is Engine.PARALLEL:
        return {"objective": query, "search_queries": [query], "mode": "fast", "advanced_settings": {"max_results": min(count, 20)}}
    if engine is Engine.SERPBASE:
        return {"q": query, "hl": lang, "gl": _gl(options), "page": 1}
    if engine is Engine.OUTCRAWL:
        return {"query": query, "limit": min(count, 20)}
    if engine is Engine.KIMI:
        return {"text_query": query, "limit": min(count, 20), "timeout_seconds": 30}
    if engine is Engine.DEEPSEEK_TOOLS:
        return {"query": query, "count": min(-(-count * 3 // 2), 50)}
    if engine is Engine.BAIDU:
        return {
            "messages": [{"content": query, "role": "user"}],
            "search_source": "baidu_search_v2",
            "resource_type_filter": [{"type": "web", "top_k": min(count, 50)}],
        }
    if engine is Engine.DOUBAO:
        return {"query": query[:100], "search_type": "web", "count": min(count, 50), "need_summary": True}
    if engine is Engine.METASO:
        scope = str(getattr(options, "extra", {}).get(Engine.METASO, {}).get("scope", "webpage"))
        return {"q": query, "scope": scope if scope in ("webpage", "document", "scholar") else "webpage", "size": min(count, 50), "include_summary": True}
    if engine is Engine.YUANBAO:
        return {"query": query, "mode": 0}
    raise KeyError(f"{engine.value} is not a POST engine")


def headers(engine: Engine, key: str) -> dict[str, str]:
    """The headers a keyed engine's request carries beyond the common ones."""
    out = dict(EXTRA_HEADERS.get(engine, {}))
    if not key:
        return out
    spec = KEYED[engine]
    if spec.auth == "bearer":
        out["Authorization"] = f"Bearer {key}"
    elif spec.auth == "x-api-key":
        out["x-api-key"] = key
    return out
