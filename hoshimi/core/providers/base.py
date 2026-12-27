"""Provider abstractions: accounts, base class, and error taxonomy."""

from __future__ import annotations

import logging
import random
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from typing import Any, ClassVar

import httpx

from hoshimi.core.call_trace import current_trace
from hoshimi.core.catalog import ModelSpec, default_spec
from hoshimi.core.errors import UpstreamError
from hoshimi.core.failure import AccountCooler, is_recoverable, parse_reset_after
from hoshimi.core.modelsdev import enrich_spec
from hoshimi.core.net.admission import AdmissionCancelled, AdmissionDelayed, ProviderAdmission
from hoshimi.core.net.catalog_errors import catalog_failure
from hoshimi.core.net.client import NetworkClient, operation

logger = logging.getLogger(__name__)

RouteCallback = Callable[[str, str, int], None]
"""``on_route(provider_id, account_id, attempt)``: which account answered a turn."""


class ProviderError(UpstreamError):
    """Upstream failure with an HTTP status and body."""

    code = "upstream_error"
    exit_code = 5

    def __init__(self, status: int, body: str = "", *, retryable: bool = False, retry_after: float | None = None):
        super().__init__(body or f"upstream returned {status}", {"status": status})
        self.status = status
        self.body = body
        self.retryable = retryable
        # The station's own answer to "when", off the standard header. Kept
        # separate from `retryable` because the two disagree: a 500 is
        # retryable and names no time, a 401 names none either, and only a
        # rate limit speaks about both.
        self.retry_after = retry_after
        self.scope = "account"
        # True when the station is reporting its own capacity (a queue, a
        # concurrency slot) rather than this account's allowance. The pool
        # waits for those instead of moving to another account: the other
        # account is queued behind the same wall, so rotating only spends a
        # round trip to learn the same thing.
        self.capacity = False
        self.response_body: bytes | None = None
        self.response_headers: dict[str, str] = {}
        self.should_retry: bool | None = None
        if 400 <= status < 600:
            # Pass a meaningful upstream status through to the client.
            self.http_status = status


class QuotaExceeded(ProviderError):
    """Rate limit / quota exhausted — the pool should rotate accounts."""

    code = "quota_exceeded"


class RequestThrottled(ProviderError):
    """Temporary capacity pressure: wait without disabling credentials."""

    code = "rate_limited"


class ContextOverflow(ProviderError):
    """The request does not fit in the model's context window.

    About the request alone: every account meets the same wall, so the pool
    stops at once (``should_retry``), and a caller that can shorten the
    request (the Playground compacts its history) asks again.
    """

    code = "context_length_exceeded"

    def __init__(self, status: int, body: str = "", **kwargs: Any) -> None:
        super().__init__(status, body, **kwargs)
        self.should_retry = False


class AuthFailed(ProviderError):
    """Credentials rejected — the pool should rotate or refresh."""

    code = "auth_failed"


class ModelSaturated(ProviderError):
    """The *model* is saturated, for every account alike.

    Not a pool question and not an account question: rotating would burn
    the whole pool against one wall and then report "every account is
    limited", which is both slower and a lie. The pool stands down and the
    station's own words go to the caller, who can change model.
    """

    code = "model_saturated"


class PolicyBlocked(AuthFailed):
    """The station is blocking this account on safety grounds.

    Account-scoped, so the pool rotates — but renewal is pointless (the
    credential is fine) and the account is held back for a while, or the
    next turn picks it first again and burns the same round.
    """

    code = "policy_blocked"


class ModelGone(ProviderError):
    """The station answered 404/410 for this id: it is the model, not the account.

    The pool still asks the other accounts before giving up — a station with a
    per-account catalogue can legitimately answer 404 for one of them — so this
    is raised only when every account agreed.
    """

    code = "model_gone"


class RefreshTokenRejected(AuthFailed):
    """The station refused the refresh token itself.

    Unlike a plain auth failure this is terminal for the account: the renewal
    credential is spent, so the pool stops offering the account until a human
    logs in again rather than burning a turn on every request.
    """

    code = "refresh_token_rejected"


# Claim / balance outcomes. Kept next to the protocol vocabulary because every
# adapter fills one in; the credits service and the API only ever read them.
CLAIM_CLAIMED = "claimed"
CLAIM_ALREADY = "already"
CLAIM_UNSUPPORTED = "unsupported"
CLAIM_FAILED = "failed"


class ClaimOutcome:
    """One account's result from a daily check-in attempt."""

    __slots__ = ("account", "covers_today", "credits", "message", "provider", "status")

    def __init__(self, provider: str, account: str, status: str, *, credits: int = 0, covers_today: bool = True, message: str = ""):
        self.provider = provider
        self.account = account
        self.status = status
        self.credits = credits
        self.covers_today = covers_today
        self.message = message

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "account": self.account,
            "status": self.status,
            "credits": self.credits,
            "covers_today": self.covers_today,
            "message": self.message,
        }


class QuotaWindow:
    """One window of an account's allowance: what it had, what it used, when it renews.

    A station that sells a subscription reports several of these at once (five
    hours, a week, a month); one that sells credit reports a single balance.
    ``total`` is the window's ceiling, ``used`` what has been spent against it
    and ``remaining`` what is left — a station that reports only two of the
    three leaves the third as ``None`` rather than guessing which it meant.
    A station that reports none of the three but a percentage used (a plan
    that is sold as "N% of your five-hour allowance") carries it in
    ``percent_used`` and ``None`` in all three counts.
    """

    __slots__ = ("name", "percent_used", "remaining", "resets_at", "total", "unit", "used")

    def __init__(
        self,
        name: str,
        *,
        used: float | None = None,
        total: float | None = None,
        remaining: float | None = None,
        unit: str = "",
        resets_at: str = "",
        percent_used: float | None = None,
    ):
        self.name = name
        self.used = used
        self.total = total
        self.remaining = remaining
        self.unit = unit
        self.resets_at = resets_at
        self.percent_used = percent_used

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "used": self.used,
            "total": self.total,
            "remaining": self.remaining,
            "unit": self.unit,
            "resets_at": self.resets_at,
            "percent_used": self.percent_used,
        }


class BalanceOutcome:
    """One account's remaining balance or quota window.

    ``available`` and ``unit`` are the whole answer for a station that sells
    credit, and are what every existing lane and the API have always read.
    The fields after them are what a subscription station adds: the windows it
    reported, the plan it is on, whether the credential still works, and where
    the reading came from (``native`` for a lane's own endpoint, ``profile``
    for a known station's quota endpoint, ``probe`` for one that was found by
    trying the documented candidates, ``headers`` for a rate-limit header).
    """

    __slots__ = ("account", "available", "is_valid", "message", "plan", "provider", "source", "unit", "windows")

    def __init__(
        self,
        provider: str,
        account: str,
        available: int | None,
        *,
        unit: str = "credit",
        message: str = "",
        windows: list[QuotaWindow] | None = None,
        plan: str = "",
        is_valid: bool | None = None,
        source: str = "native",
    ):
        self.provider = provider
        self.account = account
        self.available = available
        self.unit = unit
        self.message = message
        self.windows = windows or []
        self.plan = plan
        self.is_valid = is_valid
        self.source = source

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "account": self.account,
            "available": self.available,
            "unit": self.unit,
            "message": self.message,
            "windows": [window.as_dict() for window in self.windows],
            "plan": self.plan,
            "is_valid": self.is_valid,
            "source": self.source,
        }


def _window_ratio(window: QuotaWindow) -> float | None:
    remaining = window.remaining
    total = window.total
    if remaining is not None and total is not None and total > 0:
        return max(0.0, min(1.0, float(remaining) / float(total)))
    if window.percent_used is not None:
        return max(0.0, min(1.0, 1.0 - float(window.percent_used) / 100.0))
    return None


def balance_remaining_ratio(outcome: BalanceOutcome) -> float | None:
    """The share of an account's allowance still left, or None when unknown.

    Multi-window plans report their tightest window (a full weekly window
    cannot be spent when the five-hour window is empty). Bare currency/credit
    balances with no stated ceiling have no ratio, except an explicit ``0``
    which still means exhausted.
    """
    if outcome.is_valid is False:
        return None
    ratios = [ratio for window in outcome.windows if (ratio := _window_ratio(window)) is not None]
    if ratios:
        return min(ratios)
    if outcome.available is not None and outcome.available <= 0:
        return 0.0
    return None


def _is_transient(exc: ProviderError) -> bool:
    """Is this the kind of refusal that time could change?

    Not a per-account answer. A rejected credential, an exhausted allowance,
    a held-back account and a dropped id are all *this account's* business,
    and each already has its own branch in the pool loop; waiting would only
    postpone the same verdict from the same account, which is the one thing
    a wait cannot fix.
    """
    if isinstance(exc, (AuthFailed, ModelGone)):
        return False
    if isinstance(exc, (QuotaExceeded, PolicyBlocked)):
        # Account-scoped: the answer is another account, not a moment.
        return False
    return is_recoverable(exc.status)


class Account:
    """A single upstream account (credential blob + metadata)."""

    def __init__(self, data: dict[str, Any], *, index: int = 0, provider_id: str = "", anonymous: bool = False):
        self.data = data
        self.index = index
        self.provider_id = provider_id
        self.anonymous = anonymous
        self.id = str(data.get("id") or f"{provider_id}-{index}")
        # Set by the refresher when the station rejected the refresh token:
        # the pool stops offering this account until a human logs in again.
        self.needs_login = False
        self.refresh_lock = threading.RLock()
        self.auth_revision = 0
        self.persist_credentials: Callable[[Account, dict[str, Any]], None] | None = None

    @property
    def enabled(self) -> bool:
        """Whether the operator still wants this account used.

        Read from the credential on every access, so a switch lands on the
        running pool without rebuilding it — a rebuild makes fresh accounts,
        and a fresh account has forgotten that its refresh token was refused
        and that it is out of rotation until a human logs in again.

        Only a real ``false`` switches an account off: an entry written by an
        older release has no such key, and a hand-edited value that is not a
        boolean must not read as "off".
        """
        return self.data.get("enabled") is not False

    def commit_credentials(self, changes: dict[str, Any]) -> None:
        """Publish a rotation only after the configured store accepts it."""
        if self.persist_credentials is not None:
            self.persist_credentials(self, changes)
        updated = {**self.data, **changes}
        for key, value in changes.items():
            if value is None:
                updated.pop(key, None)
        self.data = updated

    @property
    def credential(self) -> dict[str, Any]:
        return self.data

    def get(self, key: str, default: Any = None) -> Any:
        value = self.data.get(key)
        return default if value is None else value

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value


def anonymous_account(provider_id: str) -> Account:
    """The placeholder account a keyless lane runs on (no credential in it)."""
    return Account(
        {"id": f"{provider_id}-public"},
        index=0,
        provider_id=provider_id,
        anonymous=True,
    )


_MODELS_TTL_SECONDS = 300

# A station that answers with less than half of what it had is a partial
# answer rather than a station that dropped half its catalogue in one
# instant: a paginated fetch cut short, an error page served with a 200.
# The threshold is pi-free's (`lib/provider-cache.ts` `saveProviderCacheGuarded`),
# and it is a fraction rather than a count because catalogue sizes differ by
# two orders of magnitude between a lane with three models and one with three
# hundred.
MODELS_SHRINK_FRACTION = 0.5


class Provider(ABC):
    """Base class for every API station."""

    id: str = ""
    display_name: str = ""
    # Keyless lanes need no configured account: they are built with a synthetic
    # one whenever the config does not disable them (see build_providers).
    keyless: ClassVar[bool] = False
    # Whether a probe round asks this station about its models by default. A
    # listing that is already the verdict (Kilo's free pool), or one gated on
    # the caller's own credential, has nothing a ping would learn.
    probeable: ClassVar[bool] = False
    # Whether this lane is gated on an authorization this install has to hold
    # (EAC's GitHub authorization). The API labels the row with it, so the
    # settings page can say "needs authorization" before an account exists.
    requires_authorization: ClassVar[bool] = False
    # Seconds an account stays out of rotation after a refusal that named no
    # time of its own. A wrong "wait longer" costs one turn; a wrong "go now"
    # costs a round trip per account on every turn until someone notices.
    quota_hold_seconds: ClassVar[float] = 3600.0
    # The ceiling on a hold the station *did* name a time for. None trusts the
    # station's number without limit. A lane sets one when the station's
    # number is a claim about an allowance the lane cannot verify and a stale
    # hold costs more than a refused request: OpenCode's free tier answers a
    # refusal with an hours-long Retry-After, and one such hold kept a model
    # dark for half an hour after the upstream had started answering again.
    quota_hold_max_seconds: ClassVar[float | None] = None
    # The same question with a different answer: a safety block comes with no
    # time field at all and is not the same event as running out of allowance.
    policy_block_seconds: ClassVar[float] = 1800.0
    # How long to wait before asking the *same* station again, when there is
    # no other account left to ask. Rotating is instant and free; waiting is
    # neither, so this only ever runs once the pool has nothing else to offer.
    backoff_base_seconds: ClassVar[float] = 0.25
    backoff_max_seconds: ClassVar[float] = 8.0
    backoff_retries: ClassVar[int] = 2
    # Where the next turn starts in the account order. A pool that always
    # begins at the first account spends every turn on it, so one account's
    # exhausted allowance for one model becomes the whole lane's answer even
    # though every other account could serve it. Taking turns is what makes
    # the accounts a pool rather than a primary and its shadows.
    rotate_accounts: ClassVar[bool] = True
    max_concurrency: ClassVar[int] = 2

    def __init__(
        self,
        client: httpx.Client,
        accounts: list[Account],
        options: dict[str, Any] | None = None,
    ):
        self.client = client
        self.accounts = accounts
        self.options = options or {}
        self._lock = threading.Lock()
        self._models_cache: list[str] | None = None
        self._restored_specs: dict[str, ModelSpec] = {}
        self._models_expires_at = 0.0
        self._models_shrunk = False
        self.catalog_failed = False
        self.catalog_authoritative = False
        self.catalog_error: str | None = None
        self.catalog_diagnostic: dict[str, Any] | None = None
        self._catalog_started_at = 0.0
        self.catalog_last_success: float | None = None
        self.catalog_retry_at = 0.0
        self.catalog_source = "fallback"
        self.cooler = AccountCooler()
        self.admission = ProviderAdmission({"max_concurrency": self.max_concurrency, **(self.options.get("admission") or {})})
        # The id the next turn starts after, per lane: advanced once a turn has
        # been served, so the pool takes turns instead of always starting over.
        self._rotation_cursor: str | None = None
        self._rotation_lock = threading.Lock()
        # Optional read of cached balance outcomes (never queried on the turn
        # hot path): attached by the registry when a credits service exists.
        self.balance_reader: Callable[[str], list[BalanceOutcome]] | None = None
        # The placeholder a keyless lane falls back to when every configured
        # account is switched off; built once, on first need.
        self._public_account: Account | None = None
        # Bumped by invalidate_catalog(); a read that began before the bump
        # must not publish what it learned.
        self._catalog_epoch = 0
        self._epoch_lock = threading.Lock()

    # -- credentials ------------------------------------------------------ #
    @classmethod
    def check_account(cls, data: dict[str, Any]) -> None:
        """Refuse a credential blob this lane could not use, before it reaches the config.

        ``config.json`` is the credential store, so an account that lands there
        is one the gateway has already promised to serve. A lane that discards
        a blob when the pool is built must say so *here*: an "add account" save
        that reports a credential the pool just threw away is telling the
        operator something untrue about their own gateway.

        The default trusts the caller, and deliberately so. Most lanes never
        look at a blob until they are asked to use it, and the lane is a better
        judge than a guess made from the outside. Only a lane that drops
        unusable credentials overrides this — raising ``ValidationError`` with
        the same sentence the pool would have given.
        """

    def enabled(self) -> bool:
        return bool(self.accounts)

    def active_accounts(self) -> list[Account]:
        """The accounts anything may still ask: the ones the operator left on.

        A switched-off account is not a missing one — it keeps its place in
        the pool, so the lane stays listed and the switch stays reachable, and
        nothing reaches the station on its behalf.

        A keyless lane whose configured accounts are all switched off serves
        from its own free pool instead, exactly as it would with none
        configured: the switch turns off credentials, not the lane's keyless
        access.
        """
        active = [account for account in self.accounts if account.enabled]
        if active or not self.keyless:
            return active
        if self._public_account is None:
            self._public_account = anonymous_account(self.id)
        return [self._public_account]

    def fallback_models(self) -> list[str]:
        return []

    @property
    def cached_model_count(self) -> int | None:
        """Known model count, without performing discovery or acquiring its lock."""
        cached = self._models_cache
        return len(cached) if cached is not None else None

    def cached_model_ids(self) -> list[str]:
        """Read the last catalogue without starting discovery or taking its lock."""
        return list(self._models_cache or [])

    def record_catalog_failure(self, exc: Exception | None = None) -> None:
        """Snapshot the failure before another account's success replaces HTTP diagnostics."""
        observed = None
        if isinstance(self.client, NetworkClient):
            observed = next((row for row in self.client.diagnostics() if row["operation"] == "catalog" and row["at"] >= self._catalog_started_at), None)
        self.catalog_failed = True
        self.catalog_diagnostic = catalog_failure(exc, observed)
        self.catalog_error = self.catalog_diagnostic["kind"]
        logger.warning(
            "%s: model catalogue failed (%s; HTTP %s; host %s)",
            self.id,
            self.catalog_error,
            self.catalog_diagnostic["status"] or "unknown",
            self.catalog_diagnostic["host"] or "unknown",
        )

    def models(self) -> list[str]:
        if self.accounts and not self.active_accounts():
            # Every credential this lane holds is switched off, so nothing can
            # serve an id and none may be advertised. A lane with no account at
            # all keeps its old answer (an embedder's fallback list), which is
            # a different situation: nobody switched anything off.
            return []
        now = time.time()
        cached = self._models_cache
        if cached is not None and now < max(self._models_expires_at, self.catalog_retry_at):
            return list(cached)
        with self._lock:
            if self._models_cache is not None and time.time() < max(self._models_expires_at, self.catalog_retry_at):
                return list(self._models_cache)
            epoch = self._catalog_epoch
            previous = self._models_cache
            while True:
                self.catalog_failed = False
                self.catalog_authoritative = False
                self.catalog_error = None
                self.catalog_diagnostic = None
                self._catalog_started_at = time.time()
                try:
                    with operation("catalog"):
                        fetched = self.fetch_models()
                except Exception as exc:  # noqa: BLE001 - model discovery is best-effort
                    self.record_catalog_failure(exc)
                    fetched = previous or []
                if epoch == self._catalog_epoch:
                    break
                # The accounts that may answer changed while this read was in
                # flight (one was switched off), so what it learned describes a
                # set that no longer exists. Ask the accounts that are on now.
                epoch = self._catalog_epoch
                previous = self._models_cache
            if self.catalog_failed and previous is not None:
                fetched = previous
            fresh = _dedupe(fetched or [])
            if not fresh and not self.catalog_authoritative:
                # Nothing came back at all. That already has an answer — the
                # lane's own list — and it is never held back by the guard
                # below, because a static list is not a shrunk answer.
                fresh = _dedupe(self.fallback_models())
                self._models_shrunk = False
            elif previous and len(fresh) < len(previous) * MODELS_SHRINK_FRACTION:
                fresh, self._models_shrunk = self._refuse_shrink(previous, fresh)
            else:
                self._models_shrunk = False
            self._models_cache = fresh
            if self.catalog_failed:
                if self.catalog_diagnostic is None:
                    self.record_catalog_failure()
                self.catalog_retry_at = time.time() + 30.0
                self._models_expires_at = self.catalog_retry_at
                self.catalog_source = "cache" if previous is not None else "fallback"
            else:
                if fetched or self.catalog_authoritative:
                    self.catalog_last_success = time.time()
                self.catalog_retry_at = 0.0
                self._models_expires_at = time.time() + _MODELS_TTL_SECONDS
                self.catalog_source = "live" if fetched or self.catalog_authoritative else "fallback"
            return list(self._models_cache)

    def _refuse_shrink(self, previous: list[str], fresh: list[str]) -> tuple[list[str], bool]:
        """Keep a catalogue that came back halved — once.

        A fetch that succeeds with a fraction of the ids is a partial answer
        more often than it is a station dropping half its catalogue in an
        instant: a paginated listing cut short, an error page served with a
        200. Refusing to overwrite costs one stale cycle.

        But only one. Asked an entire TTL later and it said the same thing,
        so the shrink is the station's own answer, and holding a catalogue of
        ids that no longer exist is its own bug — every one of them then
        fails at the wire instead of being absent from the list.
        """
        if self._models_shrunk:
            logger.warning(
                "%s: the catalogue stayed at %d of %d models a full cycle later; accepting it as the station's own answer",
                self.id,
                len(fresh),
                len(previous),
            )
            return fresh, False
        logger.warning(
            "%s: the catalogue came back at %d of %d models (likely a partial answer); keeping what we had until the next cycle",
            self.id,
            len(fresh),
            len(previous),
        )
        return previous, True

    def fetch_models(self) -> list[str]:
        """Optionally discover models from the upstream; default: none."""
        return []

    def invalidate_catalog(self) -> None:
        """Forget what was learned about the models, so the next read asks again.

        Called when the accounts that may answer changed under a live lane (one
        was switched off): the cached listing still describes the accounts that
        were asked, and a row nobody can serve is worse than no row.

        Deliberately not under ``_lock``: a catalogue read holds that lock
        across its upstream requests, and a switch must not wait behind one. A
        read that was already in flight notices the bump and asks again.
        """
        with self._epoch_lock:
            self._catalog_epoch += 1
        self._models_cache = None
        self._restored_specs = {}
        self._models_expires_at = 0.0
        self._models_shrunk = False
        self.catalog_failed = False
        self.catalog_authoritative = False
        self.catalog_error = None
        self.catalog_diagnostic = None
        self.catalog_retry_at = 0.0

    def specs(self) -> dict[str, ModelSpec]:
        """What each advertised id can do; see :mod:`hoshimi.core.catalog`.

        The default is deliberately inert: a station with no capability table
        gets `reasoning=False`, so the effort policy leaves its bodies alone
        and whatever the caller sent reaches the upstream unchanged.

        The two facts a flat listing cannot say — whether the model reasons and
        whether it takes images — are then filled from models.dev, which never
        touches a spec that a table already spoke for
        (:mod:`hoshimi.core.modelsdev`).
        """
        return {model_id: enrich_spec(default_spec(model_id, self.id)) for model_id in self.models()}

    # -- chat ------------------------------------------------------------- #
    @abstractmethod
    def stream_raw(self, account: Account, model: str, body: dict[str, Any]) -> Iterator[dict[str, Any]]:
        """Yield normalized chunks using one specific account."""

    def _stream_candidates(self, model: str) -> list[Account]:
        """The accounts a turn may run on, in order.

        The default is the whole pool. A provider that routes several stations
        (see the aggregator lane) narrows this to the accounts that actually
        advertise the requested model.
        """
        return self.active_accounts()

    def model_account_ids(self, model: str) -> list[str]:
        """Ids of the enabled accounts that may serve ``model`` (empty for an anonymous pool)."""
        candidates = self._stream_candidates(model)
        return [account.id for account in candidates if account.enabled and not account.anonymous]

    def stream(self, model: str, body: dict[str, Any], *, on_route: RouteCallback | None = None) -> Iterator[dict[str, Any]]:
        """Yield normalized chunks, rotating accounts on quota/auth errors."""
        return self.stream_using(model, body, self.stream_raw, on_route=on_route)

    def messages_endpoint(self, account: Account, model: str, *, count_only: bool = False) -> str | None:
        """Return an account's native Messages URL, or require translation."""
        return None

    def messages_headers(self, account: Account, model: str) -> dict[str, str]:
        """Supply upstream credentials for a supported native Messages endpoint."""
        return {}

    def public_model_id(self, key: str) -> str:
        """The id the catalogue advertises for the lane's model ``key``.

        Identity by default. A lane whose listing names each model publishes
        that name instead (the public-name layer in
        :mod:`hoshimi.core.model_names` resolves collisions).
        """
        return key

    def upstream_model_key(self, requested: str) -> str:
        """The lane's key for a requested model (its public id or a raw key)."""
        keys = self.models()
        if requested in keys:
            return requested
        for key in keys:
            if self.public_model_id(key) == requested:
                return key
        return requested

    def request_extensions(self, account: Account) -> dict[str, Any]:
        """Per-request transport hints, by the account the request will use.

        Empty by default: a lane asks for no transport in particular and the
        shared client picks its own. A lane whose anonymous requests only pass
        over one client stack asks for it here, so every request it makes on
        that account — inference and discovery alike — takes the same one,
        instead of only the paths that remembered to.
        """
        return {}

    def stream_using(
        self,
        model: str,
        body: dict[str, Any],
        send: Callable[[Account, str, dict[str, Any]], Iterator[dict[str, Any]]],
        *,
        candidates: list[Account] | None = None,
        on_route: RouteCallback | None = None,
        cancel: threading.Event | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Share credential rotation and retry policy between inference protocols.

        ``on_route(provider_id, account_id, attempt)`` is told which account
        answered, when that attempt yields its *first* chunk — not when it is
        picked — so a turn that rotated past a refusal reports the account
        that actually served it, and ``attempt`` counts every account asked
        (including another pass after a backoff). It observes; the chunks are
        untouched.

        Every candidate that advertises the model is asked before the turn
        fails: the pool is its own ceiling, and there is no configured count to
        cut it short — a ceiling would report "every account is limited" while
        an unasked account still had allowance. A refusal that names one
        account — an exhausted allowance, a rejected credential, a safety
        block — moves on to the next account at once, and a limit that named a
        single model holds only that account for that model, so the account
        keeps serving every other id.
        """
        candidates = self._stream_candidates(model) if candidates is None else candidates
        # A caller that named its own candidates (the native Messages route)
        # still cannot reach an account the operator switched off.
        candidates = [account for account in candidates if account.enabled]
        if not candidates:
            if self.accounts and not any(account.enabled for account in self.accounts):
                # The lane has credentials; the operator switched them off. Saying
                # "no accounts configured" would send them to add one they have.
                # A lane with accounts on that simply has no candidate for this
                # id keeps the sentence it always gave.
                raise ProviderError(401, f"Every account of provider {self.id!r} is switched off.")
            raise ProviderError(401, f"No accounts configured for provider {self.id!r}.")
        candidates = self._prioritize_by_balance(self._rotated(candidates))

        tried: set[str] = set()
        refreshed: set[str] = set()
        last_error: ProviderError | None = None
        attempts = len(candidates)
        emitted = False
        retries_left = self.backoff_retries
        asked = 0

        while True:
            account = self._pick_account(tried, candidates, model=model)
            if account is None:
                # The pool has nothing left to ask. A transient refusal is
                # the one answer that time can change, so the pool gets
                # another pass — but only one that has emitted nothing yet:
                # once content has gone out, a second answer would arrive as
                # a duplicate.
                if emitted or last_error is None or retries_left <= 0 or not _is_transient(last_error) or self._nothing_returns_soon(candidates, model):
                    break
                # Attempt 0 on the first retry, so the ceiling doubles
                # upward rather than a later retry waiting out less than an
                # earlier one.
                attempt = self.backoff_retries - retries_left
                retries_left -= 1
                self._backoff(attempt, last_error)
                tried.clear()
                account = self._pick_account(tried, candidates, model=model)
                if account is None:
                    break
            elif len(tried) >= attempts:
                break
            tried.add(account.id)
            iterator: Iterator[dict[str, Any]] | None = None
            admitted = False
            try:
                try:
                    self.admission.acquire((account.id, model), cancel=cancel)
                except AdmissionCancelled:
                    error = ProviderError(499, f"{self.id}: request cancelled while waiting for provider capacity")
                    error.code = "cancelled"
                    error.should_retry = False
                    raise error from None
                except AdmissionDelayed as delay:
                    error = RequestThrottled(429, f"{self.id}: waiting for provider capacity", retry_after=delay.seconds)
                    error.should_retry = False
                    raise error from None
                admitted = True
                if self.cooler.blocked(self.id, account.id, model=model):
                    continue
                # Consume lazily; quota errors can also surface mid-stream.
                asked += 1
                trace = current_trace.get()
                if trace is not None:
                    trace.route = {"provider": self.id, "account": account.id, "attempt": asked}
                revision = account.auth_revision
                iterator = send(account, model, body)
                answered = False
                while True:
                    try:
                        with operation("inference"):
                            chunk = next(iterator)
                    except StopIteration:
                        break
                    emitted = True
                    if not answered:
                        answered = True
                        # The turn is served here, so the next one starts after
                        # this account: a pool that always began at the first
                        # account would make one account's refusal the lane's.
                        self._advance_rotation(account.id)
                        if on_route is not None:
                            on_route(self.id, account.id, asked)
                    yield chunk
                return
            except ModelSaturated as exc:
                # The model, not the account: every candidate meets the same
                # wall, so standing the pool down is both faster and the true
                # answer. Rotating would end as "every account is limited",
                # which is slower and untrue.
                self.defer_failure(account, model, exc)
                raise
            except ProviderError as exc:
                last_error = exc
                stop = emitted or exc.should_retry is False
                if isinstance(exc, RequestThrottled):
                    if admitted and exc.capacity:
                        # The station is busy, not this account: a wait is the
                        # answer, and the account is not held out of rotation.
                        self.defer_failure(account, model, exc)
                    if stop:
                        raise
                    if not exc.capacity:
                        # One account is out of allowance for *this* id while
                        # every other id still serves there, so the pool moves
                        # on and holds it for this model alone — or, when the
                        # station named the whole account, for every id.
                        self.defer_failure(account, model, exc)
                        self.cooler.hold(self.id, account.id, self._hold_seconds(exc), reason="rate_limited", model=model if exc.scope == "account_model" else "")
                        continue
                    # Capacity pressure on the station itself: waiting is the
                    # answer, so the account is re-offered after a backoff
                    # rather than dropped from this turn.
                    if retries_left <= 0:
                        raise
                    if exc.retry_after is not None and exc.retry_after > self.admission.timeout:
                        raise
                    retries_left -= 1
                    tried.discard(account.id)
                    continue
                if isinstance(exc, PolicyBlocked):
                    # Account-scoped, and the credential is not the problem:
                    # rotate, do not renew, and hold the account back or the
                    # next turn picks it first and burns the same round again.
                    self.cooler.hold(self.id, account.id, self.policy_block_seconds, reason="policy_blocked")
                    if stop:
                        raise
                    continue
                if isinstance(exc, AuthFailed):
                    if stop:
                        raise  # A second account would duplicate the partial answer.
                    # Account-scoped by definition: the credentials are what
                    # failed, so renewal or another account is the answer.
                    if account.id not in refreshed:
                        refreshed.add(account.id)
                        if self._try_refresh(account, expected_revision=revision):
                            tried.discard(account.id)
                    continue
                if isinstance(exc, QuotaExceeded):
                    # Account-scoped on a free lane: this account is out of
                    # allowance and the next one may not be. Hold it for as
                    # long as the station said — or for the fallback when it
                    # said nothing, which is the usual case.
                    #
                    # The header is asked first: `Retry-After` is the standard
                    # spelling of this answer, the prose is a station's own
                    # dialect, and where both exist the standard one is the
                    # one the operator actually configured.
                    self.defer_failure(account, model, exc)
                    if stop:
                        raise
                    continue
                if stop:
                    raise
                if isinstance(exc, ModelGone):
                    # Id-scoped: keep asking, because a station with a
                    # per-account catalogue may still carry it for someone else.
                    continue
                # Everything else is judged by the status table: a 4xx about
                # the caller's own request fails identically on every account,
                # so burning the pool on it only makes the refusal slower.
                if not is_recoverable(exc.status):
                    break
                if exc.retry_after is not None:
                    self.admission.defer(None, exc.retry_after)
                    if exc.retry_after > self.backoff_max_seconds:
                        raise
                continue
            finally:
                close = getattr(iterator, "close", None)
                try:
                    if close is not None:
                        close()
                finally:
                    if admitted:
                        self.admission.release()

        summary = self._hold_summary(candidates, model, last_error)
        if summary is not None:
            raise summary
        if last_error is not None:
            raise last_error
        raise ProviderError(502, f"Provider {self.id!r} exhausted all accounts.")

    def _hold_summary(self, candidates: list[Account], model: str, last_error: ProviderError | None) -> QuotaExceeded | None:
        """The truthful answer when holds, not accounts, are why nothing was asked.

        A hold is the pool's own memory of "not this account, not until then".
        When that memory is the whole reason the turn ended — every account
        that could be asked is held for this id — the caller needs the id and
        its reset moment, not one account's phrasing of the same sentence. The
        id is named because it is the actionable part: every *other* model on
        this lane still serves, so a message that says only "this model" sends
        the caller looking in the wrong place. An account-wide hold (one that
        named no model) is reported as the account's business, not blamed on
        whichever id happened to be asked.

        Nothing else is summarised: a failure from a request the station
        rejected on its merits, or one account's capacity answer, is reported
        exactly as it came.
        """
        if last_error is not None and (last_error.capacity or not isinstance(last_error, (QuotaExceeded, RequestThrottled))):
            return None
        held = [row for row in self.cooler.snapshot() if row["provider"] == self.id and row["reason"] == "rate_limited" and row.get("model", model) == model]
        pool = {account.id for account in candidates if not account.needs_login}
        mine = [row for row in held if row["account"] in pool]
        # Only when *every* account this turn could have asked is held for this
        # id: a pool with a login still owed is not out of allowance, it is
        # short of accounts, and saying so is somebody else's job.
        if not pool or {row["account"] for row in mine} != pool:
            return None
        seconds = min(row["seconds_left"] for row in mine)
        minutes = round(seconds / 60)
        if all(row.get("model") for row in mine):
            message = f"{self.id}: every account is out of allowance for {model}, which resets in {minutes} min"
        else:
            message = f"{self.id}: every account is cooling down, which resets in {minutes} min"
        error = QuotaExceeded(429, message, retry_after=seconds)
        if last_error is not None:
            # The stations' own reading of why — a business code, a type name —
            # is what callers key on, so the summary carries it rather than
            # replacing it with a sentence of ours.
            error.detail.update(last_error.detail)
            error.scope = last_error.scope
        return error

    def defer_failure(self, account: Account, model: str, exc: ProviderError) -> None:
        """Share failure holds with transports that must forward original bytes."""
        if isinstance(exc, QuotaExceeded):
            held = exc.retry_after if exc.retry_after is not None else parse_reset_after(exc.body)
            self.cooler.hold(
                self.id, account.id, self._capped(self.quota_hold_seconds if held is None else held), reason="rate_limited", model=model if exc.scope == "account_model" else ""
            )
        elif isinstance(exc, (RequestThrottled, ModelSaturated)):
            scope = "model" if isinstance(exc, ModelSaturated) else exc.scope
            key = {"provider": None, "account": (account.id, ""), "model": ("", model)}.get(scope, (account.id, model))
            self.admission.defer(key, self._capped(exc.retry_after if exc.retry_after is not None else 1.0))

    def _hold_seconds(self, exc: ProviderError) -> float:
        """How long a limited account stays out: what the station said, or the fallback.

        The header is asked first, then the prose's own reset time; a station
        that named neither gets the conservative fallback, because a wrong
        "wait longer" costs one turn and a wrong "go now" costs a round trip
        per account on every turn until someone notices.
        """
        declared = exc.retry_after if exc.retry_after is not None else parse_reset_after(exc.body)
        return self._capped(self.quota_hold_seconds if declared is None else declared)

    def _capped(self, seconds: float) -> float:
        """A hold shortened to the lane's ceiling, when it set one.

        Only the station's declared wait and the fallback are capped; a
        `ModelSaturated` stand-down with a short number keeps it, and a lane
        with no ceiling sees its number unchanged.
        """
        if self.quota_hold_max_seconds is None:
            return seconds
        return min(seconds, self.quota_hold_max_seconds)

    def _rotated(self, candidates: list[Account]) -> list[Account]:
        """The candidates in turn order, starting after the last account that served."""
        if not self.rotate_accounts:
            return list(candidates)
        with self._rotation_lock:
            cursor = self._rotation_cursor
        start = next((index for index, account in enumerate(candidates) if account.id == cursor), None)
        if start is None:
            return list(candidates)
        return candidates[start + 1 :] + candidates[: start + 1]

    def _advance_rotation(self, account_id: str) -> None:
        """Remember where this turn ended, so the next one begins elsewhere."""
        with self._rotation_lock:
            self._rotation_cursor = account_id

    def _prioritize_by_balance(self, rotated: list[Account]) -> list[Account]:
        """Stable-sort an already-rotated pool by remaining allowance tier and ratio.

        Buckets: 0 = known positive ratio (higher ratio first), 1 = ratio unknown
        (never treated as 0), 2 = known exhausted (ratio 0). Python's stable sort
        keeps the rotated order inside equal buckets, so equal ratios still take
        turns via ``_rotation_cursor``.
        """
        reader = self.balance_reader
        if reader is None or len(rotated) < 2:
            return rotated
        try:
            rows = {row.account: row for row in reader(self.id)}
        except Exception as exc:  # noqa: BLE001 - balance hints are best-effort
            logger.debug("%s: balance read for account order failed: %s", self.id, exc)
            return rotated

        def key(account: Account) -> tuple[int, float]:
            outcome = rows.get(account.id)
            ratio = balance_remaining_ratio(outcome) if outcome is not None else None
            if ratio is None:
                return (1, 0.0)
            if ratio <= 0.0:
                return (2, 0.0)
            return (0, -round(ratio, 6))

        return sorted(rotated, key=key)
    def _backoff(self, attempt: int, exc: ProviderError) -> None:
        """Wait before asking the same station again.

        The station's own number wins where it gave one — `Retry-After` is
        the standard spelling of "not now", and the reset time in the prose
        is a dialect of it. Long waits are returned to the caller: parking for
        an hour is less useful than a failure the caller can route
        elsewhere, and the header is a claim about the station's own limiter
        rather than a licence to block a caller's turn.

        Without one, the wait is full jitter — `uniform(0, base * 2**attempt)`,
        itself capped. Jitter because a fleet of clients backing off in step
        is the thundering herd the retry was meant to escape, and the base
        is small because this runs only once the pool has nothing else.
        """
        declared = exc.retry_after
        if declared is None:
            declared = parse_reset_after(exc.body)
        if declared is not None:
            if declared > self.backoff_max_seconds:
                raise exc
            delay = declared
        else:
            ceiling = min(self.backoff_max_seconds, self.backoff_base_seconds * (2**attempt))
            delay = random.uniform(0.0, ceiling)
        if delay > 0:
            time.sleep(delay)

    def _pick_account(self, exclude: set[str], candidates: list[Account] | None = None, *, model: str = "") -> Account | None:
        for account in candidates if candidates is not None else self.active_accounts():
            if account.id in exclude or account.needs_login:
                continue
            if self.cooler.blocked(self.id, account.id, model=model):
                # Held back by a refusal of its own; the pool works from the
                # accounts that have not just said no.
                continue
            return account
        return None

    def _nothing_returns_soon(self, candidates: list[Account], model: str) -> bool:
        """Is every candidate out for longer than a backoff could wait?

        A hold is a promise about a moment in the future. When that moment is
        past the longest wait the pool would take anyway, a second pass spends
        a round trip to be told what the hold already said — and a station that
        named its reset an hour out would rather have the truthful ``every
        account is out until then`` than a failure from the retry ceiling. A
        short hold is not this: it is worth a second pass, and gets one.
        """
        ceiling = self.backoff_max_seconds
        return all(account.needs_login or self.cooler.remaining(self.id, account.id, model=model) > ceiling for account in candidates)

    # -- refresh ---------------------------------------------------------- #
    def renew_account(self, account: Account, *, expected_revision: int) -> bool:
        """Serialize scheduled and request-driven refreshes of rotating credentials."""
        with account.refresh_lock:
            if account.needs_login:
                return False
            if account.auth_revision != expected_revision:
                return True
            try:
                with operation("token_refresh"):
                    changed = self.refresh_account(account)
            except RefreshTokenRejected:
                account.needs_login = True
                raise
            if changed:
                account.auth_revision += 1
            return changed

    def _try_refresh(self, account: Account, *, expected_revision: int | None = None) -> bool:
        """Renew one account, never letting a station's own failure escape.

        A rejected refresh token is terminal: the account is taken out of
        rotation here, so the next turn does not spend one discovering the
        same fact again.
        """
        try:
            return self.renew_account(account, expected_revision=account.auth_revision if expected_revision is None else expected_revision)
        except RefreshTokenRejected:
            account.needs_login = True
            return False
        except (ProviderError, httpx.HTTPError, ValueError):
            return False

    def refresh_account(self, account: Account) -> bool:
        """Best-effort token refresh. Return True when credentials changed.

        Raise :class:`RefreshTokenRejected` when the station refused the
        refresh token itself; return False for anything worth retrying.
        """
        return False

    # -- credits ---------------------------------------------------------- #
    def claim_daily(self, account: Account) -> ClaimOutcome | None:
        """Claim the daily check-in. None = this station has no such endpoint.

        A station that answers "already claimed today" must still return an
        outcome with status ``CLAIM_ALREADY``, not None — None is reserved for
        lanes that simply do not offer the endpoint at all.
        """
        return None

    def balance_of(self, account: Account) -> BalanceOutcome | None:
        """Query the remaining balance or quota. None = unsupported."""
        return None


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out
