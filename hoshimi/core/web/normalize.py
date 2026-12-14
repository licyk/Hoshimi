"""What comes back from the engines, made one shape: one page once, with a short address and a clean snippet.

Ported from hanafubuki-agent ``service/normalize.rs`` and ``service/snippet.rs``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_TITLE_CHARS = 512
MAX_SNIPPET_CHARS = 8 * 1024
MAX_URL_CHARS = 2048
MAX_SOURCE_CHARS = 256
MAX_ENGINES = 8

# Query parameters that say who shared a link, not what it is. Two results that differ only in these are one page.
TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "gclsrc",
        "dclid",
        "yclid",
        "igshid",
        "ttclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "_gl",
        "spm",
        "spm_id_from",
        "vd_source",
        "share_medium",
        "share_source",
        "share_plat",
    }
)

# Words a page puts around its content to ask for something, left in the snippet by engines that read the whole page.
_NOISE = re.compile(
    r"\b(sign up|sign in|log in|login|subscribe(?: to| for)?|member[- ]?only|become a member|create (?:a )?free account|read more|continue reading|story continues|get started|install (?:the )?app|view on|medium membership|join \w+ for free|get updates from this writer|stories in your inbox|remember me for|unlock this|free to read|become a patron)\b",
    re.IGNORECASE,
)
_MARKERS = re.compile(r"^\s*(#{1,6}\s*|\[\s*x?\s*\]\s*|-\s*\[\s*x?\s*\]\s*|>\s*)", re.MULTILINE)


@dataclass(frozen=True)
class SearchResult:
    """One hit, as every engine's is made to look: a title, where it is, a line of it, and which engines returned it."""

    title: str
    url: str
    snippet: str
    source: str
    engines: tuple[str, ...] = ()
    published_at: str | None = None


def truncate(text: str, maximum: int) -> str:
    """``text`` cut to ``maximum`` characters; a snippet is bounded so one long page cannot fill the reply."""
    return text if len(text) <= maximum else text[:maximum]


def clean_snippet(text: str, source: str = "") -> str:
    """A snippet with the page's subscription-bait and markdown markers out, its whitespace folded, and its length bounded.

    Engines that answer with the whole page (Doubao, DeepSeek's tool) are cut at 2000 characters; the rest at 300.
    """
    text = _NOISE.sub(" ", text)
    text = _MARKERS.sub(" ", text)
    text = " ".join(text.split())
    return truncate(text, 2000 if source in ("doubao", "deepseek-tools") else 300)


def normalize_url(raw: str) -> str | None:
    """A result's address with its fragment and tracking parameters off, or ``None`` if it is not a page address.

    The query keeps its order otherwise: ``?id=3&sort=new`` is not ``?sort=new&id=3``. A ``#section`` is dropped,
    as two links to one page at two anchors are one result.
    """
    raw = raw.strip()
    if not raw or len(raw) > MAX_URL_CHARS:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    kept = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key.lower() not in TRACKING_PARAMS and not key.lower().startswith("utm_")]
    query = urlencode(kept)
    out = urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
    return out if len(out) <= MAX_URL_CHARS else None


def normalize_results(results: list[SearchResult], maximum: int) -> list[SearchResult]:
    """``results`` with every address made one shape, the same page kept once (the first engine's copy wins, with the
    others' names added to it), empty titles dropped, and no more than ``maximum`` of them."""
    seen: dict[str, int] = {}
    out: list[SearchResult] = []
    for result in results:
        url = normalize_url(result.url)
        if url is None:
            continue
        title = truncate(result.title.strip(), MAX_TITLE_CHARS)
        if not title:
            continue
        if url in seen:
            index = seen[url]
            first = out[index]
            engines = tuple(dict.fromkeys((*first.engines, *result.engines)))[:MAX_ENGINES]
            out[index] = replace(first, engines=engines, published_at=first.published_at or result.published_at)
            continue
        seen[url] = len(out)
        engines = tuple(dict.fromkeys(e.strip() for e in result.engines if e.strip()))[:MAX_ENGINES]
        out.append(
            SearchResult(
                title=title,
                url=url,
                snippet=truncate(clean_snippet(result.snippet, result.source), MAX_SNIPPET_CHARS),
                source=truncate(result.source.strip(), MAX_SOURCE_CHARS),
                engines=engines,
                published_at=(result.published_at or "").strip()[:128] or None,
            )
        )
        if len(out) == maximum:
            break
    return out
