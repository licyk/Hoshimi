"""Daily check-in and balance: what each station still has, and taking today's free credits."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from hoshimi.api.deps import ServicesDep
from hoshimi.core.credits import BALANCE_STALE_AFTER_SECONDS
from hoshimi.core.quota import QUOTA
from hoshimi.core.record import Record

router = APIRouter(prefix="/v1", tags=["credits"])


class BalanceRow(Record):
    provider: str
    account: str
    available: int | None = None
    unit: str = "credits"
    message: str = ""


class CheckinState(Record):
    """The daily sweep's own memory: whether today has already run, and how it went."""

    last_date: str = ""
    last_result: str = ""
    last_at: float = 0.0
    auto_checkin: bool = True


class CheckinRecord(Record):
    """One station/account outcome of a check-in round, as the history keeps it.

    ``at`` is an ISO local datetime; ``date`` is the station day (UTC+8) the
    round ran for. ``ok`` is true for ``claimed`` and ``already`` — the day
    is covered either way — and ``message`` is the station's short answer or
    the status itself.
    """

    at: str
    date: str
    provider: str
    account: str
    ok: bool
    message: str = ""
    status: str = ""
    credits: int = 0


class CheckinHistory(Record):
    items: list[CheckinRecord] = Field(default_factory=list)


def checkin_record(row: dict[str, Any]) -> CheckinRecord:
    """One row of :meth:`CheckinStore.history` as the API returns it."""
    return CheckinRecord.model_validate({**row, "at": datetime.fromtimestamp(row["at"]).astimezone().isoformat(timespec="seconds")})


class CooledAccount(Record):
    """One account held out of rotation, with the refusal that held it.

    `reason` is one of `rate_limited` / `policy_blocked` — a name the gateway
    chose, never the station's body, so this record stays free of anything a
    credential could leak.
    """

    provider: str
    account: str
    reason: str = ""
    seconds_left: float = 0.0


class BalanceReport(Record):
    rows: list[BalanceRow] = Field(default_factory=list)
    checkin: CheckinState = Field(default_factory=CheckinState)
    # When the balances were last read, and whether that is old enough to say
    # so. A page open reads the timer's snapshot, so the number it shows has a
    # time beside it instead of looking freshly measured.
    balances_at: float = 0.0
    balances_stale: bool = True
    # Quota read off the responses the gateway was sending anyway — no extra
    # round trip, and available even on a station with no balance endpoint.
    passive: list[PassiveQuota] = Field(default_factory=list)
    # Accounts a station has told us to stop offering, and for how much
    # longer. Without this the table is invisible: a caller sees a lane that
    # is suddenly down to half its accounts and has no way to ask why.
    cooled: list[CooledAccount] = Field(default_factory=list)


class PassiveCounters(Record):
    """What the station's answers say about the connection: counts, never bodies."""

    responses: int = 0
    auth_failures: int = 0
    rate_limited: int = 0
    server_errors: int = 0
    quota_header_drift: int = 0


class PassiveQuota(Record):
    """One provider's remaining allowance, and the headers it was kind enough to send.

    `source` is a header *name*, never a value — this record is safe to return
    from a diagnostics endpoint precisely because it holds no credential.
    `stale` marks a reading past the five minutes it is worth, so a client can
    show the number without implying it is still true.
    """

    provider: str
    remaining: float | None = None
    limit: float | None = None
    percent: int | None = None
    source: str = ""
    updated_at: float = 0.0
    stale: bool = False
    counters: PassiveCounters = Field(default_factory=PassiveCounters)


def passive_quota(row: dict[str, Any]) -> PassiveQuota:
    """One row of :meth:`QuotaStore.snapshot` as the API returns it."""
    return PassiveQuota(
        provider=row["provider"],
        remaining=row["remaining"],
        limit=row["limit"],
        percent=row["percent"],
        source=row["source"],
        updated_at=row["updated_at"],
        stale=row["stale"],
        counters=PassiveCounters(**row["counters"]),
    )


class ClaimRequest(BaseModel):
    """An on-demand claim round: nothing means "every provider"."""

    provider: str | None = None


class ClaimRow(Record):
    provider: str
    account: str
    status: str
    credits: int = 0
    covers_today: bool = False
    message: str = ""


class ClaimReport(Record):
    last_date: str = ""
    last_result: str = ""
    last_at: float = 0.0
    rows: list[ClaimRow] = Field(default_factory=list)


class BalanceRequest(BaseModel):
    """An on-demand balance round: nothing means "every provider"."""

    provider: str | None = None


class BalanceRefreshReport(Record):
    """What one balance round read, and when."""

    rows: list[BalanceRow] = Field(default_factory=list)
    at: float = 0.0


@router.get("/credits", operation_id="get_credits")
def get_credits(services: ServicesDep, provider: str | None = None) -> BalanceReport:
    """The balances read last, for every account that can answer.

    Read-only and local on purpose: a page that opens on every visit must not
    cost every station a round trip. The timer keeps this warm, and
    ``POST /credits/refresh`` is how a caller asks the stations again.
    """
    # The switch is settings, not the credits service, so it travels even on an install
    # with no check-in thread at all.
    report = BalanceReport(checkin=CheckinState(auto_checkin=services.settings.auto_checkin))
    report.passive = [passive_quota(row) for row in QUOTA.snapshot() if provider is None or row["provider"] == provider]
    report.cooled = [
        CooledAccount(provider=row["provider"], account=row["account"], reason=row["reason"], seconds_left=row["seconds_left"])
        for lane in services.registry.providers.values()
        for row in lane.cooler.snapshot()
        if provider is None or row["provider"] == provider
    ]
    if services.credits is None:
        return report
    doc = services.credits.store.doc
    # An embedder (or a test) may supply a credits service without the timer;
    # it then answers from the stations directly, as this route always did.
    if hasattr(services.credits, "balance_snapshot"):
        balances, at = services.credits.balance_snapshot(provider)
    else:
        balances, at = services.credits.balance(provider), time.time()
    report.rows = [
        BalanceRow(provider=row.provider, account=row.account, available=row.available, unit=row.unit, message=row.message)
        for row in balances
    ]
    report.balances_at = at
    report.balances_stale = at <= 0.0 or time.time() - at > BALANCE_STALE_AFTER_SECONDS
    report.checkin = CheckinState(
        last_date=doc.last_date,
        last_result=doc.last_result,
        last_at=doc.last_at,
        auto_checkin=services.settings.auto_checkin,
    )
    return report


@router.post("/credits/refresh", operation_id="refresh_credits")
def refresh_credits(services: ServicesDep, body: BalanceRequest | None = None) -> BalanceRefreshReport:
    """Ask the stations what each account still has, now.

    Serial, like every other round here: stations throttle a parallel burst far
    harder than a slow, honest sweep. A station with no balance endpoint is
    simply not asked, and keeps whatever row it had.
    """
    if services.credits is None:
        return BalanceRefreshReport()
    request = body or BalanceRequest()
    if hasattr(services.credits, "refresh_balances"):
        rows, at = services.credits.refresh_balances(request.provider)
    else:
        rows, at = services.credits.balance(request.provider), time.time()
    return BalanceRefreshReport(
        rows=[BalanceRow(provider=row.provider, account=row.account, available=row.available, unit=row.unit, message=row.message) for row in rows],
        at=at,
    )


@router.get("/credits/checkins", operation_id="list_checkins")
def list_checkins(
    services: ServicesDep,
    provider: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> CheckinHistory:
    """Check-in outcomes (daily rounds and on-demand claims), newest first; kept 365 days."""
    if services.credits is None:
        return CheckinHistory()
    return CheckinHistory(items=[checkin_record(row) for row in services.credits.store.history(provider, limit)])


@router.post("/credits/claim", operation_id="claim_credits")
def claim_credits(services: ServicesDep, body: ClaimRequest | None = None) -> ClaimReport:
    """Renew today's free credits (stations answer "already" on a second try)."""
    if services.credits is None:
        return ClaimReport()
    request = body or ClaimRequest()
    outcomes = services.credits.claim(request.provider)
    doc = services.credits.store.doc
    return ClaimReport(
        last_date=doc.last_date,
        last_result=doc.last_result,
        last_at=doc.last_at,
        rows=[
            ClaimRow(provider=o.provider, account=o.account, status=o.status, credits=o.credits, covers_today=o.covers_today, message=o.message)
            for o in outcomes
        ],
    )
