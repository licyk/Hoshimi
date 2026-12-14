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


ALL: tuple[Engine, ...] = (Engine.SEARXNG, Engine.DEGOOG, Engine.JINA, Engine.ANYSEARCH, Engine.TAVILY, Engine.DUCKDUCKGO, Engine.BING, Engine.BAIDU_HTML)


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
}


def facts(engine: Engine) -> EngineFacts:
    return FACTS[engine]


def by_id(raw: str) -> Engine | None:
    """The engine Settings names, or ``None`` for a name this version does not know."""
    try:
        return Engine(raw.strip().lower())
    except ValueError:
        return None
