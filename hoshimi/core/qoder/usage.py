"""Qoder's usage envelope and QwenWork's account-context, parsed as the plugin
does (``packages/qoder/index.mjs``: ``parseUsage``, ``spentOf``, ``freePlan``,
``packageTitle``, ``parseAccountContext``).

Returns plain dicts shaped like magpie's usage hook:
``{"plan", "until", "windows": [...], "balance", "error"}``; the provider
turns them into :class:`~hoshimi.core.providers.base.BalanceOutcome`.
"""

from __future__ import annotations

import datetime as _dt
import math
import re
from typing import Any

SPENT_IN_TURN = frozenset({"Credits", "Add-on credits", "Shared credits"})
FREE_PLAN = "personal_standard"
RFC3339 = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)$", re.IGNORECASE)


def gfmt(n: float) -> str:
    """A number as Go's ``%g`` writes it (as magpie's ``gfmt``)."""
    if n == 0:
        return "0"
    s = f"{n:.6g}"
    if "e" in s:
        mantissa, exp = s.split("e")
        e = int(exp)
        if e < -4 or e >= 6:
            return f"{mantissa}e{'+' if e >= 0 else '-'}{abs(e):02d}"
    return s


def _when(v: Any) -> str:
    """A time Qoder gives (RFC 3339 or epoch s/ms), as an ISO string."""
    if isinstance(v, str) and RFC3339.match(v):
        try:
            return _dt.datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        except ValueError:
            pass
    try:
        n = float(v)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(n) or n <= 0:
        return ""
    ms = int(n * 1000) if n < 1e12 else int(n)
    return _dt.datetime.fromtimestamp(ms / 1000, tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _field(obj: dict[str, Any], a: str, b: str) -> Any:
    return obj.get(a) if obj.get(a) is not None else obj.get(b)


def spent_of(env: Any) -> str:
    """Credits the account has used of what it has (``"800 / 800 credits"``)
    when the pools spent in turn have none left, else ``""``."""
    if not isinstance(env, dict) or env.get("displayMode") != "qoder":
        return ""
    u = env.get("qoderUsage")
    if not isinstance(u, dict):
        return ""
    used_total = 0.0
    total = 0.0
    pools = 0
    for a, b in (("userQuota", "user_quota"), ("addOnQuota", "add_on_quota"), ("orgResourcePackage", "org_resource_package")):
        p = u.get(a) if u.get(a) is not None else u.get(b)
        if not isinstance(p, dict):
            continue
        t = p.get("total")
        if t is None:
            t = p.get("cap")
        if not isinstance(t, (int, float)) or isinstance(t, bool) or not math.isfinite(t) or t < 0:
            continue
        if isinstance(p.get("used"), (int, float)) and not isinstance(p.get("used"), bool):
            n = float(p["used"])
        elif isinstance(p.get("remaining"), (int, float)) and not isinstance(p.get("remaining"), bool):
            n = float(t) - float(p["remaining"])
        else:
            n = float("nan")
        if t > 0 and not math.isfinite(n):
            return ""
        pools += 1
        total += float(t)
        used_total += min(max(n, 0.0), float(t)) if t > 0 else 0.0
    if not pools or used_total < total:
        return ""
    return f"{gfmt(used_total)} / {gfmt(total)} credits"


def free_plan(env: Any) -> bool:
    if not isinstance(env, dict) or env.get("displayMode") != "qoder":
        return False
    u = env.get("qoderUsage")
    if not isinstance(u, dict):
        return False
    return _field(u, "userType", "user_type") == FREE_PLAN


def package_title(b: dict[str, Any]) -> str:
    labels = b.get("displayLabels")
    if not isinstance(labels, list):
        labels = b.get("display_labels")
    if not isinstance(labels, list):
        return ""
    label = next((x for x in labels if isinstance(x, dict) and isinstance(x.get("dimension"), str) and x["dimension"].strip().lower() == "title"), None)
    if not label:
        return ""
    i18n = label.get("valueI18n")
    if not isinstance(i18n, dict):
        i18n = label.get("value_i18n")
    if not isinstance(i18n, dict) or isinstance(i18n, list):
        return ""
    names = [(str(k).strip().replace("_", "-").lower(), str(v).strip()) for k, v in i18n.items() if isinstance(v, str) and v.strip()]
    for k, v in names:
        if k == "en-us":
            return v
    for k, v in names:
        if k == "en" or k.startswith("en-"):
            return v
    return names[0][1] if names else ""


def parse_usage(env: Any, enterprise_quota: Any = None) -> dict[str, Any]:
    """The plan and each pool of credits the envelope tells."""
    if not isinstance(env, dict):
        return {"error": "Qoder: missing quota data"}
    enterprise = env.get("displayMode") == "enterprise"
    u = enterprise_quota if enterprise else env.get("qoderUsage")
    if not isinstance(u, dict) or (not enterprise and env.get("displayMode") != "qoder"):
        return {"plan": "Enterprise"} if enterprise else {"error": "Qoder: missing quota data"}
    out: dict[str, Any] = {"windows": []}
    plan = _field(u, "userType", "user_type")
    if enterprise:
        out["plan"] = "Enterprise"
    elif isinstance(plan, str):
        out["plan"] = "Free" if plan == FREE_PLAN else plan
    until = _when(_field(u, "expiresAt", "expires_at"))
    if until:
        out["until"] = until
    turn: list[dict[str, Any]] = []

    def add(b: Any, name: str) -> None:
        if not isinstance(b, dict):
            return
        total_raw = b.get("total") if b.get("total") is not None else b.get("cap")
        for v in (b.get("total"), b.get("cap"), b.get("used"), b.get("remaining")):
            if v is not None and not isinstance(v, (int, float)):
                return
        if b.get("name") is not None and not isinstance(b.get("name"), str):
            return
        if b.get("unit") is not None and not isinstance(b.get("unit"), str):
            return
        if total_raw is None or total_raw <= 0 or (b.get("used") is None and b.get("remaining") is None):
            return
        used = b.get("used") if b.get("used") is not None else total_raw - b["remaining"]
        if used < 0:
            return
        unit = b.get("unit") or "credits"
        w: dict[str, Any] = {
            "name": b.get("name") or name,
            "used": min(100.0, 100.0 * used / total_raw),
            "display": f"{gfmt(used)} / {gfmt(total_raw)} {unit}",
            "amount": used,
            "limit": total_raw,
            "unit": unit,
        }
        if name == "Credits" and until:
            w["resets_at"] = until
        if name == "Add-on credits" and used < total_raw:
            w["free"] = True
        out["windows"].append(w)
        if name in SPENT_IN_TURN:
            turn.append({"w": w, "used": min(used, total_raw), "total": total_raw, "unit": unit})

    add(_field(u, "userQuota", "user_quota"), "Credits")
    add(_field(u, "addOnQuota", "add_on_quota"), "Add-on credits")
    add(_field(u, "orgResourcePackage", "org_resource_package"), "Shared credits")
    if len(turn) > 1 and all(p["unit"] == turn[0]["unit"] for p in turn):
        used = sum(p["used"] for p in turn)
        total = sum(p["total"] for p in turn)
        for p in turn:
            p["w"]["aside"] = True
        unit = turn[0]["unit"]
        summary: dict[str, Any] = {
            "name": "Total credits",
            "used": min(100.0, 100.0 * used / total),
            "display": f"{gfmt(used)} / {gfmt(total)} {unit}",
            "amount": used,
            "limit": total,
            "unit": unit,
        }
        if until and any(p["w"].get("resets_at") for p in turn):
            summary["resets_at"] = until
        out["windows"].insert(0, summary)
    if not enterprise and not out["windows"]:

        def zero(b: Any) -> bool:
            return isinstance(b, dict) and (b.get("total") if b.get("total") is not None else b.get("cap")) == 0

        pools = [_field(u, "userQuota", "user_quota"), _field(u, "addOnQuota", "add_on_quota"), _field(u, "orgResourcePackage", "org_resource_package")]
        if any(zero(b) for b in pools):
            out["windows"].append({"name": "Credits", "used": 100.0, "display": "0 credits left"})
    if enterprise and _field(u, "isQuotaExceeded", "is_quota_exceeded") is True and not any(not w.get("aside") and w.get("used") == 100 for w in out["windows"]):
        out["windows"].append({"name": "Usage limit", "used": 100.0, "display": "Quota exceeded"})
    dedicated = _field(u, "dedicatedResourcePackages", "dedicated_resource_packages")
    for b in dedicated if isinstance(dedicated, list) else []:
        if not isinstance(b, dict):
            continue
        n = len(out["windows"])
        add(b, "Dedicated credits")
        if n >= len(out["windows"]):
            continue
        w = out["windows"][n]
        name = package_title(b) or w["name"]
        k = 1
        while any(i != n and o.get("name") == (name if k == 1 else f"{name} {k}") for i, o in enumerate(out["windows"])):
            k += 1
        w["name"] = name if k == 1 else f"{name} {k}"
        w["aside"] = True
        lapses = _when(b.get("expiresAt") if b.get("expiresAt") is not None else b.get("expires_at"))
        left = w["limit"] - min(w["amount"], w["limit"])
        if lapses and left > 0:
            w["runs_out_at"] = lapses
            w["runs_out"] = left
    if enterprise and not out["windows"]:
        return {"plan": "Enterprise"}
    return out


# -- QwenWork's account-context -------------------------------------------------- #
def _unwrap(v: Any) -> dict[str, Any]:
    if isinstance(v, dict):
        data = v.get("data")
        if isinstance(data, dict) and not isinstance(data, list):
            return data
        return v
    return {}


POOLS = (("daily_credits", "daily"), ("monthly_credits", "monthly"), ("longterm_credits", "long-term"))


def _finite(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _num2(v: float) -> str:
    r = round(v * 100) / 100
    return str(int(r)) if r == int(r) else str(r)


def wallet_pools(w: Any) -> list[str]:
    d = _unwrap(w)
    out: list[str] = []
    for key, name in POOLS:
        p = d.get(key)
        if isinstance(p, dict):
            b = _finite(p.get("total_balance") if p.get("total_balance") is not None else p.get("totalBalance"))
            if b is not None and b > 0:
                out.append(f"{name} {_num2(b)}")
    return out


def next_lapse(w: Any, now_ms: int) -> dict[str, Any] | None:
    d = _unwrap(w)
    active = d.get("active_wallets") if d.get("active_wallets") is not None else d.get("activeWallets")
    lst = active.get("wallets") if isinstance(active, dict) else None
    if not isinstance(lst, list):
        return None
    at = 0.0
    left = 0.0
    for x in lst:
        if not isinstance(x, dict):
            continue
        b = _finite(x.get("balance"))
        if b is None or b <= 0:
            continue
        to = x.get("valid_to") if x.get("valid_to") is not None else x.get("validTo")
        if not isinstance(to, str) or not to.strip():
            return None
        try:
            t = _dt.datetime.fromisoformat(to.strip().replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            return None
        if t <= now_ms:
            continue
        if not at or t < at:
            at, left = t, b
        elif t == at:
            left += b
    return {"at": at, "left": left} if at else None


def parse_account_context(ctx: Any, wallets: Any = None, *, now_ms: int | None = None) -> dict[str, Any]:
    """QwenWork's plan/quota/wallets as the plugin's ``parseAccountContext``."""
    import time as _time

    now = int(_time.time() * 1000) if now_ms is None else now_ms
    data = _unwrap(ctx)
    q: dict[str, Any] | None = data["quota"] if isinstance(data.get("quota"), dict) else None
    out: dict[str, Any] = {}
    plan: dict[str, Any] = data["plan"] if isinstance(data.get("plan"), dict) else {}
    if plan.get("name"):
        out["plan"] = str(plan["name"])
    refresh = plan.get("next_refresh_date") or plan.get("next_due_date")
    if refresh:
        out["until"] = str(refresh)
    if q is not None:
        total = _finite(q.get("total"))
        remaining = _finite(q.get("remaining"))
        used = _finite(q.get("used"))
        if used is None and total is not None and remaining is not None:
            used = total - remaining
        if total is not None and total > 0 and used is not None and used >= 0:
            out["windows"] = [{"name": "Credits", "used": min(100.0, 100.0 * used / total), "display": f"{_num2(used)} / {_num2(total)} credits"}]
        if remaining is not None:
            pools = wallet_pools(wallets) if wallets is not None else []
            out["balance"] = f"{_num2(remaining)} credits" + (f" ({' · '.join(pools)})" if pools else "")
            exceeded = q.get("exceeded") is True or q.get("is_quota_exceeded") is True or q.get("isQuotaExceeded") is True or remaining <= 0
            if not out.get("windows") and exceeded:
                out["windows"] = [{"name": "Credits", "used": 100.0, "display": "no credits left"}]
            if not out.get("windows"):
                nxt = next_lapse(wallets, now) if wallets is not None else None
                w: dict[str, Any] = {"name": "Credits", "balance": remaining, "unit": "credits", "display": f"{_num2(remaining)} credits"}
                if nxt:
                    w["runs_out_at"] = _dt.datetime.fromtimestamp(nxt["at"] / 1000, tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                    w["runs_out"] = min(remaining, nxt["left"])
                out["windows"] = [w]
    if not out.get("windows") and out.get("balance") is None:
        out["error"] = "QwenWork: the account reports no credits"
    return out
