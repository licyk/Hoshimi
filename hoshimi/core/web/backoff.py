"""How a search engine's refusal is read, and how long to stay away from it.

Ported from hanafubuki-agent ``engines/backoff.rs``. Error bodies are inspected only to classify the
retry policy; they are never kept.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum


class FailureClass(str, Enum):
    """What kind of refusal an engine gave, which decides how long to wait before asking it again."""

    AUTH = "auth"
    """The key was refused (401/403): nothing changes until the key does."""
    QUOTA = "quota"
    """The account has no credit left (402, "limit exceeded"): a while."""
    BOT_WALL = "bot_wall"
    """A captcha or "verify you are human" page: the engine scrapes a SERP and was recognised."""
    REGION = "region"
    """The engine does not serve this country: a day."""
    TRANSIENT = "transient"
    """A 429 or a 5xx: a moment, and worth one more try."""
    UNKNOWN = "unknown"
    """Anything else; the engine is skipped for this search only."""


# What each class keeps an engine out for, when the body does not say (a Retry-After header, a "resets in" line).
COOLDOWN_SECONDS: dict[FailureClass, float | None] = {
    FailureClass.AUTH: None,
    FailureClass.QUOTA: 45 * 60,
    FailureClass.BOT_WALL: 60,
    FailureClass.REGION: 24 * 3600,
    FailureClass.TRANSIENT: None,
    FailureClass.UNKNOWN: None,
}
"""A SERP scrape that met a bot wall takes all the other SERP scrapes with it: they share the wall."""
SERP_BOT_WALL_SECONDS = 600

_REGION_PHRASES = ("available in your location", "available in your region", "available in your country", "eligibility check failed")
_QUOTA_PHRASES = ("quota", "insufficient credit", "credits exhausted", "limit exceeded", "balance exhausted")
_BOT_PHRASES = ("captcha", "cloudflare", "verify you are human", "bot detection")

_RETRY_AFTER = re.compile(r"retry[- ]?after[:\s]+(\d{1,7})\s*(milliseconds?|ms|seconds?|secs?|s|minutes?|mins?|m|hours?|h)?", re.IGNORECASE)
_RESETS_IN = re.compile(r"resets?\s+in\s+(\d{1,4})\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?|days?)", re.IGNORECASE)
_RESETS_AT = re.compile(r"resets?\s+(?:at|on)\s+(\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?z?)", re.IGNORECASE)
_MONTHLY = ("monthly", "per month", "this month")
_UNIT_MS = {
    "ms": 1,
    "millisecond": 1,
    "s": 1000,
    "sec": 1000,
    "second": 1000,
    "m": 60_000,
    "min": 60_000,
    "minute": 60_000,
    "h": 3_600_000,
    "hr": 3_600_000,
    "hour": 3_600_000,
    "d": 86_400_000,
    "day": 86_400_000,
}


def delay_seconds(text: str) -> float | None:
    """How long the body of a refusal says to wait, in seconds; ``None`` when it does not say.

    Reads a ``Retry-After: 30`` style line, a "resets in 2 hours" line or a "resets at 2026-01-01T00:00:00Z"
    timestamp. Clamped to 5 s - 7 days: a body that says "retry after 0" is not a licence to hammer,
    and one that says a month is a month, not forever.
    """
    lower = text.lower()
    for pattern in (_RETRY_AFTER, _RESETS_IN):
        match = pattern.search(lower)
        if match:
            unit = (match.group(2) or "s").lower()
            scale = next((ms for prefix, ms in _UNIT_MS.items() if unit.startswith(prefix)), 1000)
            return min(7 * 86_400, max(5, int(match.group(1)) * scale / 1000))
    match = _RESETS_AT.search(lower)
    if match:
        stamp = match.group(1).replace(" ", "T")
        if not stamp.endswith(("Z", "z")):
            stamp += "Z"
        try:
            until = datetime.fromisoformat(stamp.replace("z", "Z").replace("Z", "+00:00")).timestamp()
        except ValueError:
            until = 0
        if until:
            return min(7 * 86_400, max(5, until - datetime.now(timezone.utc).timestamp()))
    if any(phrase in lower for phrase in _MONTHLY):
        return 86_400.0
    return None


def classify(status: int, text: str) -> FailureClass:
    """What kind of refusal a ``status`` with body ``text`` is.

    The body is read first: a 200 with a captcha page in it is a bot wall, and a 402 that says "quota"
    is a quota, whatever else the number would suggest. The number is read only when the body is silent.
    """
    lower = text.lower()
    if any(phrase in lower for phrase in _REGION_PHRASES):
        return FailureClass.REGION
    if status == 402 or any(phrase in lower for phrase in _QUOTA_PHRASES):
        return FailureClass.QUOTA
    if any(phrase in lower for phrase in _BOT_PHRASES):
        return FailureClass.BOT_WALL
    if status in (401, 403):
        return FailureClass.AUTH
    if status == 429 or status >= 500:
        return FailureClass.TRANSIENT
    return FailureClass.UNKNOWN


def cooldown_seconds(status: int, text: str, *, serp: bool = False) -> tuple[FailureClass, float | None]:
    """``(class, seconds to wait)`` for one refusal.

    The body's own word on how long comes first; then the class's; a SERP scrape that met a bot wall
    stays away ten times longer than one that merely tripped a rate limit, because the wall is the
    engine having recognised the scrape, and it does not forget in a minute.
    """
    kind = classify(status, text)
    if kind is FailureClass.UNKNOWN:
        return kind, None
    seconds = delay_seconds(text)
    if seconds is not None:
        return kind, seconds
    if kind is FailureClass.BOT_WALL and serp:
        return kind, float(SERP_BOT_WALL_SECONDS)
    return kind, COOLDOWN_SECONDS[kind]
