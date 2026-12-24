"""The Qoder model catalogue: live rows, static fallback, and the specs they make.

Aligned with magpie's plugin (``packages/qoder/index.mjs`` models section):

* the listing is read from ``{api}/algo/api/v2/model/list?Encode=1``,
  COSY-signed with the desktop app identity;
* entries are the ``app`` scene's, then any ``chat`` scene model the app no
  longer lists, after the model it followed there;
* on qoder.com (``enterprise_models``), enabled ``byok_enterprise`` entries
  with ``source == "organization"`` are appended, once per key;
* the public model id is the upstream **key** (``dfmodel``, ``qmodel_latest``);
* ``auto``/``default`` are dropped (they route inside Qoder);
* capabilities come from ``thinking_config`` and ``context_config`` /
  ``available_context_windows``; the context window is the largest offered;
* ``freeView`` marks a listing where every credit-priced model is off (a
  caller Qoder no longer takes for the account); the provider renews once;
* a service with no catalog (QwenWork enterprise flagship answers 503) falls
  back to the static list its site ships.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from hoshimi.core.catalog import ModelSpec
from hoshimi.core.paths import default_data_dir
from hoshimi.core.qoder.cosy import CosyCredentials, cosy_headers
from hoshimi.core.qoder.region import QoderSite

logger = logging.getLogger(__name__)

MAX_OUTPUT_TOKENS = 131072
DEFAULT_CONTEXT_WINDOW = 1_000_000
CACHE_TTL_SECONDS = 3600.0
FETCH_TIMEOUT_SECONDS = 30.0

EFFORT_ORDER: tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh", "max")
EFF5 = ["low", "medium", "high", "xhigh", "max"]
OFF_RUNG = "none"


# magpie MODELS: the list Qoder's client ships (static fallback before sign-in).
@dataclass(frozen=True)
class StaticModel:
    key: str
    name: str
    context: int = 180_000
    efforts: tuple[str, ...] = ()
    images: bool = True


STATIC_MODELS: tuple[StaticModel, ...] = (
    StaticModel("ultimate", "Ultimate", 1_000_000, tuple(EFF5)),
    StaticModel("fast", "Fast", 1_000_000),
    StaticModel("performance", "Performance", 1_000_000, tuple(EFF5)),
    StaticModel("efficient", "Efficient", 200_000),
    StaticModel("smodel", "Sonus", 180_000, tuple(EFF5)),
    StaticModel("cmodel", "Cantus", 180_000, tuple(EFF5)),
    StaticModel("qmodel_38max", "Qwen3.8-Max", 180_000, ("low", "medium", "xhigh")),
    StaticModel("qfmodel", "Qwen3.8-Flash", 180_000, ("low", "medium", "xhigh")),
    StaticModel("qmodel_latest", "Qwen4-Max", 1_000_000),
    StaticModel("qmodel", "Qwen3.7-Plus", 1_000_000),
    StaticModel("kmodel_latest", "Kimi-K3", 180_000, ("low", "high", "max")),
    StaticModel("kmodel", "Kimi-K2.8-Preview", 180_000, ("low", "high", "max")),
    StaticModel("gmodel", "GLM-5.3", 180_000, ("low", "high", "max")),
    StaticModel("gfmodel", "GLM-5.3-Flash", 1_000_000, ("high", "max")),
    StaticModel("dmodel", "DeepSeek-V4-Pro", 1_000_000, ("high", "max")),
    StaticModel("dfmodel", "DeepSeek-Flash", 1_000_000, ("low", "high", "max")),
    StaticModel("mmodel", "MiniMax-M3", 180_000),
)

STATIC_CN_MODELS: tuple[StaticModel, ...] = (
    *(m for m in STATIC_MODELS if m.key in ("ultimate", "performance", "efficient")),
    StaticModel("lite", "Lite"),
)

QWENWORK_MODELS: tuple[StaticModel, ...] = (
    StaticModel("flash", "标准", 131_072, images=False),
    StaticModel("pro", "高级", 131_072, images=False),
    StaticModel("qwen3.8-max-preview", "Qwen3.8-Max", 131_072, images=False),
)

QWENWORK_INTL_MODELS: tuple[StaticModel, ...] = (
    StaticModel("qwork-auto", "Standard｜Qwen3.8-Flash", 180_000, images=True),
    StaticModel("qwork-advanced", "Pro", 180_000, images=True),
    StaticModel("qwork-ultimate", "Flagship", 180_000, images=True),
)

QWORK_FALLBACK_LISTING: tuple[dict[str, Any], ...] = (
    {"key": "flash", "display_name": "标准", "is_vl": False, "is_reasoning": False, "max_input_tokens": 131072},
    {"key": "pro", "display_name": "高级", "is_vl": False, "is_reasoning": False, "max_input_tokens": 131072},
    {"key": "qwen3.8-max-preview", "display_name": "Qwen3.8-Max", "is_vl": False, "is_reasoning": False, "max_input_tokens": 131072},
)

LINGMA_MODELS: tuple[dict[str, Any], ...] = (
    {"key": "qmodel_latest", "display_name": "Qwen3.7-Max", "format": "dashscope", "source": "system", "max_input_tokens": 180_000},
    {"key": "dashscope_qmodel", "display_name": "Qwen3.7-Plus", "format": "dashscope", "source": "system", "max_input_tokens": 180_000},
    {"key": "q36fmodel", "display_name": "Qwen3.6-Flash", "format": "dashscope", "source": "system", "max_input_tokens": 180_000},
)

EFFORT_PATCH: dict[str, Any] = {"reasoning_effort": "$effort"}
OFF_RUNG_ID = OFF_RUNG


def static_models_for(site: QoderSite) -> tuple[StaticModel, ...]:
    if site.id == "qwenwork-intl":
        return QWENWORK_INTL_MODELS
    if site.id.startswith("qwenwork"):
        return QWENWORK_MODELS
    if site.id in ("qodercli-cn", "qoder-team"):
        return STATIC_CN_MODELS
    return STATIC_MODELS


def _static_to_row(m: StaticModel) -> dict[str, Any]:
    return {"key": m.key, "display_name": m.name, "is_vl": m.images, "is_reasoning": bool(m.efforts), "max_input_tokens": m.context}


@dataclass
class ModelEntry:
    """One normalized catalogue row; ``raw`` is the listing entry."""

    key: str
    name: str
    source: str = "system"
    images: bool = False
    context: int = 0
    windows: list[int] = field(default_factory=list)
    default_window: int = 0
    thinks: bool = False
    always_thinks: bool = False
    efforts: list[str] = field(default_factory=list)
    default_effort: str = ""
    free: bool = False
    rate: float = 0.0
    rate_was: float = 0.0
    config: dict[str, Any] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.key


def _num(v: Any) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else 0.0


def windows_of(raw: dict[str, Any]) -> tuple[list[int], int]:
    windows: list[int] = []
    default = 0
    cc = raw.get("context_config")
    if not isinstance(cc, dict):
        cc = raw.get("contextConfig")
    if isinstance(cc, dict):
        for entry in cc.values():
            if not isinstance(entry, dict):
                continue
            count = entry.get("token_count")
            if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
                continue
            if count not in windows:
                windows.append(count)
            if entry.get("is_default") in (True, 1, "1"):
                default = count
    if not windows:
        listed = raw.get("available_context_windows")
        if not isinstance(listed, list):
            listed = raw.get("availableContextWindows")
        if isinstance(listed, list):
            for v in listed:
                if isinstance(v, int) and not isinstance(v, bool) and v > 0 and v not in windows:
                    windows.append(v)
        d = raw.get("default_context_window")
        if d is None:
            d = raw.get("defaultContextWindow")
        if isinstance(d, int) and not isinstance(d, bool) and d in windows:
            default = d
    windows.sort()
    return windows, (default if default in windows else 0)


def free_of(raw: dict[str, Any], site: QoderSite) -> bool:
    by_price = site.free_pricing
    price = raw.get("price_factor", raw.get("priceFactor"))
    if by_price and isinstance(price, (int, float)) and not isinstance(price, bool):
        if price != 0:
            return False
        p = raw.get("promotion") or raw.get("prommotion") or {}
        before = p.get("before_promotion_price_factor", p.get("beforePromotionPriceFactor"))
        return not (p.get("active") is True and isinstance(before, (int, float)) and before > 0)
    return (raw.get("is_free") if raw.get("is_free") is not None else raw.get("isFree")) is True


_BADGE = re.compile(r"【\s*(\d+(?:\.\d+)?)\s*[x×]\s*】|\[\s*(\d+(?:\.\d+)?)\s*[x×]\s*\]", re.IGNORECASE)


def enterprise_rate(description: Any) -> float | None:
    if not isinstance(description, str):
        return None
    rate: float | None = None
    for match in _BADGE.finditer(description):
        n = float(match.group(1) or match.group(2))
        if rate is not None and n != rate:
            return None
        rate = n
    return rate


def rate_of(raw: dict[str, Any], enterprise: bool) -> tuple[float, float]:
    p = raw.get("promotion") or raw.get("prommotion") or {}
    before = p.get("before_promotion_price_factor", p.get("beforePromotionPriceFactor"))
    discount = _num(p.get("discount_factor")) or _num(p.get("discountFactor"))
    discounted = p.get("active") is True and isinstance(before, (int, float)) and before > 0
    price = raw.get("price_factor", raw.get("priceFactor"))
    if enterprise and price is None:
        price = before * discount if discounted and 0 < discount < 1 else enterprise_rate(raw.get("description"))
    if not isinstance(price, (int, float)) or isinstance(price, bool):
        return 0.0, 0.0
    rate = max(float(price), 0.0)
    rate_was = max(_num(raw.get("original_price_factor")), _num(raw.get("originalPriceFactor")))
    if discounted:
        rate_was = float(before)
        if rate == 0:
            rate = float(before) * discount
    if rate_was <= rate:
        rate_was = 0.0
    return rate, rate_was


def model_info(raw: dict[str, Any], site: QoderSite) -> ModelEntry:
    windows, default_window = windows_of(raw)
    enterprise = site.enterprise_models and raw.get("source") == "organization"
    thinks = bool(raw.get("is_reasoning"))
    always = False
    efforts: list[str] = []
    default_effort = ""
    tc = raw.get("thinking_config")
    if isinstance(tc, dict):
        enabled = tc.get("enabled")
        thinks = enabled is not None
        always = thinks and tc.get("disabled") is None
        efforts = []
        if thinks and isinstance(enabled, dict):
            for name, e in (enabled.get("efforts") or {}).items():
                efforts.append(name)
                if isinstance(e, dict) and e.get("is_default"):
                    default_effort = name
            efforts.sort(key=lambda s: (EFFORT_ORDER.index(s) if s in EFFORT_ORDER else len(EFFORT_ORDER), s))
    max_input = raw.get("max_input_tokens")
    context = windows[-1] if windows else (max_input if isinstance(max_input, int) and not isinstance(max_input, bool) and max_input > 0 else 0)
    rate, rate_was = rate_of(raw, enterprise)
    return ModelEntry(
        key=str(raw.get("key") or ""),
        name=str(raw.get("display_name") or raw.get("key") or ""),
        source=str(raw.get("source") or ""),
        images=bool(raw.get("is_vl")),
        context=context,
        windows=windows,
        default_window=default_window,
        thinks=thinks,
        always_thinks=always,
        efforts=efforts,
        default_effort=default_effort,
        free=not enterprise and free_of(raw, site),
        rate=rate,
        rate_was=rate_was,
        config=dict(raw),
    )


def scene_models(listing: dict[str, Any]) -> list[dict[str, Any]]:
    app_raw = listing.get("app")
    chat_raw = listing.get("chat")
    app: list[Any] = app_raw if isinstance(app_raw, list) else []
    chat: list[Any] = chat_raw if isinstance(chat_raw, list) else []
    out: list[dict[str, Any]] = [x for x in app if isinstance(x, dict)]
    after = -1
    for m in chat:
        if not isinstance(m, dict):
            continue
        idx = next((i for i, x in enumerate(out) if isinstance(x, dict) and x.get("key") == m.get("key")), -1)
        if idx >= 0:
            after = idx
            continue
        after += 1
        out.insert(after, m)
    return out


def catalog_entries(listing: dict[str, Any], site: QoderSite) -> list[dict[str, Any]]:
    if site.model_scene:
        rows = listing.get(site.model_scene)
        return list(rows) if isinstance(rows, list) else []
    out = scene_models(listing)
    if site.enterprise_models:
        if not any(isinstance(listing.get(k), list) for k in ("app", "chat", "byok_enterprise", "byok_teams")):
            raise ValueError(f"{site.name} models: no model list in the response")
        extra = listing.get("byok_enterprise")
        if isinstance(extra, list):
            out = out + [m for m in extra if isinstance(m, dict) and m.get("source") == "organization"]
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for m in out:
        if not isinstance(m, dict):
            continue
        key = m.get("key")
        if not isinstance(key, str) or not key or key.strip() != key or key in seen:
            continue
        seen.add(key)
        result.append(m)
    return result


def free_view(entries: list[dict[str, Any]], site: QoderSite) -> bool:
    off = False
    for m in entries:
        if not isinstance(m, dict):
            continue
        key = str(m.get("key") or "").strip()
        if key in ("", "auto", "default") or free_of(m, site):
            continue
        if m.get("enable"):
            return False
        off = True
    return off


def fetch_listing(client: httpx.Client, site: QoderSite, credentials: CosyCredentials) -> dict[str, Any]:
    url = site.models_url
    headers = cosy_headers(url, credentials, "", site)
    try:
        response = client.get(url, headers=headers, timeout=FETCH_TIMEOUT_SECONDS)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"{site.name} models: {exc}") from exc
    text = response.text
    if response.status_code != 200:
        if response.status_code == 503 and site.fallback_models:
            return {"qwork": list(site.fallback_models), "app": list(site.fallback_models)}
        raise RuntimeError(f"{site.name} models: HTTP {response.status_code}: {text[:512]}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"{site.name} models: invalid JSON") from exc
    if not isinstance(payload, dict):
        raise TypeError(f"{site.name} models: invalid response")
    return payload


def entries_from_listing(listing: dict[str, Any], site: QoderSite) -> tuple[list[ModelEntry], bool, set[str], bool]:
    """(entries, free_view, off_keys, renew_missing) from a listing payload."""
    rows = catalog_entries(listing, site)
    rows = [m for m in rows if str(m.get("key") or "").strip() not in ("", "auto", "default")]
    personal = [m for m in rows if not site.enterprise_models or m.get("source") != "organization"]
    selected = [m for m in rows if site.list_all_models or m.get("enable")]
    entries = [model_info(m, site) for m in selected]
    if site.lingma:
        entries = [model_info(m, site) for m in LINGMA_MODELS]
    off = {str(m.get("key")) for m in personal if not m.get("enable")}
    renew_missing = (not site.enterprise_models) or (len(personal) > 0 and len(personal) == len(rows))
    fv = False if site.model_scene else free_view(personal, site)
    return entries, fv, off, renew_missing


def spec_for(entry: ModelEntry, provider_id: str) -> ModelSpec:
    """The gateway's capability row for one catalogue entry.

    The menu includes ``none`` when the model can disable thinking; the
    effort field on the wire is ``reasoning_effort`` (which the provider's
    envelope sends as ``parameters.reasoning_effort``)."""
    menu = list(entry.efforts)
    can_off = bool(menu) and not entry.always_thinks
    if can_off and OFF_RUNG not in menu:
        menu.append(OFF_RUNG)
    off_id = OFF_RUNG if can_off else None
    efforts = tuple(menu) if menu else ()
    return ModelSpec(
        id=entry.key,
        provider=provider_id,
        name=entry.name,
        wire="chat",
        vision=entry.images,
        # magpie's runtimeModel: reasoning is the model's own effort menu
        reasoning=bool(efforts),
        context_window=entry.context or DEFAULT_CONTEXT_WINDOW,
        max_output=MAX_OUTPUT_TOKENS,
        can_disable_thinking=can_off,
        free=entry.free,
        efforts=efforts,
        effort_default=(entry.default_effort if entry.default_effort in efforts else (efforts[0] if efforts else None)),
        effort_off_id=off_id,
        effort_patch=EFFORT_PATCH if efforts else None,
    )


def cache_path(site: QoderSite) -> Path:
    return default_data_dir() / f"{site.id}-models.json"


class ModelCatalog:
    """The entries a lane advertises, with a one-hour disk cache."""

    def __init__(self, site: QoderSite, *, path: Path | None = None) -> None:
        self.site = site
        self.path = path or cache_path(site)
        self._lock = threading.Lock()
        self._entries: dict[str, ModelEntry] = {}
        self._updated_at = 0.0
        self._loaded = False
        self.free_view = False
        self.off: set[str] = set()
        self.renew_missing = True
        self.fetched = False

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        configs = raw.get("configs")
        updated = raw.get("updatedAt")
        if not isinstance(configs, dict) or not isinstance(updated, (int, float)):
            return
        entries: dict[str, ModelEntry] = {}
        for key, row in configs.items():
            if not isinstance(row, dict):
                continue
            stored_key = row.get("key")
            if isinstance(stored_key, str) and stored_key and stored_key != key:
                # an older cache keyed by display name: the ids are keys now
                continue
            entry = model_info({**row, "key": key, "enable": True}, self.site)
            entries[key] = entry
        if entries:
            self._entries = entries
            self._updated_at = float(updated)
            self.off = set(raw.get("off") or [])
            self.renew_missing = bool(raw.get("renewMissing", True))

    def _save(self) -> None:
        payload = {
            "updatedAt": self._updated_at,
            "configs": {e.key: e.config for e in self._entries.values()},
            "off": sorted(self.off),
            "renewMissing": self.renew_missing,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def stale(self, now: float | None = None) -> bool:
        with self._lock:
            self._load()
            stamp = time.time() if now is None else now
            return not self._entries or stamp - self._updated_at > CACHE_TTL_SECONDS

    def entries(self) -> dict[str, ModelEntry]:
        with self._lock:
            self._load()
            if self._entries:
                return dict(self._entries)
        return {m.key: model_info(_static_to_row(m), self.site) for m in static_models_for(self.site)}

    def ids(self) -> list[str]:
        return list(self.entries())

    def entry_for(self, key: str) -> ModelEntry | None:
        entries = self.entries()
        if key in entries:
            return entries[key]
        for entry in entries.values():
            if entry.name == key:
                return entry
        return None

    def config_for(self, key: str) -> dict[str, Any] | None:
        entry = self.entry_for(key)
        return dict(entry.config) if entry else None

    def remember(self, entries: list[ModelEntry], *, free_view: bool, off: set[str], renew_missing: bool) -> None:
        with self._lock:
            self._loaded = True
            self._entries = {e.key: e for e in entries}
            self._updated_at = time.time()
            self.off = set(off)
            self.renew_missing = renew_missing
            self.free_view = free_view
            self.fetched = True
            self._save()

    def refresh(self, client: httpx.Client, credentials: CosyCredentials) -> bool:
        """Fetch the live catalogue; keeps the last good list on failure."""
        try:
            listing = fetch_listing(client, self.site, credentials)
            entries, fv, off, renew_missing = entries_from_listing(listing, self.site)
        except (RuntimeError, TypeError, ValueError) as exc:
            logger.debug("qoder: model list unavailable (%s)", exc)
            return False
        if not entries:
            return False
        self.remember(entries, free_view=fv, off=off, renew_missing=renew_missing)
        return True
