"""What a model *is*, according to models.dev — and, per station, what it will hold.

A station's own listing names ids and nothing else, so a lane with no vetted
capability table reports every model as inert: not vision, not reasoning. This
module fills that in from models.dev, which pi-free also does
(``lib/model-metadata.ts``) and which is worth porting — but only half of it.

**What is taken:** whether the model reasons, and whether it takes images.
Those are properties of the *model*. `glm-5v-turbo` takes an image whether
LobsterAI proxies it or SambaNova does.

**What is taken, per station:** the context window and the output ceiling —
but only from the catalogue entry whose ``api`` names *this station's own
host*. That host match is the whole safety property, and it is what separates
this from the flat-id lookup the two facts above use. models.dev indexes by a
flat id across hundreds of providers, so the same id answers with whatever
limits one particular reseller publishes: `deepseek-v4-flash` comes back as a
1M-context model because that is Sensenova's number and `qwen3.7-max` as 1M
because that is Alibaba's token plan. A station whose host the catalogue does
not name therefore still gets no limit at all, rather than somebody else's
number presented as fact.

Where a station does publish its own limits, those outrank this: a listing
that states a capacity is the station speaking for itself, and models.dev is
not a better source than that. Where several catalogue entries at one host
answer for one id, the smaller limit wins — one set too small only compacts
early, one set too large overflows at the wire.

**What is still not taken:** the thinking menu. A menu is a claim about what
the wire accepts, and every menu Hoshimi ships was verified against that
station's own behaviour (C17–C19). models.dev cannot verify anything about the
station in front of us.

**Nothing here can cost a turn.** The bundled snapshot answers immediately and
offline; the live catalogue is fetched by a daemon thread and only ever improves
the *next* lookup. A request path never waits on this module, and a network
failure is invisible by design.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from hoshimi.core.catalog import ModelSpec
from hoshimi.core.net.client import NetworkClient, operation
from hoshimi.core.net.policy import NetworkPolicy

logger = logging.getLogger(__name__)

MODELS_DEV_URL = "https://models.dev/api.json"
"""The same catalogue pi-free reads (`constants.ts`)."""

FETCH_TIMEOUT = 8.0
CACHE_TTL = 300.0
"""pi-free refreshes on the same five-minute window."""

PLAUSIBLE_CONTEXT_WINDOW = range(1_024, 20_000_001)
"""A context window outside this range is not one: a catalogue's stray `0` or
its `10**12` is read as unstated rather than believed."""

SNAPSHOT: dict[str, tuple[bool, bool]] = {
    # Bundled so an install with no egress still gets real facts. Generated from
    # the catalogue on 2026-10-13; ids Hoshimi serves that have no capability
    # table of their own. The value is (reasoning, vision).
    "deepseek-v4-flash": (True, False),
    "deepseek-v4-pro": (True, False),
    "MiniMax-M3": (True, True),
    "MiniMax-M2.7": (True, False),
    "qwen3.7-max": (True, False),
    "qwen3.7-plus": (True, True),
    "qwen3.6-plus": (True, True),
    "kimi-k2.7-code": (True, True),
    "kimi-k2.7-code-highspeed": (True, True),
    "kimi-k2.6": (True, True),
    "kimi-k2.5": (True, True),
    "doubao-seed-2-1-pro-260628": (True, True),
    "doubao-seed-2-1-turbo-260628": (True, True),
    "doubao-seed-2-0-code-preview-260215": (False, False),
    "glm-5.2": (True, False),
    "glm-5.1": (True, False),
    "glm-5v-turbo": (True, True),
    "glm-5": (True, False),
}
"""`id -> (reasoning, vision)`. One id here is not in the catalogue at all
(`qwen3.5-plus-2026-04-20`): a dated upstream id that no provider has published
yet, so it stays inert rather than borrowing a sibling's answer."""


@dataclass(frozen=True)
class ModelFacts:
    """The two endpoint-independent facts, and where they came from."""

    reasoning: bool
    vision: bool
    source: str


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = int(value)
    return number if number > 0 else None


def _normalized_model_id(model: str) -> str:
    """``model`` as models.dev's own ids are compared.

    Lowercase, after its last ``/``, without a trailing ``-latest`` and
    without a trailing ``-YYYYMMDD`` date — so `MiniMax-M4` and `minimax-m4`
    are one id, while a four-digit suffix (`-1214`) is part of the name.
    """
    text = str(model or "").strip().lower().rsplit("/", 1)[-1]
    text = text.removesuffix("-latest")
    head, dash, tail = text.rpartition("-")
    if dash and head and len(tail) == 8 and tail.isdigit():
        return head
    return text


def _smaller(left: int | None, right: int | None) -> int | None:
    """The smaller of two limits, and an unstated one never hides a stated one."""
    if left is None:
        return right
    if right is None:
        return left
    return min(left, right)


def _limits_of(payload: object) -> dict[str, dict[str, tuple[int | None, int | None]]]:
    """`host -> id -> (context, output)`, for the entries that name that host.

    A provider entry counts for a station only when its ``api`` names that
    station's own host; every other entry is somebody else's endpoint and is
    not indexed at all.
    """
    index: dict[str, dict[str, tuple[int | None, int | None]]] = {}
    if not isinstance(payload, dict):
        return index
    for provider in payload.values():
        if not isinstance(provider, dict):
            continue
        api = provider.get("api")
        models = provider.get("models")
        if not isinstance(api, str) or not isinstance(models, dict):
            continue
        try:
            host = urlsplit(api).hostname
        except ValueError:
            continue
        if not host:
            continue
        station = index.setdefault(host.lower(), {})
        for model_id, model in models.items():
            if not isinstance(model, dict):
                continue
            limits = model.get("limit")
            limits = limits if isinstance(limits, dict) else {}
            context = _positive_int(limits.get("context"))
            if context is not None and context not in PLAUSIBLE_CONTEXT_WINDOW:
                context = None
            output = _positive_int(limits.get("output"))
            key = _normalized_model_id(str(model_id))
            if not key:
                continue
            known = station.get(key)
            station[key] = (context, output) if known is None else (_smaller(known[0], context), _smaller(known[1], output))
        if not station:
            # An entry that names a host and no model answers nothing for it.
            del index[host.lower()]
    return index


class ModelsDevStore:
    """The live catalogue, plus the snapshot that answers when it cannot be had."""

    def __init__(self, *, url: str = MODELS_DEV_URL, timeout: float = FETCH_TIMEOUT, ttl: float = CACHE_TTL) -> None:
        self.url = url
        self.timeout = float(timeout)
        self.ttl = float(ttl)
        self._lock = threading.Lock()
        self._index: dict[str, tuple[bool, bool]] = {}
        self._limits: dict[str, dict[str, tuple[int | None, int | None]]] = {}
        self._pending_limits: dict[str, dict[str, tuple[int | None, int | None]]] = {}
        self._fetched_at = 0.0
        self._refreshing = False
        self.network = NetworkPolicy()

    # -- the live half ----------------------------------------------------- #
    def _refresh_if_stale(self) -> None:
        """Start one background fetch when the copy in hand is old or absent."""
        with self._lock:
            stale = not (self._fetched_at > 0.0 and time.time() - self._fetched_at < self.ttl)
            in_flight = self._refreshing
        if stale and not in_flight:
            self._start_refresh()

    def facts(self, model_id: str) -> ModelFacts | None:
        """The facts for one id, never blocking on the network.

        The snapshot answers first because it is instant and offline. The live
        catalogue is consulted only once it has landed, and a lookup that needs
        it and finds it missing kicks off a background fetch for the next one —
        so the worst a request path ever pays here is a dict lookup.
        """
        key = str(model_id or "").strip()
        if not key:
            return None

        snapshot = SNAPSHOT.get(key)
        with self._lock:
            live = self._index.get(key)
        self._refresh_if_stale()

        if live is not None:
            return ModelFacts(reasoning=live[0], vision=live[1], source="live")
        if snapshot is not None:
            return ModelFacts(reasoning=snapshot[0], vision=snapshot[1], source="snapshot")
        return None

    def limits(self, model_id: str, host: str | None) -> tuple[int | None, int | None] | None:
        """What models.dev states this id holds *at the station `host` names*.

        ``None`` when the catalogue says nothing about this id at this host —
        which is the answer for every station it does not carry, and the reason
        a limit never crosses from one station to another. Never blocks: the
        same background fetch that answers :meth:`facts` answers this.
        """
        key = _normalized_model_id(model_id)
        station = str(host or "").strip().lower()
        if not key or not station:
            return None
        self._refresh_if_stale()
        with self._lock:
            return self._limits.get(station, {}).get(key)

    def _start_refresh(self) -> None:
        """Fetch the catalogue on a daemon thread; a failure is simply next time."""
        with self._lock:
            self._refreshing = True

        def work() -> None:
            try:
                index = self._fetch_index()
            except Exception:
                logger.debug("models.dev unavailable; the bundled snapshot stands", exc_info=True)
                return
            finally:
                with self._lock:
                    self._fetched_at = time.time()
                    self._refreshing = False
            with self._lock:
                self._index = index
                self._limits = self._pending_limits
            logger.debug("models.dev: %d ids", len(index))

        threading.Thread(target=work, name="hoshimi-models-dev", daemon=True).start()

    def _fetch_index(self) -> dict[str, tuple[bool, bool]]:
        with NetworkClient(provider="models.dev", network=self.network, timeout=self.timeout) as client, operation("catalog"):
            response = client.get(self.url, headers={"User-Agent": "hoshimi/1.0"}, follow_redirects=True)
            response.raise_for_status()
            payload = response.json()
        # The station-scoped limits ride along with the same document, so one
        # request answers both halves.
        self._pending_limits = _limits_of(payload)
        return _index_of(payload)

    # -- testing seams ----------------------------------------------------- #
    def preload(self, index: dict[str, tuple[bool, bool]], *, now: float | None = None) -> None:
        """Install a catalogue as though a fetch had landed."""
        with self._lock:
            self._index = dict(index)
            self._fetched_at = time.time() if now is None else now

    def preload_limits(self, index: dict[str, dict[str, tuple[int | None, int | None]]], *, now: float | None = None) -> None:
        """Install the station-scoped limits as though a fetch had landed."""
        with self._lock:
            self._limits = {str(host).lower(): dict(models) for host, models in index.items()}
            self._fetched_at = time.time() if now is None else now

    def reset(self) -> None:
        with self._lock:
            self._index = {}
            self._limits = {}
            self._pending_limits = {}
            self._fetched_at = 0.0
            self._refreshing = False


def _index_of(payload: object) -> dict[str, tuple[bool, bool]]:
    """Flatten `{provider: {models: {id: …}}}` into one id -> facts map.

    The first provider to publish an id wins, which is pi-free's rule too. It is
    also why limits are never read from here: "first" is an accident of
    iteration order, not an endorsement of anyone's numbers.
    """
    index: dict[str, tuple[bool, bool]] = {}
    if not isinstance(payload, dict):
        return index
    for provider in payload.values():
        if not isinstance(provider, dict):
            continue
        models = provider.get("models")
        if not isinstance(models, dict):
            continue
        for model_id, model in models.items():
            if not isinstance(model, dict):
                continue
            inputs = (model.get("modalities") or {}).get("input") if isinstance(model.get("modalities"), dict) else None
            index.setdefault(str(model_id), (bool(model.get("reasoning")), bool(inputs) and "image" in inputs))
    return index


MODELSDEV = ModelsDevStore()
"""The process-wide catalogue the spec layer reads."""


def station_limits(model_id: str, host: str | None) -> tuple[int | None, int | None] | None:
    """The capacities models.dev states for ``model_id`` at the station ``host``.

    The lookup goes through the module's store at call time, so a test that
    swaps the store swaps this too.
    """
    return MODELSDEV.limits(model_id, host)


def enrich_spec(spec: ModelSpec, *, declared: bool = False) -> ModelSpec:
    """Fill the two facts a listing could not have said; never argue with a claim.

    ``declared`` is the whole gate: it says whether *anything at all* was said
    about this id — an operator's ``model_specs`` entry, or a vetted capability
    table. A declared id is left entirely alone, because a person or a table
    spoke for it and this module is not a better source than either.

    Without a declaration the spec came from a default, so its ``reasoning`` and
    ``vision`` are whatever a default happens to be — and a lane may build that
    default differently (``agg_spec`` sets ``can_disable_thinking=False`` by
    construction), which is why the gate is the declaration and not a field-by-
    field comparison against one particular default.
    """
    if declared:
        return spec
    facts = MODELSDEV.facts(spec.id)
    if facts is None:
        return spec
    reasoning = spec.reasoning or facts.reasoning
    vision = spec.vision or facts.vision
    if reasoning == spec.reasoning and vision == spec.vision:
        return spec
    return replace(spec, reasoning=reasoning, vision=vision)
