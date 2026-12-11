"""Read a station's answer into windows — strictly, and without inventing numbers.

A quota answer is read by path. Two rules make that safe to do on an endpoint
nobody here has seen:

- a path that does not exist yields ``None``; it never yields ``0``. The
  difference is the whole answer for an operator: "this station does not say"
  and "this account has nothing left" are different facts.
- a station that reports two of ``used``/``total``/``remaining`` gets the third
  computed; one that reports a single number is read as that number, with no
  ceiling implied.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from hoshimi.core.quota_profiles.profiles import Path, WindowSpec


def at(value: Any, path: Path | None) -> Any:
    """The value at ``path`` in ``value``: object keys, and ``int`` indices into lists."""
    if path is None:
        return None
    for key in path:
        if isinstance(key, int):
            if not isinstance(value, list) or not -len(value) <= key < len(value):
                return None
            value = value[key]
        else:
            if not isinstance(value, dict):
                return None
            value = value.get(key)
        if value is None:
            return None
    return value


def number(value: Any) -> float | None:
    """A JSON number, or a numeric string; anything else is ``None`` rather than a guess."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", ""))
        except ValueError:
            return None
    return None


def iso_time(value: Any) -> str:
    """An ISO 8601 string, or an epoch timestamp in seconds or milliseconds, as ISO 8601."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    seconds = float(value)
    if seconds <= 0:
        return ""
    if seconds >= 1_000_000_000_000:  # milliseconds
        seconds /= 1000.0
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


def text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def window(body: Any, spec: WindowSpec, name: str = "") -> dict[str, Any] | None:
    """One window read from ``body``; ``None`` when it says nothing this spec can read."""
    used, total, remaining = number(at(body, spec.used)), number(at(body, spec.total)), number(at(body, spec.remaining))
    if remaining is None and used is not None and total is not None:
        remaining = max(0.0, total - used)
    if used is None and total is not None and remaining is not None:
        used = max(0.0, total - remaining)
    if total is None and used is not None and remaining is not None:
        total = used + remaining
    if used is None and total is None and remaining is None:
        return None
    return {
        "name": name or spec.name,
        "used": used,
        "total": total,
        "remaining": remaining,
        "unit": spec.unit,
        "resets_at": iso_time(at(body, spec.resets_at)),
    }


def windows(body: Any, spec: WindowSpec) -> list[dict[str, Any]]:
    """Every window ``spec`` can read: one per collection item, or a single one."""
    if spec.collection is None:
        found = window(body, spec)
        return [found] if found else []
    items = at(body, spec.collection)
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        name = text(at(item, spec.name_key)) or f"{spec.name} {index + 1}"
        found = window(item, spec, name)
        if found:
            out.append(found)
    return out


# What stations call the number that is left, in the order a reader should try
# them: a field that is unmistakably a balance before one that could be anything.
_BALANCE_FIELDS: tuple[tuple[str, str | None, str], ...] = (
    ("total_balance", None, "credit"),
    ("balance", "totalBalance", "credit"),
    ("credit_balance", None, "credit"),
    ("quota", None, "credit"),
    ("remaining", "total", "credit"),
    ("total_credits", None, "credit"),
)


def guess_windows(body: Any) -> list[dict[str, Any]]:
    """Read an answer that has no profile, by the field names stations agree on.

    Used for an endpoint the operator configured by hand and for one that
    probing found: there is no spec to say which path holds what, so this reads
    the common names and nothing else. A body without one of them yields no
    window at all rather than a number from an unrecognised field.
    """
    if not isinstance(body, dict):
        return []
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    for remaining_key, total_key, unit in _BALANCE_FIELDS:
        remaining = number(data.get(remaining_key))
        if remaining is None:
            continue
        total = number(data.get(total_key)) if total_key else None
        used = number(data.get("used_quota") or data.get("total_usage") or data.get("used"))
        return [{
            "name": "balance",
            "used": used,
            "total": total,
            "remaining": remaining,
            "unit": unit,
            "resets_at": iso_time(data.get("reset_time") or data.get("resets_at")),
        }]
    return []
