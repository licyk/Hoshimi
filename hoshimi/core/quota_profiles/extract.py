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

from hoshimi.core.quota_profiles.profiles import Path, WindowKind, WindowSpec


def at(value: Any, path: Path | None) -> Any:
    """The value at ``path`` in ``value``: object keys, and ``int`` indices into lists.

    ``path`` may instead be a *tuple of alternative paths* — every element a
    tuple — tried in order: the first that holds a value wins. That is how a
    station that moved a number from one field to another is read without a
    second profile: Zhipu names what is left ``availableBalance`` and used to
    name it ``balance``.
    """
    if path is None:
        return None
    if path and all(isinstance(step, tuple) for step in path):
        return next((found for found in (at(value, candidate) for candidate in path) if found is not None), None)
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
    if spec.only_when is not None:
        allowed = number(at(body, spec.only_when[0]))
        if allowed is None or int(allowed) not in spec.only_when[1]:
            return None
    used, total, remaining = number(at(body, spec.used)), number(at(body, spec.total)), number(at(body, spec.remaining))
    if remaining is None and used is not None and total is not None:
        remaining = max(0.0, total - used)
    if used is None and total is not None and remaining is not None:
        used = max(0.0, total - remaining)
    if total is None and used is not None and remaining is not None:
        total = used + remaining
    percent = None
    if spec.percent_used is not None:
        # A window this spec reads as a percentage is a window even when the
        # percentage is unreadable (a string, null): the station listed it, so
        # the operator is shown it at 0% rather than wondering where it went.
        percent = min(100.0, max(0.0, number(at(body, spec.percent_used)) or 0.0))
    elif spec.percent_remaining is not None:
        left = number(at(body, spec.percent_remaining))
        if left is not None:
            percent = min(100.0, max(0.0, 100.0 - left))
        elif used is None and total is None and remaining is None:
            # The bucket is there but says no percentage: it is a window at
            # nothing read, which the reference implementation shows as 0 used
            # rather than dropping.
            percent = 0.0
    if used is None and total is None and remaining is None and percent is None:
        return None
    return {
        "name": name or spec.name,
        "used": used,
        "total": total,
        "remaining": remaining,
        "unit": spec.unit,
        "resets_at": iso_time(at(body, spec.resets_at)),
        "percent_used": percent,
    }


def _items(body: Any, spec: WindowSpec) -> list[Any]:
    """The collection items that are windows at all: the right type, when the station labels them."""
    items = at(body, spec.collection)
    if not isinstance(items, list):
        return []
    if spec.item_where is not None:
        field, wanted = spec.item_where
        items = [item for item in items if at(item, field) == wanted]
    if spec.type_key is None:
        return list(items)
    wanted = {value.lower() for value in spec.type_values}
    return [item for item in items if str(at(item, spec.type_key) or "").lower() in wanted]


def _by_unit(items: list[Any], spec: WindowSpec) -> tuple[list[tuple[Any, WindowKind]], list[Any]]:
    """Split collection items into those ``unit`` names outright and the rest, in arrival order."""
    kinds = dict(spec.unit_kinds)
    named: list[tuple[Any, WindowKind]] = []
    unnamed: list[Any] = []
    for item in items:
        raw = at(item, spec.unit_key) if spec.unit_key is not None else None
        kind = kinds.get(int(raw)) if isinstance(raw, (int, float)) and not isinstance(raw, bool) and float(raw).is_integer() else None
        if kind is None:
            unnamed.append(item)
        else:
            named.append((item, kind))
    return named, unnamed


def _classify(items: list[Any], spec: WindowSpec) -> list[tuple[Any, WindowKind]]:
    """Name each collection item's window, the way the reference implementation learned to.

    ``unit`` decides first, because near the week's end the weekly bucket resets
    *before* the five-hour one and any ordering by reset time would swap them.
    What ``unit`` does not name goes to the slots still empty, in reset-time
    order — an item with no reset time at all is a five-hour bucket at 0% and
    goes first. At most one item takes each slot.
    """
    named, unnamed = _by_unit(items, spec)
    slots: dict[WindowKind, Any] = {}
    duplicates: list[Any] = []
    for item, kind in named:
        if kind in slots:
            duplicates.append(item)
        else:
            slots[kind] = item
    order: list[WindowKind] = list(dict(spec.unit_kinds).values()) or ["five_hour", "weekly"]
    rest = sorted(
        unnamed + duplicates,
        key=lambda item: (
            # A bucket with no reset time is a five-hour bucket at 0%: it goes
            # to the first slot, before anything that does reset.
            0 if at(item, spec.resets_at) is None else 1,
            number(at(item, spec.resets_at)) or 0.0,
        ),
    )
    for item in rest:
        empty = next((kind for kind in order if kind not in slots), None)
        if empty is None:
            break
        slots[empty] = item
    return [(slots[kind], kind) for kind in order if kind in slots]


WINDOW_NAMES: dict[WindowKind, str] = {"five_hour": "5h", "weekly": "weekly"}


def windows(body: Any, spec: WindowSpec) -> list[dict[str, Any]]:
    """Every window ``spec`` can read: one per collection item, or a single one."""
    if spec.collection is None:
        found = window(body, spec)
        return [found] if found else []
    items = _items(body, spec)
    if not items:
        return []
    out: list[dict[str, Any]] = []
    if spec.unit_key is not None:
        # A station that labels its windows by ``unit`` reports percentages, and
        # sells exactly the two a subscription has; the order is the order they
        # run out in, whatever order the station listed them.
        for item, kind in _classify(items, spec):
            found = window(item, spec, WINDOW_NAMES.get(kind, spec.name))
            if found:
                out.append(found)
        return out
    for index, item in enumerate(items):
        if spec.window_count and len(out) >= spec.window_count:
            break
        # A spec that already says which item it wants (by type, or by one
        # field's value) has named the window; only a station that lists
        # several unnamed windows needs the running number.
        name = text(at(item, spec.name_key)) or (spec.name if spec.item_where is not None or spec.type_key is not None else f"{spec.name} {index + 1}")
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
        return [
            {
                "name": "balance",
                "used": used,
                "total": total,
                "remaining": remaining,
                "unit": unit,
                "resets_at": iso_time(data.get("reset_time") or data.get("resets_at")),
            }
        ]
    return []
