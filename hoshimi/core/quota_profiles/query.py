"""Run one quota query: a known profile, a probed endpoint, or a rate-limit header.

The chain is deliberately ordered by how much it can be trusted:

1. an **explicit** endpoint or profile id the operator configured;
2. a **profile** whose host (and path) the base URL matches;
3. a **probed** endpoint, tried against the same origin and cached once found;
4. a **rate-limit header** read off a real response — no endpoint, no round trip;
5. nothing, and the caller is told the station exposes no quota API.

Every step is read-only and GET-only. A step that cannot answer does not
prevent the next from trying, but a step that *fails* (a rejected credential,
a malformed answer) stops the chain: a station that answered "your key is
invalid" has answered, and asking it a second way would only repeat the
refusal.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from hoshimi.core.quota_profiles.detect import detect, origin_of
from hoshimi.core.quota_profiles.extract import at, guess_windows, iso_time, number, text, windows
from hoshimi.core.quota_profiles.probe import PROBE_CANDIDATES, probe_endpoints
from hoshimi.core.quota_profiles.profiles import PROFILES, QuotaProfile
from hoshimi.core.quota_profiles.safety import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_RESPONSE_BYTES,
    UnsafeEndpoint,
    check_endpoint,
    host_matches,
    same_origin,
)

logger = logging.getLogger(__name__)


@dataclass
class QuotaReading:
    """What one account still has, and where the answer came from."""

    provider: str
    account: str
    windows: list[dict[str, Any]] = field(default_factory=list)
    plan: str = ""
    is_valid: bool | None = None
    message: str = ""
    source: str = ""
    """``profile`` / ``probe`` / ``headers`` / ``configured`` — what produced this reading."""
    endpoint: str = ""
    at: float = field(default_factory=time.time)

    @property
    def available(self) -> int | None:
        """The reading as one number: what is left in the first window that has any."""
        for window in self.windows:
            remaining = window.get("remaining")
            if isinstance(remaining, (int, float)):
                return int(remaining)
        return None

    @property
    def unit(self) -> str:
        for window in self.windows:
            if window.get("unit"):
                return str(window["unit"])
        return "credit"


def _auth_headers(profile: QuotaProfile | None, key: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if profile is None:
        return {**headers, "Authorization": f"Bearer {key}"} if key else headers
    headers.update(dict(profile.headers))
    if profile.auth == "none" or not key:
        return headers
    if profile.auth == "bearer":
        headers[profile.auth_header] = f"{profile.auth_prefix}{key}"
    elif profile.auth == "header":
        headers[profile.auth_header] = key
    return headers


def _read_json(response: httpx.Response) -> Any:
    """The body as JSON, refusing anything too large to be a quota answer."""
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
        raise ValueError("quota answer is larger than a quota answer can be")
    raw = response.content
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("quota answer is larger than a quota answer can be")
    return response.json()


def _from_body(body: Any, profile: QuotaProfile) -> tuple[list[dict[str, Any]], str, bool | None]:
    found: list[dict[str, Any]] = []
    for spec in profile.windows:
        found.extend(windows(body, spec))
    plan = text(at(body, profile.plan))
    valid: bool | None = None
    if profile.is_valid is not None:
        raw = at(body, profile.is_valid)
        valid = raw if isinstance(raw, bool) else None
    return found, plan, valid


def _no_plan(body: Any, profile: QuotaProfile) -> bool:
    """Did the station say, in its own words, that this account has no plan here?

    A pay-as-you-go key asked for a subscription gets HTTP 200 and a *business*
    error — Zhipu's is ``{"code":500,"msg":"当前用户不存在coding plan","success":false}``.
    That one answer means "ask the balance instead"; every other business error
    (an expired token, a timeout) is a fault to report, and reading a balance in
    its place would show a number beside a broken key.
    """
    if not profile.fallback_profile or not isinstance(body, dict):
        return False
    if body.get("success") is not False:
        return False
    message = str(body.get("msg") or "").lower()
    compact = "".join(char for char in message if not char.isspace() and char not in "_-")
    return profile.no_plan_subject in compact and any(word in message for word in profile.no_plan_message)


def _business_error(body: Any) -> str:
    """A station's own ``success: false`` with a message, for the row's ``message``."""
    if isinstance(body, dict) and body.get("success") is False:
        message = str(body.get("msg") or body.get("message") or "").strip()
        if message:
            return f"API error: {message}"
    return ""


def _status_error(body: Any, profile: QuotaProfile) -> str:
    """A refusal the station puts in a status *number* rather than in ``success``."""
    if profile.error_path is None:
        return ""
    code = number(at(body, profile.error_path))
    if code is None or code == 0:
        return ""
    message = text(at(body, profile.error_message)) if profile.error_message is not None else ""
    return f"API error {int(code)}" + (f": {message}" if message else "")


def _request(client: httpx.Client, url: str, headers: dict[str, str], timeout: float, profile: QuotaProfile | None) -> httpx.Response:
    method = profile.method if profile is not None else "GET"
    params = dict(profile.query) if profile is not None else None
    if profile is not None and profile.method == "POST":
        return client.post(url, headers=headers, content=profile.body, timeout=timeout, follow_redirects=False)
    return client.request(method, url, headers=headers, params=params, timeout=timeout, follow_redirects=False)


def query_with_profile(
    client: httpx.Client,
    profile: QuotaProfile,
    base_url: str,
    key: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    allow_http: bool = False,
) -> QuotaReading | None:
    """Ask one profile's endpoint. ``None`` means the station answered nothing this profile can read."""
    origin = origin_of(base_url)
    url = profile.endpoint.replace("{origin}", origin) if "{origin}" in profile.endpoint else profile.endpoint
    url = check_endpoint(url, allow_http=allow_http)
    # A profile's endpoint must be on the station the account was configured
    # for. That is the rule that makes a profile safe to add: its endpoint can
    # only ever be read with a key the operator pointed at that same station.
    # Without it, one profile entry would be a way to send any key anywhere.
    if origin and not same_origin(url, base_url):
        raise UnsafeEndpoint(f"quota endpoint {url} is not on the account's own origin {origin}")
    response = _request(client, url, _auth_headers(profile, key), timeout, profile)
    if response.status_code in (401, 403):
        return QuotaReading(provider=profile.id, account="", is_valid=False, message=f"Authentication failed (HTTP {response.status_code})", source="profile", endpoint=url)
    if response.status_code >= 400:
        return QuotaReading(provider=profile.id, account="", message=f"HTTP {response.status_code}", source="profile", endpoint=url)
    body = _read_json(response)
    if _no_plan(body, profile):
        # No plan on this key: the account is pay-as-you-go, and what it has is
        # a balance. Asking the balance profile is the same station, the same
        # key and the same origin rule, so it is as safe as the question that
        # led here; a rejected key never gets this far (it was 401 above).
        fallback = next((p for p in PROFILES if p.id == profile.fallback_profile), None)
        if fallback is not None:
            reading = query_with_profile(client, fallback, base_url, key, timeout=timeout, allow_http=allow_http)
            if reading is not None:
                reading.provider, reading.source, reading.plan = profile.id, "profile", ""
                # The international station bills in USD; the profile is written
                # for the one whose statements were actually read (CNY).
                if host_matches(base_url, ("api.z.ai",)):
                    for window in reading.windows:
                        window["unit"] = "USD"
            return reading
        return None
    found, plan, valid = _from_body(body, profile)
    if not found:
        error = _business_error(body) or _status_error(body, profile)
        return QuotaReading(provider=profile.id, account="", message=error, source="profile", endpoint=url) if error else None
    return QuotaReading(provider=profile.id, account="", windows=found, plan=plan, is_valid=valid, source="profile", endpoint=url)


def headers_reading(provider: str, account: str, headers: dict[str, str]) -> QuotaReading | None:
    """A reading from rate-limit headers — for a station with no quota endpoint at all."""
    lower = {name.lower(): value for name, value in headers.items()}
    pairs = (
        ("x-ratelimit-remaining-requests", "x-ratelimit-limit-requests", "requests"),
        ("x-ratelimit-remaining-tokens", "x-ratelimit-limit-tokens", "tokens"),
        ("x-ratelimit-remaining", "x-ratelimit-limit", "requests"),
    )
    for remaining_name, limit_name, unit in pairs:
        remaining = number(lower.get(remaining_name))
        if remaining is None:
            continue
        total = number(lower.get(limit_name))
        reset = iso_time(lower.get("x-ratelimit-reset-requests") or lower.get("x-ratelimit-reset"))
        window = {"name": unit, "used": None if total is None else max(0.0, total - remaining), "total": total, "remaining": remaining, "unit": unit, "resets_at": reset}
        return QuotaReading(provider=provider, account=account, windows=[window], source="headers", endpoint=remaining_name)
    return None


def query_quota(
    client: httpx.Client,
    *,
    provider: str,
    account: str,
    base_url: str,
    key: str,
    configured: dict[str, Any] | None = None,
    known_endpoints: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    allow_http: bool = False,
    allow_probe: bool = True,
) -> QuotaReading | None:
    """What this account still has, from the most trustworthy source that answers.

    ``configured`` is the account's own ``quota`` option (``{"profile": id}``
    or ``{"endpoint": url}``); ``known_endpoints`` is what earlier probing
    found for this origin, so a station is probed once and remembered.
    ``headers`` are the last response's headers, the only source that costs no
    round trip. ``None`` means no source could answer — the caller shows
    "this station exposes no quota API" rather than a made-up number.

    ``allow_probe`` is what separates the documented endpoint from the guess:
    a station a profile names does not need the twelve candidate paths tried
    against it, and an operator who set an endpoint by hand does not want them
    either. The readers that call this decide; this only obeys.
    """
    configured = configured or {}
    profile: QuotaProfile | None = None
    endpoint = str(configured.get("endpoint") or "").strip()
    if configured.get("profile"):
        wanted = str(configured["profile"]).strip()
        profile = next((p for p in PROFILES if p.id == wanted), None)
        if profile is None:
            return QuotaReading(provider=provider, account=account, message=f"unknown quota profile {wanted!r}", source="configured")
    if profile is None and not endpoint:
        profile = detect(base_url)
    try:
        if profile is not None:
            reading = query_with_profile(client, profile, base_url, key, timeout=timeout, allow_http=allow_http)
            if reading is not None:
                reading.provider, reading.account = provider, account
                reading.source = "configured" if configured.get("profile") else "profile"
                return reading
        if endpoint:
            url = check_endpoint(endpoint, allow_http=allow_http)
            response = client.get(url, headers=_auth_headers(None, key), timeout=timeout, follow_redirects=False)
            if response.status_code in (401, 403):
                return QuotaReading(
                    provider=provider, account=account, is_valid=False, message=f"Authentication failed (HTTP {response.status_code})", source="configured", endpoint=url
                )
            if response.status_code < 400:
                body = _read_json(response)
                guessed = guess_windows(body)
                if guessed:
                    return QuotaReading(provider=provider, account=account, windows=guessed, source="configured", endpoint=url)
        origin = origin_of(base_url)
        if not allow_probe:
            # Nothing documented and nothing configured: this station has no
            # quota endpoint this gateway knows, which is a real answer.
            return None
        remembered = (known_endpoints or {}).get(origin)
        everything = [f"{origin}{path}" for path in PROBE_CANDIDATES]
        if remembered:
            # What was remembered is tried first; if it has stopped answering
            # (a relay that moved its endpoint, a path that 404s now) the whole
            # list is tried again, so a dead memory costs one request, not a
            # silent "this station has no quota" until someone notices.
            found, hit = probe_endpoints(client, [remembered], _auth_headers(None, key), timeout=timeout, allow_http=allow_http)
            if not found:
                found, hit = probe_endpoints(client, everything, _auth_headers(None, key), timeout=timeout, allow_http=allow_http)
        else:
            found, hit = probe_endpoints(client, everything, _auth_headers(None, key), timeout=timeout, allow_http=allow_http)
        if found:
            reading = QuotaReading(provider=provider, account=account, windows=found, source="probe", endpoint=hit or "")
            return reading
    except UnsafeEndpoint as exc:
        return QuotaReading(provider=provider, account=account, message=str(exc), source="configured")
    except (httpx.HTTPError, ValueError) as exc:
        # A transport failure or an unreadable body is not an answer; say so and stop.
        return QuotaReading(provider=provider, account=account, message=str(exc), source="")
    if headers:
        reading = headers_reading(provider, account, headers)
        if reading is not None:
            return reading
    return None
