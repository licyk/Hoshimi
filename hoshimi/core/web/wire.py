"""The answer of any JSON search API, read into results.

Ported from hanafubuki-agent ``service/providers/wire.rs``. Engines agree on nothing but JSON: some put the hits
under ``results``, some under ``data``, some under ``hits``, ``items``, ``organic``, ``pages``, ``webpages``,
``documents`` or ``scholars``; a hit's address is ``url`` or ``link``, its line is ``snippet``, ``content``,
``description``, ``summary`` or a list of ``highlights``. This reads all of those, so an engine is one endpoint
and one request body, not one parser.
"""

from __future__ import annotations

import json
from typing import Any

from hoshimi.core.web.normalize import SearchResult

_HIT_LISTS = ("results", "data", "hits", "items", "organic", "references", "pages", "search_results", "webpages", "documents", "scholars")
_TEXT_FIELDS = ("summary", "snippet", "content", "description")
_TEXT_LISTS = ("highlights", "snippets", "excerpts")
_DATE_FIELDS = ("publishedDate", "publishedAt", "published_at", "publish_date", "date")
_ERROR_CODES = ("code", "status")


class InvalidResponse(Exception):
    """The body was not JSON, or said it failed (a non-zero ``code`` or ``status`` at the top)."""


def _candidates(data: dict[str, Any]) -> list[Any]:
    out: list[Any] = []
    for key in _HIT_LISTS:
        value = data.get(key)
        if isinstance(value, list):
            out.extend(value)
        elif isinstance(value, dict) and key == "data":
            # ``data`` is sometimes a list of hits and sometimes an object holding ``results`` and ``web``.
            out.extend(value.get("results") or [])
            out.extend(value.get("web") or [])
    return out


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_text(item) for item in value)
    if isinstance(value, dict):
        return _text(value.get("text"))
    return ""


def _hit(hit: Any, engine: str) -> SearchResult | None:
    if not isinstance(hit, dict):
        return None
    url = hit.get("url") or hit.get("link") or ""
    if not isinstance(url, str) or not url:
        return None
    title = hit.get("title")
    title = title if isinstance(title, str) and title.strip() else url
    snippet = ""
    for field in _TEXT_FIELDS:
        value = _text(hit.get(field))
        if value:
            snippet = value
            break
    else:
        for field in _TEXT_LISTS:
            value = _text(hit.get(field))
            if value:
                snippet = value
                break
        else:
            snippet = _text(hit.get("chunks"))
    published = None
    for field in _DATE_FIELDS:
        value = hit.get(field)
        if isinstance(value, str) and value:
            published = value
            break
    if published is None:
        metatags = hit.get("pagemap")
        metatags = metatags.get("metatags") if isinstance(metatags, dict) else None
        first = metatags[0] if isinstance(metatags, list) and metatags and isinstance(metatags[0], dict) else {}
        published = first.get("article:published_time") or first.get("og:updated_time") or None
    return SearchResult(title=title, url=url, snippet=snippet, source=engine, engines=(engine,), published_at=published)


def decode(body: Any, engine: str) -> list[SearchResult]:
    """The hits in one JSON answer, before normalisation. Raises :class:`InvalidResponse` when there is nothing to read."""
    data = body
    if not isinstance(data, dict):
        try:
            data = json.loads(body)
        except (ValueError, TypeError):
            raise InvalidResponse("not JSON") from None
    if not isinstance(data, dict):
        raise InvalidResponse("not an object")
    for field in _ERROR_CODES:
        code = data.get(field)
        if isinstance(code, int) and code not in (0, 200):
            raise InvalidResponse(f"{field} {code}")
    results = [_hit(hit, engine) for hit in _candidates(data)]
    return [result for result in results if result is not None]
