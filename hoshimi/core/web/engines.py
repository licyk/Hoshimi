"""The engines there are, and what is true of each: whether it needs a key, whether it scrapes a SERP, whether it can
filter by time.

Ported from hanafubuki-agent ``engines/catalog.rs``, kept to what this gateway asks. Each engine's id is what Settings
names and what a result's ``source`` says.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Engine(str, Enum):
    """A search engine. The value is its id, in Settings and in a result's ``source``."""

    SEARXNG = "searxng"
    """A SearXNG instance's JSON API: the operator's own, or one of the public ones. Metasearch, no key."""
    DEGOOG = "degoog"
    """A Degoog instance's JSON API (``/api/search``): Google's results through a privacy proxy. No key."""
    JINA = "jina"
    """Jina's search endpoint (``s.jina.ai``): no key, a small free allowance."""
    ANYSEARCH = "anysearch"
    """AnySearch's JSON API: no key."""
    TAVILY = "tavily"
    """Tavily's JSON API: a key, or its keyless mode."""
    DUCKDUCKGO = "duckduckgo"
    """DuckDuckGo's light page, read as HTML. No key; a scrape, so a bot wall is a risk."""
    BING = "bing"
    """Bing's result page, read as HTML. No key; a scrape."""
    BAIDU_HTML = "baidu-html"
    """Baidu's result page, read as HTML. No key; a scrape. (The Qianfan JSON API is a different engine.)"""
    EXA = "exa"
    """Exa's JSON API: a key."""
    FIRECRAWL = "firecrawl"
    """Firecrawl's JSON API: a key."""
    KEENABLE = "keenable"
    """Keenable's JSON API: a key."""
    PARALLEL = "parallel"
    """Parallel's JSON API: a key."""
    SERPBASE = "serpbase"
    """Serpbase's Google results API: a key."""
    SERPLY = "serply"
    """Serply's Google results API: a key."""
    OUTCRAWL = "outcrawl"
    """Outcrawl's JSON API: a key."""
    GOOGLE = "google"
    """Google's Programmable Search JSON API: a key and a search-engine id (``extra.google.cse_id``)."""
    YOU = "you"
    """You.com's JSON API: a key, or its keyless agent search."""
    TINYFISH = "tinyfish"
    """Tinyfish's JSON API: a key."""
    KIMI = "kimi"
    """Moonshot (Kimi)'s web search API: a key."""
    DEEPSEEK_TOOLS = "deepseek-tools"
    """DeepSeek's own search tool API: a key."""
    BAIDU = "baidu"
    """Baidu's Qianfan web-search API: a key."""
    DOUBAO = "doubao"
    """Doubao's (ByteDance) web search API: a key."""
    METASO = "metaso"
    """Metaso's search API: a key; ``extra.metaso.scope`` is ``webpage``, ``document`` or ``scholar``."""
    YUANBAO = "yuanbao"
    """Tencent Yuanbao's search API: a key."""


ALL: tuple[Engine, ...] = (
    Engine.SEARXNG,
    Engine.DEGOOG,
    Engine.JINA,
    Engine.ANYSEARCH,
    Engine.TAVILY,
    Engine.DUCKDUCKGO,
    Engine.BING,
    Engine.BAIDU_HTML,
    Engine.EXA,
    Engine.FIRECRAWL,
    Engine.KEENABLE,
    Engine.PARALLEL,
    Engine.SERPBASE,
    Engine.SERPLY,
    Engine.OUTCRAWL,
    Engine.GOOGLE,
    Engine.YOU,
    Engine.TINYFISH,
    Engine.KIMI,
    Engine.DEEPSEEK_TOOLS,
    Engine.BAIDU,
    Engine.DOUBAO,
    Engine.METASO,
    Engine.YUANBAO,
)


@dataclass(frozen=True)
class EngineFacts:
    """What is true of an engine, which decides how it is asked and how its failures are treated."""

    keyless: bool
    """Whether it can be asked with no key at all."""
    serp: bool = False
    """Whether it scrapes a search engine's result page. Such engines share a wall: one recognised takes the rest with it."""
    supports_time: bool = False
    """Whether the request can ask it for results from a period (day, week, month)."""
    endpoint: str = ""
    """Where it is asked, when that is one address."""
    key_env: tuple[str, ...] = field(default_factory=tuple)
    """Environment variables a key may come from, before Settings is read."""


FACTS: dict[Engine, EngineFacts] = {
    Engine.SEARXNG: EngineFacts(keyless=True, supports_time=True),
    Engine.DEGOOG: EngineFacts(keyless=True, supports_time=True),
    Engine.JINA: EngineFacts(keyless=True, endpoint="https://s.jina.ai/"),
    Engine.ANYSEARCH: EngineFacts(keyless=True, endpoint="https://api.anysearch.com/v1/search"),
    Engine.TAVILY: EngineFacts(keyless=True, endpoint="https://api.tavily.com/search", key_env=("TAVILY_API_KEY",)),
    Engine.DUCKDUCKGO: EngineFacts(keyless=True, serp=True, supports_time=True, endpoint="https://lite.duckduckgo.com/lite/"),
    Engine.BING: EngineFacts(keyless=True, serp=True, endpoint="https://www.bing.com/search"),
    Engine.BAIDU_HTML: EngineFacts(keyless=True, serp=True, endpoint="https://www.baidu.com/s"),
    Engine.EXA: EngineFacts(keyless=False, endpoint="https://api.exa.ai/search", key_env=("EXA_API_KEY",)),
    Engine.FIRECRAWL: EngineFacts(keyless=False, endpoint="https://api.firecrawl.dev/v2/search", key_env=("FIRECRAWL_API_KEY",)),
    Engine.KEENABLE: EngineFacts(keyless=False, endpoint="https://api.keenable.ai/v1/search", key_env=("KEENABLE_API_KEY",)),
    Engine.PARALLEL: EngineFacts(keyless=False, endpoint="https://api.parallel.ai/v1/search", key_env=("PARALLEL_API_KEY",)),
    Engine.SERPBASE: EngineFacts(keyless=False, endpoint="https://api.serpbase.dev/google/search", key_env=("SERPBASE_API_KEY",)),
    Engine.SERPLY: EngineFacts(keyless=False, endpoint="https://api.serply.io/v1/search", key_env=("SERPLY_API_KEY",)),
    Engine.OUTCRAWL: EngineFacts(keyless=False, endpoint="https://api.outcrawl.ai/v1/search", key_env=("OUTCRAWL_API_KEY",)),
    Engine.GOOGLE: EngineFacts(keyless=False, endpoint="https://www.googleapis.com/customsearch/v1", key_env=("GOOGLE_CSE_API_KEY",)),
    Engine.YOU: EngineFacts(keyless=False, endpoint="https://ydc-index.io/v1/search", key_env=("YDC_API_KEY", "YOUCOM_API_KEY")),
    Engine.TINYFISH: EngineFacts(keyless=False, endpoint="https://api.search.tinyfish.ai", key_env=("TINYFISH_API_KEY",)),
    Engine.KIMI: EngineFacts(keyless=False, endpoint="https://api.moonshot.cn/v1/tools/search", key_env=("MOONSHOT_API_KEY",)),
    Engine.DEEPSEEK_TOOLS: EngineFacts(keyless=False, endpoint="https://api.deepseek.com/v1/tools/search", key_env=("DEEPSEEK_TOOLS_API_KEY", "DEEPSEEK_API_KEY")),
    Engine.BAIDU: EngineFacts(keyless=False, endpoint="https://qianfan.baidubce.com/v2/ai_search/web_search", key_env=("BAIDU_API_KEY",)),
    Engine.DOUBAO: EngineFacts(keyless=False, endpoint="https://open.feedcoopapi.com/search_api/web_search", key_env=("DOUBAO_SEARCH_API_KEY", "WEB_SEARCH_API_KEY")),
    Engine.METASO: EngineFacts(keyless=False, endpoint="https://metaso.cn/api/v1/search", key_env=("METASO_API_KEY",)),
    Engine.YUANBAO: EngineFacts(keyless=False, endpoint="https://api.wsa.cloud.tencent.com/SearchPro", key_env=("TENCENTCLOUD_WSA_APIKEY",)),
}


def facts(engine: Engine) -> EngineFacts:
    return FACTS[engine]


def by_id(raw: str) -> Engine | None:
    """The engine Settings names, or ``None`` for a name this version does not know."""
    try:
        return Engine(raw.strip().lower())
    except ValueError:
        return None
