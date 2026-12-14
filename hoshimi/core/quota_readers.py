"""Where an account's allowance is read from, as one explicit chain.

Three readers can answer, in this order of trust, and each lane is served by
the first that knows its station:

1. :class:`LaneReader` — the lane's own ``balance_of``. It speaks that
   station's protocol and is right for the credential the lane signs in with.
2. :class:`ProfileReader` — a documented quota endpoint for a station reached
   by base URL and key (:mod:`hoshimi.core.quota_profiles`).
3. :class:`ProbeReader` — the documented endpoint shapes tried on the station's
   own origin, for one no profile names; what answers is remembered.

The chain used to be the body of ``CreditsService.balance``: a lane's answer,
an ``if`` for the fallback, and a probe call. Naming the readers makes the rule
it actually follows visible — and makes "this lane's endpoint only knows sign
ins, so a pasted key falls through" a property of the reader rather than an
accident of two booleans.

A reader returns ``None`` when it has nothing to say about this account, which
lets the next one try. A lane that answered with a *reason* (a rejected
credential, an unreadable body) is an answer: the chain stops there, because
asking the same station another way would only repeat the refusal.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from hoshimi.core.providers.base import Account, BalanceOutcome, Provider
from hoshimi.core.quota_profiles import origin_of, query_quota
from hoshimi.core.quota_profiles.store import QuotaEndpointStore


class QuotaReader(Protocol):
    """One source that may know an account's allowance."""

    def read(self, provider_id: str, provider: Provider, account: Account) -> BalanceOutcome | None:
        """The allowance this reader knows, or ``None`` to let the next one try."""
        ...


@dataclass(frozen=True)
class LaneReader:
    """The lane's own endpoint, for the credential the lane signs in with.

    A row with no number and no window is the lane saying "not for this
    credential" — MiniMax's sign-in endpoint answers 401 to a pasted
    ``sk-cp-`` key, which is the case this rule exists for — so it hands over
    to the next reader rather than ending the chain with a refusal.
    """

    def read(self, provider_id: str, provider: Provider, account: Account) -> BalanceOutcome | None:
        outcome = provider.balance_of(account)
        if outcome is None or (outcome.available is None and not outcome.windows):
            return None
        return outcome


def account_base_url(provider: Provider, account: Account) -> str:
    """The station this account is pointed at.

    The account's own address decides it: the ``openai`` lane is one lane with a
    default host, and every account on it may point somewhere else — a Zhipu
    key, a MiniMax key. The lane's address is only what an account inherits
    when it names none.
    """
    return str(account.get("base_url") or getattr(provider, "base_url", "") or (provider.options or {}).get("base_url") or "").strip()


def account_key(account: Account) -> str:
    """The credential to send: the same three field names every keyed adapter reads."""
    return next((str(account.get(name, "")).strip() for name in ("api_key", "access_token", "token") if str(account.get(name, "")).strip()), "")


@dataclass
class ProfileReader:
    """A documented quota endpoint, for a station reached by base URL and key."""

    store: QuotaEndpointStore | None = None

    def read(self, provider_id: str, provider: Provider, account: Account) -> BalanceOutcome | None:
        base_url, key = account_base_url(provider, account), account_key(account)
        if not base_url or not key:
            return None
        origin = origin_of(base_url)
        known = self.store.known(origin) if self.store is not None else {}
        configured = account.get("quota") if isinstance(account.get("quota"), dict) else None
        reading = query_quota(
            provider.client,
            provider=provider_id,
            account=account.id,
            base_url=base_url,
            key=key,
            configured=configured,
            known_endpoints=known,
            allow_probe=True,
        )
        if reading is None:
            if known and self.store is not None:
                # What was remembered no longer answers; probe again next round.
                self.store.forget(origin)
            return None
        if not reading.windows and reading.message:
            # Asked, and did not answer — a refusal, a transport failure, an
            # unreadable body. That is a row with a reason on it, not an absence.
            return BalanceOutcome(provider_id, account.id, None, message=reading.message, source=reading.source or "profile")
        if reading.source == "probe" and reading.endpoint and self.store is not None:
            self.store.remember(origin, reading.endpoint)
        return _outcome(provider_id, account, reading)


def _outcome(provider_id: str, account: Account, reading: Any) -> BalanceOutcome:
    from hoshimi.core.providers.base import QuotaWindow

    return BalanceOutcome(
        provider_id,
        account.id,
        reading.available,
        unit=reading.unit,
        message=reading.message,
        windows=[QuotaWindow(**window) for window in reading.windows],
        plan=reading.plan,
        is_valid=reading.is_valid,
        source=reading.source,
    )


def read_quota(readers: list[QuotaReader], provider_id: str, provider: Provider, account: Account) -> BalanceOutcome | None:
    """The first reader with something to say, in the order given."""
    for reader in readers:
        outcome = reader.read(provider_id, provider, account)
        if outcome is not None:
            return outcome
    return None
