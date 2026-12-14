"""What the engine pool is told to do: which engines it may use, which it should try first, and with what keys.

Ported from hanafubuki-agent ``engines/config.rs`` and ``engines/plan.rs`` (the routing half). Settings is a plain
dict (``playground.search``), so an older config file without the key still reads as the defaults.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from hoshimi.core.web.engines import ALL, Engine, facts

DEFAULT_CACHE_MINUTES = 5

# The pool when Settings names none: the metasearch instances first, then the direct APIs, then the scrape.
DEFAULT_POOL: tuple[Engine, ...] = (Engine.SEARXNG, Engine.DEGOOG, Engine.JINA, Engine.ANYSEARCH, Engine.TAVILY, Engine.DUCKDUCKGO, Engine.BING, Engine.BAIDU_HTML)

# Public SearXNG instances, tried in turn when no instance is configured (hanafubuki-agent ``instances.rs``).
PUBLIC_SEARXNG: tuple[str, ...] = ("https://opnxng.com", "https://priv.au", "https://searx.be", "https://searx.tiekoetter.com", "https://search.inetol.net", "https://paulgo.io")

# Public Degoog instances, the same way (Degoog is a Google front end; its API is ``/api/search``).
PUBLIC_DEGOOG: tuple[str, ...] = ("https://dggoog.com", "https://degoog.org")

# Queries in these scripts are searched with the CJK pool.
_CJK_RANGES = ((0x4E00, 0x9FFF), (0x3040, 0x30FF), (0xAC00, 0xD7AF))


def _clean_engines(raw: Any) -> list[Engine]:
    """A list of engine ids (or one comma-separated string) as engines, unknown names dropped, order kept, no repeats."""
    if isinstance(raw, str):
        items = [part.strip() for part in raw.replace("\n", ",").split(",")]
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    out: list[Engine] = []
    for item in items:
        if not isinstance(item, str):
            continue
        try:
            engine = Engine(item.strip().lower())
        except ValueError:
            continue
        if engine not in out:
            out.append(engine)
    return out


def _clean_keys(raw: Any) -> dict[Engine, tuple[str, ...]]:
    """``{engine: "k1\\nk2"}`` as engines to their keys, in order, no repeats."""
    out: dict[Engine, tuple[str, ...]] = {}
    if not isinstance(raw, dict):
        return out
    for name, value in raw.items():
        try:
            engine = Engine(str(name).strip().lower())
        except ValueError:
            continue
        if isinstance(value, list):
            parts = [str(part) for part in value]
        elif isinstance(value, str):
            parts = value.replace("\n", ",").replace(";", ",").split(",")
        else:
            continue
        keys = tuple(dict.fromkeys(part.strip() for part in parts if part.strip()))
        if keys:
            out[engine] = keys
    return out


def _clean_instances(raw: Any) -> dict[Engine, tuple[str, ...]]:
    out: dict[Engine, tuple[str, ...]] = {}
    if not isinstance(raw, dict):
        return out
    for name, value in raw.items():
        try:
            engine = Engine(str(name).strip().lower())
        except ValueError:
            continue
        if isinstance(value, str):
            parts = value.replace("\n", ",").split(",")
        elif isinstance(value, list):
            parts = [str(part) for part in value]
        else:
            continue
        urls = tuple(dict.fromkeys(part.strip().rstrip("/") for part in parts if part.strip() and part.strip().startswith(("http://", "https://"))))
        if urls:
            out[engine] = urls
    return out


def is_cjk(text: str) -> bool:
    """Whether a query is written in Chinese, Japanese or Korean, which picks the CJK pool."""
    return any(lo <= ord(char) <= hi for char in text for lo, hi in _CJK_RANGES)


def _clean_extra(raw: Any) -> dict[Engine, dict[str, str]]:
    """``{engine: {field: value}}``: per-engine settings that are not a key or an instance."""
    out: dict[Engine, dict[str, str]] = {}
    if not isinstance(raw, dict):
        return out
    for name, value in raw.items():
        try:
            engine = Engine(str(name).strip().lower())
        except ValueError:
            continue
        if isinstance(value, dict):
            cleaned = {str(key): str(item) for key, item in value.items() if item is not None and str(item).strip()}
            if cleaned:
                out[engine] = cleaned
    return out


@dataclass(frozen=True)
class SearchOptions:
    """Settings ``playground.search``: the pool, what is turned off, the keys and the instances."""

    engines: tuple[Engine, ...] = ()
    """When set, only these engines may be asked (order kept as a hint). Empty: the whole default pool."""
    disabled: tuple[Engine, ...] = ()
    order: tuple[Engine, ...] = ()
    """When set, tried in this order before the rest."""
    keys: dict[Engine, tuple[str, ...]] = field(default_factory=dict)
    searxng_url: str = ""
    """The operator's own SearXNG; empty tries the public instances."""
    instances: dict[Engine, tuple[str, ...]] = field(default_factory=dict)
    extra: dict[Engine, dict[str, str]] = field(default_factory=dict)
    """Per-engine settings that are not a key or an instance: Google's ``cse_id``, Metaso's ``scope``."""
    language: str = "auto"
    region: str = ""
    safe_search: str = "off"
    """``off``, ``moderate`` or ``strict``, asked of the engines that take it (Bing's ``adlt``, DuckDuckGo's ``adlt``)."""
    cache_minutes: int = DEFAULT_CACHE_MINUTES

    @classmethod
    def from_dict(cls, raw: Any) -> SearchOptions:
        """Read ``playground.search``; anything missing or of the wrong kind reads as its default."""
        if not isinstance(raw, dict):
            return cls()
        cache = raw.get("cache_minutes", DEFAULT_CACHE_MINUTES)
        if isinstance(cache, bool) or not isinstance(cache, (int, float)):
            cache = DEFAULT_CACHE_MINUTES
        return cls(
            engines=tuple(_clean_engines(raw.get("engines"))),
            disabled=tuple(_clean_engines(raw.get("disabled"))),
            order=tuple(_clean_engines(raw.get("order"))),
            keys=_clean_keys(raw.get("keys")),
            searxng_url=str(raw.get("searxng_url") or "").strip().rstrip("/"),
            instances=_clean_instances(raw.get("instances")),
            extra=_clean_extra(raw.get("extra")),
            language=str(raw.get("language") or "auto").strip() or "auto",
            region=str(raw.get("region") or "").strip(),
            safe_search=str(raw.get("safe_search") or "off").strip().lower() or "off",
            cache_minutes=max(0, int(cache)),
        )

    def enabled(self, engine: Engine) -> bool:
        """Whether Settings lets this engine be asked: not disabled, and either no allow-list or on it."""
        if engine in self.disabled:
            return False
        # An engine that asks for a key cannot be asked without one: leaving it in the pool would only add
        # "no key" to the failures of every search.
        if not facts(engine).keyless and not self.keys_for(engine):
            return False
        if not self.engines:
            return True
        return engine in self.engines

    def pool(self, query: str) -> tuple[Engine, ...]:
        """The engines to try, in order.

        The operator's explicit order first; else the configured SearXNG (its metasearch is the best single
        starting point); then the intent's preference for this query (finance, academic, code, news, shopping);
        then the default pool; then the rest of the known engines. Disabled and disallowed engines are gone;
        when the request wants a time range, engines that can filter by time come first.
        """
        allowed = [engine for engine in ALL if self.enabled(engine)]
        if not allowed:
            return ()
        if self.engines:
            # An allow-list is also the order the operator wrote: try them that way, then nothing else.
            return tuple(engine for engine in self.engines if engine in allowed)
        if self.order:
            ordered = [engine for engine in self.order if engine in allowed]
            ordered += [engine for engine in allowed if engine not in ordered]
        else:
            head: list[Engine] = []
            if Engine.SEARXNG in allowed:
                head.append(Engine.SEARXNG)
            head += [engine for engine in intent_preference(query) if engine in allowed]
            head += [engine for engine in DEFAULT_POOL if engine in allowed]
            ordered = head + [engine for engine in allowed if engine not in head]
        ordered = list(dict.fromkeys(ordered))
        return tuple(ordered)

    def keys_for(self, engine: Engine) -> tuple[str, ...]:
        """The keys for one engine, from Settings, then from the environment; empty when it needs none or has none."""
        configured = self.keys.get(engine)
        if configured:
            return configured
        for name in facts(engine).key_env:
            value = _env(name)
            if value:
                return (value,)
        return ()


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


# What a query is about, and which engines serve that better (hanafubuki-agent ``intent_preference``).
_INTENT_RULES: tuple[tuple[tuple[str, ...], tuple[Engine, ...]], ...] = (
    (
        (
            "股票",
            "基金",
            "财报",
            "利率",
            "汇率",
            "贷款",
            "债券",
            "通胀",
            "市值",
            "ipo",
            "加密货币",
            "比特币",
            "stock",
            "equity",
            "fund",
            "earnings",
            "inflation",
            "interest rate",
            "forex",
            "lpr",
            "crypto",
            "bitcoin",
            "nasdaq",
            "nyse",
        ),
        (Engine.SEARXNG, Engine.DEGOOG, Engine.TAVILY, Engine.JINA, Engine.DUCKDUCKGO),
    ),
    (
        ("论文", "文献", "学术", "引用", "期刊", "会议", "研究综述", "arxiv", "doi", "citation", "paper", "study", "pubmed", "scholar", "journal", "conference", "preprint"),
        (Engine.JINA, Engine.SEARXNG, Engine.TAVILY, Engine.DEGOOG, Engine.DUCKDUCKGO),
    ),
    (
        (
            "代码",
            "报错",
            "编译",
            "函数",
            "接口",
            "依赖",
            "仓库",
            "github",
            "gitlab",
            "npm",
            "pypi",
            "python",
            "javascript",
            "typescript",
            "rust",
            "golang",
            "java",
            "docker",
            "kubernetes",
            "stack trace",
            "exception",
            "regex",
            "api error",
        ),
        (Engine.SEARXNG, Engine.DEGOOG, Engine.JINA, Engine.TAVILY, Engine.DUCKDUCKGO),
    ),
    (
        ("新闻", "最新", "今天", "昨天", "本周", "本月", "今年", "发布", "突发", "breaking", "today", "latest", "this week", "this month", "announced", "launch"),
        (Engine.SEARXNG, Engine.DEGOOG, Engine.JINA, Engine.DUCKDUCKGO, Engine.TAVILY),
    ),
    (
        ("价格", "购买", "优惠", "折扣", "测评", "推荐", "哪款", "性价比", "price", "buy", "discount", "deal", "review", "best", "cheap"),
        (Engine.SEARXNG, Engine.DEGOOG, Engine.DUCKDUCKGO, Engine.TAVILY, Engine.JINA),
    ),
)


def intent_preference(query: str) -> tuple[Engine, ...]:
    """Engines that serve this query's subject better; empty when no rule matches."""
    lower = query.lower()
    for words, order in _INTENT_RULES:
        if any(word in lower for word in words):
            return order
    return ()
