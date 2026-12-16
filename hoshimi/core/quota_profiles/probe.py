"""Find a quota endpoint on a station no profile names.

A relay station is an OpenAI-compatible deployment of something else's
software, and those deployments overwhelmingly agree on where the account's
numbers live. This tries the documented shapes against the operator's own
origin — nothing else — and keeps the first one that answers with a JSON body
carrying a field the reader recognises.

The bar is deliberately higher than "HTTP 200": a station that answers every
unknown path with its landing page, or with ``{}``, must not be mistaken for
one that reports a balance. A candidate is accepted only when the body parses
as JSON *and* a recognised balance field is present, so a false positive costs
nothing but a false negative is preferred to a wrong number.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from hoshimi.core.quota_profiles.extract import guess_windows, number
from hoshimi.core.quota_profiles.safety import DEFAULT_TIMEOUT_SECONDS, MAX_RESPONSE_BYTES, UnsafeEndpoint, check_endpoint

logger = logging.getLogger(__name__)


class ProbeUnavailable(httpx.HTTPError):
    """The station itself could not be reached, so no candidate's answer means anything."""


PROBE_CANDIDATES: tuple[str, ...] = (
    "/api/user/self",
    "/api/user/balance",
    "/v1/user/info",
    "/user/balance",
    "/v1/accounts",
    "/v1/platform/balance",
    "/v3/user/balance",
    "/api/quota",
    "/v1/quota",
    "/v1/credits",
    "/api/usage/token",
    "/v1/dashboard/billing/usage",
)
"""Paths tried, in order. The order is by how often each is the real one."""

RECOGNISED_FIELDS: tuple[str, ...] = (
    "quota",
    "balance",
    "total_balance",
    "credit_balance",
    "total_credits",
    "remaining",
    "used_quota",
    "data",
)
"""Field names that make a body a quota answer rather than an error page."""


def _looks_like_quota(body: Any) -> bool:
    """Does this body carry a number a quota reader recognises?"""
    if isinstance(body, list):
        return any(_looks_like_quota(item) for item in body[:5])
    if not isinstance(body, dict):
        return False
    for key in RECOGNISED_FIELDS:
        value = body.get(key)
        if isinstance(value, dict) and _looks_like_quota(value):
            return True
        if number(value) is not None:
            return True
    return False


def probe_endpoints(
    client: httpx.Client,
    candidates: list[str],
    headers: dict[str, str],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    allow_http: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Try each candidate; return the windows the first real answer holds, and which URL it was."""
    for candidate in candidates:
        if not candidate:
            continue
        try:
            url = check_endpoint(candidate, allow_http=allow_http)
        except UnsafeEndpoint as exc:
            logger.debug("quota probe skipped %s: %s", candidate, exc)
            continue
        try:
            response = client.get(url, headers=headers, timeout=timeout, follow_redirects=False)
        except httpx.HTTPError as exc:
            # A transport failure is not this path's answer — it is the station
            # being unreachable, and that is the same for every candidate. It is
            # raised rather than skipped so the caller can tell "this station
            # exposes no quota API" from "this station could not be reached",
            # which are different facts for an operator.
            raise ProbeUnavailable(f"could not reach {url}: {exc}") from exc
        if response.status_code != 200:
            continue
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
            continue
        try:
            body = response.json()
        except ValueError:
            continue
        if not _looks_like_quota(body):
            continue
        found = guess_windows(body)
        if found:
            return found, url
    return [], ""
