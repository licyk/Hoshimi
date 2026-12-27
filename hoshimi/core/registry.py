"""Model routing: `provider/model` prefixes and cross-provider fallback."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Iterator
from concurrent.futures import wait
from dataclasses import replace
from typing import Any, Literal

import httpx

from hoshimi.core import model_names
from hoshimi.core.catalog import ModelSpec
from hoshimi.core.discovery import CatalogDiscovery
from hoshimi.core.effort import apply_effort
from hoshimi.core.errors import ModelNotFoundError, ModelUnavailableError
from hoshimi.core.failure import DeadModelStore, is_recoverable
from hoshimi.core.native_messages import MessagesRequest, stream_native_messages
from hoshimi.core.net.client import NetworkClient
from hoshimi.core.providers import PROVIDER_ORDER, build_providers
from hoshimi.core.providers.base import Account, ContextOverflow, ModelGone, Provider, ProviderError, RouteCallback

logger = logging.getLogger(__name__)


class ModelNotFound(ModelNotFoundError):
    """The requested model does not exist on any enabled provider."""


class Registry:
    """Routes model names to providers and exposes the model catalogue."""

    def __init__(
        self,
        providers: dict[str, Provider],
        *,
        client: httpx.Client | None = None,
        default_model: str | None = None,
        dead_models: DeadModelStore | None = None,
    ):
        self.providers = providers
        self.client = client
        self.default_model = default_model
        self.dead_models = dead_models if dead_models is not None else DeadModelStore()
        self.model_catalog_scope: Literal["provider", "account", "bare"] = "provider"
        self.balance_reader: Any = None
        self._inputs: dict[str, tuple[Any, Any]] = {}
        self.discovery = CatalogDiscovery()
        # The lane that last served a model, per model id. A request for a
        # model two lanes carry goes back to the lane that just answered it
        # rather than being re-decided from the static order every time; when
        # that lane fails, the turn moves on and the next one starts there.
        self._preferred: dict[str, str] = {}
        self._preferred_lock = threading.Lock()

    # -- routing ---------------------------------------------------------- #
    def resolve(self, model: str) -> tuple[Provider, str]:
        """Return (provider, upstream model name) for a requested model."""
        requested = (model or "").strip()
        if not requested:
            raise ModelNotFound("model is required")

        head, sep, tail = requested.partition("/")
        if sep and head in self.providers and tail:
            provider = self.providers[head]
            tail = self.split_scoped(head, tail)
            return provider, model_names.upstream_key(provider, tail)

        # Bare model name: prefer the provider order, then any provider that
        # advertises it, then a single-provider deployment (blind passthrough).
        owned = model_names.claim((self.providers[pid] for pid in self._order()), requested)
        if owned is not None:
            return owned

        # No catalogue match: if exactly one provider is enabled, pass through.
        ordered = self._order()
        if len(ordered) == 1:
            return self.providers[ordered[0]], requested

        raise ModelNotFound(f"Model {requested!r} not found. Use `provider/model` or see /v1/models.")

    def provider_hint(self, model: str) -> str:
        """The lane a ``provider/model`` id names, without resolving anything.

        Accounting wants a provider for a turn that failed before any account
        answered; a bare id would need a catalogue lookup to say, and that is
        not worth a round trip, so it gets ``""`` until ``on_route`` knows.
        """
        head, sep, tail = (model or "").strip().partition("/")
        return head if sep and tail and head in self.providers else ""

    def _order(self) -> list[str]:
        return [pid for pid, _ in self.ordered_providers()]

    def ordered_providers(self) -> list[tuple[str, Provider]]:
        """Take one ordered pool snapshot, even while configuration is being rebuilt."""
        providers = self.providers.copy()
        known = [pid for pid in PROVIDER_ORDER if pid in providers]
        extra = [pid for pid in providers if pid not in known]
        return [(pid, providers[pid]) for pid in known + extra]

    def stream(self, model: str, body: dict[str, Any], *, on_route: RouteCallback | None = None) -> Iterator[dict[str, Any]]:
        """One turn, on the lane that served this model last and then the rest.

        Every account of the first lane is asked before the turn moves on (see
        :meth:`Provider.stream_using`); only a failure that names the *station*
        — not the caller's own request — hands it to the next lane. A lane that
        answers is remembered, so the next turn for the same model goes
        straight back to it, and a lane that stops answering is passed over
        from then on. ``on_route`` still reports the account that served it.
        """
        requested = (model or "").strip()
        if not requested:
            raise ModelNotFound("model is required")
        head, sep, tail = requested.partition("/")
        if sep and head in self.providers and tail:
            # A caller that named the lane has already chosen; answering from
            # another station would be answering a request it did not make.
            provider = self.providers[head]
            key = model_names.upstream_key(provider, self.split_scoped(head, tail))
            prepared = self._prepare(provider, key, body)
            self._refuse_dead(provider, key)
            return self._guarded(provider, key, prepared, on_route)
        first, upstream_model = self.resolve(requested)
        chain = self._fallback_chain(first, upstream_model)
        # A lane that already said it does not know this id is passed over
        # rather than asked again; when that is every lane, the refusal happens
        # here, at call time, so the turn is still counted as a failed one.
        live = [provider for provider in chain if not self.dead_models.is_dead(provider.id, upstream_model)]
        if not live:
            self._refuse_dead(first, upstream_model)
        return self._across(live, upstream_model, body, on_route)

    def _prepare(self, provider: Provider, model: str, body: dict[str, Any]) -> dict[str, Any]:
        """Apply the effort policy before any wire sees the body."""
        return apply_effort(provider.specs().get(model), body)

    def _refuse_dead(self, provider: Provider, model: str) -> None:
        """Refuse a lane that has already said it does not know this id.

        Checked before any wire sees the request, because a station that
        answered 404 for every account will say so again; raised here rather
        than on the first ``next()`` so a refused turn is still a counted turn.
        """
        if self.dead_models.is_dead(provider.id, model):
            raise ModelUnavailableError(
                f"{provider.id}/{model} is temporarily unavailable: the station stopped answering for it.",
                {"provider": provider.id, "model": model},
            )

    def _fallback_chain(self, first: Provider, model: str) -> list[Provider]:
        """The lanes this turn may run on, in the order it should try them.

        The lane that served this model last comes first, then the static order
        from there — so a model two lanes carry keeps being served by the lane
        that has been serving it, until that lane fails. A lane whose own
        catalogue does not carry the id is left out: asking it would spend a
        round trip to be told the model does not exist there.
        """
        with self._preferred_lock:
            preferred = self._preferred.get(model)
        carrying = [(provider_id, provider) for provider_id, provider in self.ordered_providers() if provider is first or model_names.find_key(provider, model) is not None]
        if not carrying:
            return [first]
        start = next((index for index, (provider_id, _provider) in enumerate(carrying) if provider_id == preferred), None)
        if start is None:
            return [provider for _provider_id, provider in carrying]
        rotated = carrying[start:] + carrying[:start]
        return [provider for _provider_id, provider in rotated]

    def _across(self, chain: list[Provider], model: str, body: dict[str, Any], on_route: RouteCallback | None) -> Iterator[dict[str, Any]]:
        """Run the turn down ``chain`` until a lane answers it.

        Nothing is replayed once a chunk has gone out — a second answer would
        arrive as a duplicate — and a refusal about the caller's own request,
        or about the id itself, ends the turn rather than spending the rest of
        the pool on a wall every lane shares.
        """

        def run() -> Iterator[dict[str, Any]]:
            last_error: Exception | None = None
            for provider in chain:
                key = model_names.upstream_key(provider, model)
                try:
                    prepared = self._prepare(provider, key, body)
                    self._refuse_dead(provider, key)
                except ModelUnavailableError as exc:
                    last_error = exc
                    continue
                answered = False
                try:
                    for chunk in provider.stream(key, prepared, on_route=on_route):
                        if not answered:
                            answered = True
                            self._remember(provider, key)
                            self.dead_models.clear(provider.id, key)
                        yield chunk
                    return
                except ModelGone as exc:
                    self.dead_models.strike(provider.id, key, reason=f"HTTP {exc.status}")
                    if answered:
                        raise
                    last_error = exc
                    continue
                except ProviderError as exc:
                    if answered or not self._worth_another_lane(exc):
                        raise
                    logger.warning("%s/%s failed on every account (%s); trying the next lane", provider.id, key, exc.code)
                    last_error = exc
                    continue
            if last_error is not None:
                raise last_error
            raise ModelUnavailableError(f"No lane answered {model!r}.", {"model": model})

        return run()

    def _remember(self, provider: Provider, model: str) -> None:
        """Record the lane that served this model, for the next turn to start on."""
        with self._preferred_lock:
            self._preferred[model] = provider.id

    @staticmethod
    def _worth_another_lane(exc: ProviderError) -> bool:
        """Would a different station answer a refusal this one just gave?

        Only the station's own trouble is worth a second lane: a 5xx, an
        exhausted allowance, a rejected credential. A 400 or a 422 is the
        caller's request, which every station reads the same way; a 404/410 is
        the id (``ModelGone``); a context overflow is the request's size; and
        the station's own capacity answer was already waited on by the pool.
        """
        if exc.should_retry is False or exc.capacity:
            return False
        if isinstance(exc, (ModelGone, ContextOverflow)):
            return False
        return is_recoverable(exc.status)

    def _guarded(self, provider: Provider, model: str, body: dict[str, Any], on_route: RouteCallback | None = None) -> Iterator[dict[str, Any]]:
        """Stream one turn, teaching the dead-model store in both directions.

        A :class:`ModelGone` on the way out means every account in the pool
        agreed the station does not know this id, and that is the fact worth
        remembering. An answer on the way in means the id is back — but only
        the *first* chunk clears it, so a turn that dies mid-stream is never
        mistaken for a healthy model.
        """
        key = (provider.id, model)
        answered = False
        try:
            for chunk in provider.stream(model, body, on_route=on_route):
                if not answered:
                    answered = True
                    self.dead_models.clear(*key)
                yield chunk
        except ModelGone as exc:
            self.dead_models.strike(key[0], key[1], reason=f"HTTP {exc.status}")
            raise

    def native_messages(self, model: str, context: MessagesRequest, *, on_route: RouteCallback | None = None) -> Iterator[dict[str, Any]] | None:
        """Route native requests through compatible accounts without Chat conversion."""
        provider, upstream_model = self.resolve(model)
        candidates = [
            account for account in provider._stream_candidates(upstream_model) if provider.messages_endpoint(account, upstream_model, count_only=context.count_only) is not None
        ]
        if not candidates:
            return None
        if not context.count_only and self.dead_models.is_dead(provider.id, upstream_model):
            raise ModelUnavailableError(f"{provider.id}/{upstream_model} is temporarily unavailable.")

        def send(account: Account, selected: str, _body: dict[str, Any]) -> Iterator[dict[str, Any]]:
            return stream_native_messages(provider, account, selected, context)

        def guarded() -> Iterator[dict[str, Any]]:
            try:
                for chunk in provider.stream_using(upstream_model, context.body, send, candidates=candidates, on_route=on_route, cancel=context.cancellation.cancelled):
                    if chunk.get("type") == "messages_response" and not context.count_only:
                        self.dead_models.clear(provider.id, upstream_model)
                    yield chunk
            except ModelGone as exc:
                if not context.count_only:
                    self.dead_models.strike(provider.id, upstream_model, reason=f"HTTP {exc.status}")
                raise

        return guarded()

    def spec(self, model: str) -> ModelSpec | None:
        """The capability spec behind a requested model, or None when unroutable."""
        try:
            provider, upstream_model = self.resolve(model)
        except ModelNotFoundError:
            return None
        return provider.specs().get(upstream_model)

    def public_id(self, provider_id: str, key: str) -> str:
        """The id the catalogue advertises for a lane's model ``key``."""
        provider = self.providers.get(provider_id)
        return model_names.public_id(provider, key) if provider is not None else key

    def upstream_key_for(self, provider_id: str, tail: str) -> str:
        """The lane's upstream key for ``tail``, honouring an account-scoped id."""
        provider = self.providers.get(provider_id)
        if provider is None:
            return tail
        return model_names.upstream_key(provider, self.split_scoped(provider_id, tail))

    def split_scoped(self, provider_id: str, tail: str) -> str:
        """The model part of ``tail`` after an optional ``account/`` prefix.

        Account-scoped catalogue ids (`provider/account/public`) name the pool
        member that owns the listing, never a single-account lock, so the
        segment is only stripped when it names a configured account of the
        lane; an upstream model whose own name happens to look like one still
        routes by its full tail.
        """
        provider = self.providers.get(provider_id)
        if provider is None:
            return tail
        ids = {account.id for account in provider.accounts if not account.anonymous}
        head, sep, rest = tail.partition("/")
        return rest if sep and head in ids else tail

    def pool_accounts(self, provider_id: str, key: str) -> list[str]:
        """Enabled account ids that serve ``key`` on ``provider_id`` (anonymous pools give ``[]``)."""
        provider = self.providers.get(provider_id)
        return provider.model_account_ids(key) if provider is not None else []

    def served_model(self, model: str) -> str:
        """The ``model`` a reply should name for a request for ``model``:
        the pooled ``provider/public`` in provider scope (matching the one
        catalogue id for that pool), the request as asked in account scope
        (any of the account-tagged ids may serve it), the lane's public
        display name in bare scope, or the request as asked when unroutable."""
        try:
            provider, upstream_model = self.resolve(model)
        except ModelNotFoundError:
            return model
        public = model_names.public_id(provider, upstream_model)
        if self.model_catalog_scope == "bare":
            return public
        if self.model_catalog_scope == "account":
            return (model or "").strip()
        return f"{provider.id}/{public}"

    # -- catalogue -------------------------------------------------------- #
    def _advertised(self, pairs: Iterable[tuple[str, str]]) -> Iterator[tuple[str, str, str]]:
        """(advertised id, provider, upstream name).

        In provider scope, every provider lists its own pool as
        ``provider/public`` — one entry per provider pool, never a bare name
        that hides which provider's pool serves it. In account scope, the
        pool's listing is tagged per enabled account:
        ``provider/account/public`` annotates who carries the model while
        :meth:`resolve` still routes every spelling to the whole pool, with
        no single-account lock. Provider ids contain no slash, so these
        entries stay unique.

        In bare scope, bare names come first:

        A bare model name belongs to the first lane that lists it — the rule
        /v1/models has always used, and the one a caller who names no lane is
        entitled to keep. What used to follow was a silent disappearance: the
        second lane's copy of that name was dropped from the listing entirely.
        A lane whose whole catalogue is shared with earlier ones therefore
        contributed nothing at all, while its own listing answered 200 — and
        nothing in the catalogue said so.

        So the shadowed copy is published instead, under the ``provider/name``
        id :meth:`resolve` already routes. Nothing that used to work changes:
        the bare id still goes to the same lane, and every added entry is
        additive. Bare names are collected first, so an alias is never handed
        out for a name some lane really does publish in that form.

        ``pairs`` are (provider id, name) where the name is the lane's key;
        the public-name layer (:mod:`hoshimi.core.model_names`) translates
        each to what the lane advertises, with a translated name that
        collides with a real id published as ``provider/name``.
        """
        entries = []
        for provider_id, key in pairs:
            provider = self.providers.get(provider_id)
            public = model_names.public_id(provider, key) if provider is not None else key
            entries.append((provider_id, public, key, public == key))
        if self.model_catalog_scope == "provider":
            emitted: set[str] = set()
            for provider_id, public, key, _raw in entries:
                if not public:
                    continue
                advertised = f"{provider_id}/{public}"
                if advertised in emitted:
                    continue
                emitted.add(advertised)
                yield advertised, provider_id, key
            return
        if self.model_catalog_scope == "account":
            emitted: set[str] = set()
            for provider_id, public, key, _raw in entries:
                if not public:
                    continue
                provider = self.providers.get(provider_id)
                accounts = provider.model_account_ids(key) if provider is not None else []
                if not accounts:
                    # No per-account attribution to name (an anonymous free
                    # pool): the pooled id says who serves it instead.
                    advertised = f"{provider_id}/{public}"
                    if advertised not in emitted:
                        emitted.add(advertised)
                        yield advertised, provider_id, key
                    continue
                for account_id in accounts:
                    advertised = f"{provider_id}/{account_id}/{public}"
                    if advertised in emitted:
                        continue
                    emitted.add(advertised)
                    yield advertised, provider_id, key
            return
        yield from model_names.listed(entries)

    def _listing(self) -> Iterator[tuple[str, str, str]]:
        """(advertised id, provider, upstream name) for the whole catalogue."""
        return self._advertised((provider_id, name) for provider_id in self._order() for name in self.providers[provider_id].models())

    def model_ids(self) -> list[tuple[str, str]]:
        """Return (model id, owning provider) pairs for /v1/models."""
        return [(advertised, provider_id) for advertised, provider_id, _name in self._listing()]

    def probe_targets(self) -> list[tuple[Provider, str]]:
        """(provider, model) pairs a default probe round asks about.

        Only lanes that opt in: their listing is a flat id list, so the only
        thing that can say which models this egress may use is a request.
        """
        return [(provider, model_id) for provider_id in self._order() for provider in (self.providers[provider_id],) if provider.probeable for model_id in provider.models()]

    def catalog(self) -> list[ModelSpec]:
        """One spec per advertised id, in listing order.

        The ids are :meth:`_listing`'s, so this cannot disagree with /v1/models
        about what exists. An alias carries the capabilities of the lane it
        names — the same id at two stations is two different offers — and says
        so in ``provider``, which stays the lane rather than the id prefix.
        """
        out: list[ModelSpec] = []
        by_provider: dict[str, dict[str, ModelSpec]] = {}
        for advertised, provider_id, name in self._listing():
            if provider_id not in by_provider:
                by_provider[provider_id] = self.providers[provider_id].specs()
            spec = by_provider[provider_id].get(name)
            if spec is None:
                continue
            out.append(spec if advertised == name else replace(spec, id=advertised))
        return out

    def quick_models(self, *, timeout: float = 2.0) -> list[tuple[str, str, ModelSpec | None]]:
        """Bound startup discovery, retaining cached and configured IDs on timeout."""
        providers = self.ordered_providers()
        pending = [self.discovery.submit(provider) for _id, provider in providers]
        if pending:
            wait(pending, timeout=timeout)
        known: list[tuple[str, str, ModelSpec | None]] = []
        for provider_id, provider in providers:
            specs = self.discovery.cached(provider).specs
            declared = []
            for account in provider.active_accounts():
                models = account.get("models", provider.options.get("models", []))
                if isinstance(models, list):
                    declared.extend(model for model in models if isinstance(model, str))
            for model in list(specs) or provider.cached_model_ids() or declared or provider.fallback_models():
                known.append((model, provider_id, specs.get(model)))
        # The same catalogue rule as the live listing: this path answers
        # /v1/models?limit=N, and it must not disagree with the unbounded one
        # about which ids exist.
        by_lane = {(provider_id, model): spec for model, provider_id, spec in known}
        return [(advertised, provider_id, by_lane.get((provider_id, name))) for advertised, provider_id, name in self._advertised((pid, model) for model, pid, _ in known)]

    def close(self) -> None:
        self.discovery.close()
        if self.client is not None:
            _close_quietly("registry", self.client)
            return
        for provider_id, provider in self.providers.items():
            _close_quietly(provider_id, provider.client)

    def rebuild(
        self,
        provider_accounts: dict[str, list[dict[str, Any]]],
        provider_options: dict[str, dict[str, Any]] | None = None,
        *,
        default_model: str | None = None,
        disabled: set[str] | None = None,
    ) -> None:
        """Re-derive the provider pool from a new configuration, in place.

        Three things survive here that a full restart would not:

        - *the HTTP clients*. The registry owns each lane's isolated client.
          A turn already streaming retains its connection while new requests
          use the updated policy.
        - *lanes whose own configuration did not move*. A provider carries what
          only memory knows: which accounts are out of rotation because their
          refresh token was refused, which are under a rate-limit hold, and
          which ids the station just said it no longer has. Saving a key for a
          different station is no reason to forget any of that, so a lane is
          rebuilt only when the accounts or options *it* was built from changed.
        - *the ban store*. "This id is gone" is a fact about the station, not
          about the accounts this edit moved.
        """
        options = provider_options or {}
        previous, previous_inputs = self.providers, self._inputs
        client = self.client
        if client is None:
            client = new_client()
            self.client = client
        rebuilt = build_providers(
            client,
            provider_accounts,
            options,
            disabled=disabled or set(),
        )
        inputs = lane_inputs(provider_accounts, options, rebuilt)
        for provider_id in rebuilt:
            kept = previous.get(provider_id)
            before = previous_inputs.get(provider_id)
            after = inputs[provider_id]
            if kept is not None:
                replacement = rebuilt[provider_id]
                kept.admission.reconfigure(
                    {"max_concurrency": replacement.max_concurrency, **(replacement.options.get("admission") or {})},
                    reset_accounts=before is None or before[0] != after[0],
                )
                replacement.admission = kept.admission
            route_only = (
                before is not None
                and before[0] == after[0]
                and ({key: value for key, value in before[1].items() if key != "network"} == {key: value for key, value in after[1].items() if key != "network"})
            )
            if kept is not None and (before == after or route_only):
                kept.options = options.get(provider_id, {})
                rebuilt[provider_id] = kept
            elif kept is not None and kept.client is not client and not isinstance(kept.client, NetworkClient):
                _close_quietly(provider_id, kept.client)
        self.providers = rebuilt
        self._inputs = inputs
        self.default_model = default_model
        for provider_id in set(previous) - set(rebuilt):
            dropped_client = previous[provider_id].client
            if dropped_client is not client and not isinstance(dropped_client, NetworkClient):
                _close_quietly(provider_id, dropped_client)


def _close_quietly(provider_id: str, client: httpx.Client) -> None:
    try:
        client.close()
    except Exception:  # closing is best-effort
        logger.debug("provider %s already closed", provider_id, exc_info=True)


def new_client(timeout: float = 600.0) -> httpx.Client:
    """The root client owning isolated provider connections and shared policy."""
    return NetworkClient(timeout=timeout)


def lane_inputs(
    provider_accounts: dict[str, list[dict[str, Any]]],
    provider_options: dict[str, dict[str, Any]] | None,
    provider_ids: Iterable[str],
) -> dict[str, tuple[list[dict[str, Any]], dict[str, Any]]]:
    """Per-lane configuration, as the pool compares it to decide what to rebuild.

    The keys are the lanes that were actually built — a provider the config
    does not name has no entry, so it is never mistaken for an unchanged one.
    """
    options = provider_options or {}
    return {provider_id: (provider_accounts.get(provider_id, []), options.get(provider_id, {})) for provider_id in provider_ids}


def build_registry(
    provider_accounts: dict[str, list[dict[str, Any]]],
    provider_options: dict[str, dict[str, Any]] | None = None,
    *,
    default_model: str | None = None,
    timeout: float = 600.0,
    disabled: set[str] | None = None,
) -> Registry:
    client = new_client(timeout)
    providers = build_providers(
        client,
        provider_accounts,
        provider_options,
        disabled=disabled,
    )
    registry = Registry(providers, client=client, default_model=default_model)
    # Recorded so the first save of an unchanged config keeps every lane: the
    # pool only learns what it was built from by being told.
    registry._inputs = lane_inputs(provider_accounts, provider_options, providers)
    return registry
