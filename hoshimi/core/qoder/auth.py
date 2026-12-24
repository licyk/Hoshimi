"""Token exchange, refresh and identity for the Qoder sites.

Aligned with magpie's plugin ``packages/qoder/index.mjs``:

* ``expiresAt`` reads ``expire_time``/``expires_at`` (date or epoch s/ms),
  then ``expires_in`` (milliseconds), then a day;
* ``deviceExpiry`` reads ``expires_at`` (date) or ``expires_in`` (seconds),
  then a day;
* PAT exchange: ``POST {openapi}/api/v1/jobToken/exchange`` with
  ``{"personal_token": "pt-…"}`` (no signature);
* job token refresh: ``POST {openapi}/api/v1/jobToken/refresh`` with
  ``{"refresh_token": "jrt-…"}``; 401/403 means the sign-in lapsed;
* device token refresh: ``POST {openapi}/api/v1/deviceToken/refresh``;
  a site with a refresh target (QwenWork) asks with ``target``/``team_id``/
  ``client_id``/``redirect_uri`` as its client does;
* identity: ``GET {openapi}/api/v1/userinfo`` (or the site's account-context
  user info), with the organization, phone label and identity fields.
"""

from __future__ import annotations

import datetime as _dt
import logging
import os
import platform
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

from hoshimi.core.qoder.cosy import get_machine_id, open_api_headers
from hoshimi.core.qoder.region import QODER_COSY_VERSION, QoderSite

logger = logging.getLogger(__name__)

EXCHANGE_TIMEOUT_SECONDS = 30.0
USER_INFO_TIMEOUT_SECONDS = 20.0
DAY_MS = 24 * 60 * 60 * 1000


class PatExchangeError(Exception):
    """The station refused the Personal Access Token (or a refresh)."""


class SignInGone(Exception):
    """A sign-in that can't sign a request: 401; ``expired`` means the
    refresh token (or PAT) was refused and the account must sign in again."""

    def __init__(self, message: str, expired: bool = False):
        super().__init__(message)
        self.expired = expired


@dataclass(frozen=True)
class TokenPair:
    token: str
    refresh: str
    expires_at_ms: int

    @property
    def refresh_token(self) -> str:
        return self.refresh


@dataclass
class QoderIdentity:
    user_id: str = ""
    email: str = ""
    name: str = ""
    org_id: str = ""
    org_name: str = ""
    phone_label: str = ""
    card_name: str = ""
    identity: dict[str, str] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


def pat_from_env(site: QoderSite) -> str:
    """The first PAT this site's environment variables expose."""
    names = {
        "qodercli": ("QODER_API_KEY", "QODER_PERSONAL_ACCESS_TOKEN", "QODER_PAT"),
        "qodercli-cn": ("QODERCN_API_KEY", "QODERCN_PERSONAL_ACCESS_TOKEN", "QODERCN_PAT"),
        "qoder-team": ("QODERCN_API_KEY", "QODERCN_PERSONAL_ACCESS_TOKEN", "QODERCN_PAT"),
    }.get(site.id, ())
    for name in names:
        value = os.environ.get(name)
        if value:
            return value.strip()
    return ""


def when_said_ms(value: Any) -> int:
    """A token's end field as milliseconds: a date, or an epoch s/ms; 0 for none."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        number = float(value)
        if number <= 0:
            return 0
        return int(number if number >= 1e12 else number * 1000)
    text = str(value).strip()
    if not text:
        return 0
    try:
        parsed = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return int(parsed.timestamp() * 1000)


def expires_at(jt: dict[str, Any], now_ms: int | None = None) -> int:
    """When a job token runs out, as the plugin's ``expiresAt`` reads it."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    for key in ("expire_time", "expires_at"):
        at = when_said_ms(jt.get(key))
        if at > now:
            return at
    expires_in = jt.get("expires_in")
    if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) and expires_in > 0:
        return now + int(expires_in)
    return now + DAY_MS


def device_expiry(dt: dict[str, Any], now_ms: int | None = None) -> int:
    """When a device token used for chat runs out (plugin's ``deviceExpiry``)."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    at = when_said_ms(dt.get("expires_at"))
    if at:
        return at
    expires_in = dt.get("expires_in")
    if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) and expires_in > 0:
        return now + int(expires_in * 1000)
    return now + DAY_MS


def exchange_token(jt: dict[str, Any] | None) -> str:
    for key in ("token", "device_token", "access_token"):
        value = jt.get(key) if isinstance(jt, dict) else None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def qwenwork_client_headers() -> dict[str, str]:
    """The names QwenWork's own client puts on gateway calls outside chat."""
    return {
        "User-Agent": "qoderwork/1.2.1",
        "X-Request-Id": str(uuid.uuid4()),
        "X-QwenWork-Version": "1.2.1",
        "X-QwenWork-Release-Version": "1.2.1-26092107",
        "X-QwenWork-Build": "26092107",
        "X-QwenWork-Platform": platform.system().lower(),
        "X-QwenWork-Arch": {"x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower(), platform.machine().lower()),
        "X-QwenWork-Channel": "stable",
    }


def site_client_headers(site: QoderSite) -> dict[str, str]:
    if site.id.startswith("qwenwork"):
        return qwenwork_client_headers()
    return {}


def openapi_call(
    client: httpx.Client,
    site: QoderSite,
    path: str,
    *,
    method: str = "GET",
    token: str = "",
    body: Any = None,
    query: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> tuple[int, Any, str]:
    """One plain openapi call as the plugin's ``openapi``: JSON headers, a
    bearer token when given, the site's client headers when it has any."""
    headers = {"Accept": "application/json", **site_client_headers(site)}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = client.request(
            method,
            site.openapi + path,
            headers=headers,
            json=body,
            params=query,
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise PatExchangeError(f"{site.name}: cannot reach {site.openapi} ({exc})") from exc
    text = response.text
    payload: Any = None
    try:
        payload = response.json()
    except ValueError:
        pass
    return response.status_code, payload, text


def exchange_job_token(client: httpx.Client, site: QoderSite, pat: str) -> TokenPair:
    """Exchange a PAT for a job token; raises :class:`PatExchangeError`."""
    status, payload, text = openapi_call(client, site, "/api/v1/jobToken/exchange", method="POST", body={"personal_token": pat})
    if status in (400, 401, 403):
        raise PatExchangeError(f"{site.name} refused the PAT — check it is still valid")
    if status != 200:
        raise PatExchangeError(f"{site.name} PAT exchange: status {status}: {text[:200]}")
    token = exchange_token(payload)
    if not token:
        raise PatExchangeError(f"{site.name} PAT exchange: empty token in response")
    if not isinstance(payload, dict):
        payload = {}
    refresh = str(payload.get("refresh_token") or payload.get("refreshToken") or "").strip()
    return TokenPair(token=token, refresh=refresh, expires_at_ms=expires_at(payload))


def refresh_job_token(client: httpx.Client, site: QoderSite, refresh: str, user: str = "") -> TokenPair:
    """Trade a job refresh token for a new pair; 401/403 raises expired SignInGone."""
    if not str(refresh or "").strip():
        raise SignInGone(f"{site.name}: the sign-in lapsed; sign in again")
    status, payload, text = openapi_call(client, site, "/api/v1/jobToken/refresh", method="POST", body={"refresh_token": refresh})
    if status in (401, 403):
        who = f"{user}'s " if user else ""
        raise SignInGone(f"{who}{site.name} sign-in has expired — sign in again (qoder job token refresh: status {status})", True)
    if status != 200:
        raise PatExchangeError(f"qoder job token refresh: status {status}: {text[:200]}")
    if not isinstance(payload, dict) or not str(payload.get("token") or "").strip() or not str(payload.get("refresh_token") or "").strip():
        raise PatExchangeError("qoder job token refresh: incomplete token pair")
    return TokenPair(
        token=str(payload["token"]),
        refresh=str(payload["refresh_token"]),
        expires_at_ms=expires_at(payload),
    )


def device_refresh_body(site: QoderSite, refresh: str, account: dict[str, Any] | None = None) -> dict[str, Any]:
    """The body a device token's refresh is asked with (plugin's
    ``deviceRefreshBody``)."""
    account = account or {}
    if not site.device_refresh_target:
        return {"refresh_token": refresh}
    if account.get("identity") == "biz" and account.get("team_id"):
        body: dict[str, Any] = {"refresh_token": refresh, "target": "biz", "team_id": account["team_id"]}
    else:
        body = {"refresh_token": refresh, "target": site.device_refresh_target}
    client_id = site.effective_device_client_id
    redirect = site.effective_device_redirect
    if client_id and redirect:
        body["client_id"] = client_id
        body["redirect_uri"] = redirect
    return body


def refresh_device_token(
    client: httpx.Client,
    site: QoderSite,
    refresh: str,
    *,
    chat: bool = False,
    account: dict[str, Any] | None = None,
) -> TokenPair:
    """Trade a device refresh token for a new pair (plugin's ``refreshDevice``)."""
    if not str(refresh or "").strip():
        if chat:
            raise SignInGone(f"{site.name}: the sign-in lapsed; sign in again")
        raise PatExchangeError("qoder device token refresh: missing refresh token; sign in again")
    status, payload, _text = openapi_call(
        client,
        site,
        "/api/v1/deviceToken/refresh",
        method="POST",
        body=device_refresh_body(site, refresh, account),
    )
    if status != 200:
        err = f"qoder device token refresh: upstream HTTP {status}"
        if status in (401, 403):
            if chat:
                raise SignInGone(f"{site.name} sign-in has expired — sign in again ({err})", True)
            raise PatExchangeError(f"{site.name} usage is unavailable: {site.name} refused the account-page sign-in (chat still works) — sign in again to see usage ({err})")
        raise PatExchangeError(err)
    if not isinstance(payload, dict):
        payload = {}
    token = str(payload.get("token") or payload.get("device_token") or "").strip()
    refresh_out = str(payload.get("refresh_token") or "").strip()
    if not token or not refresh_out:
        raise PatExchangeError("qoder device token refresh: incomplete token pair")
    return TokenPair(token=token, refresh=refresh_out, expires_at_ms=device_expiry(payload))


def mask_phone(raw: Any) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if digits.startswith("0086") and len(digits) - 4 >= 7:
        digits = digits[4:]
    elif digits.startswith("86") and len(digits) - 2 >= 7:
        digits = digits[2:]
    if len(digits) < 11:
        return ""
    return f"{digits[:3]}****{digits[-4:]}"


PHONE_EMAIL = __import__("re").compile(r"^phone_[0-9a-f-]+@phone\.local$", __import__("re").I)


def real_email_of(email: Any) -> str:
    text = str(email or "").strip()
    if not text or PHONE_EMAIL.match(text):
        return ""
    return text


def phone_label_of(user: dict[str, Any] | None, email: Any, name: Any) -> str:
    user = user or {}
    for key in ("security_mobile", "phoneNumber", "phone", "mobile"):
        phone = mask_phone(user.get(key))
        if phone:
            return phone
    if PHONE_EMAIL.match(str(email or "")):
        tail = str(name or "").strip()
        if len(tail) == 4 and tail.isdigit():
            return f"****{tail}"
    return ""


def org_of(user: dict[str, Any] | None) -> dict[str, str]:
    u: dict[str, Any] = user if isinstance(user, dict) else {}
    org: dict[str, Any] = u["organization"] if isinstance(u.get("organization"), dict) else {}
    org_id = str(next((v for v in (u.get("organization_id"), u.get("organizationId"), u.get("orgId"), org.get("id"), org.get("org_id"), org.get("orgId")) if v), "")).strip()
    org_name = str(next((v for v in (u.get("organization_name"), u.get("organizationName"), org.get("name"), org.get("org_name"), org.get("orgName")) if v), "")).strip()
    out: dict[str, str] = {}
    if org_id:
        out["org_id"] = org_id
    if org_name:
        out["org_name"] = org_name
    return out


def team_of(site: QoderSite, user: dict[str, Any] | None) -> dict[str, str]:
    org = org_of(user)
    if site.enterprise_models:
        return org
    if not site.org_label:
        return {}
    label = org.get("org_name") or org.get("org_id") or ""
    return {**org, "org_label": label} if label else {}


def normalize_user(site: QoderSite, payload: Any) -> dict[str, Any]:
    """The user object a site's userinfo answers with."""
    if not isinstance(payload, dict):
        return {}
    if site.id.startswith("qwenwork"):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        user = data.get("user") if isinstance(data.get("user"), dict) else data
        return {**data, **user} if isinstance(user, dict) else data
    return payload


def account_identity(site: QoderSite, payload: Any) -> dict[str, str]:
    """QwenWork's identity a biz account reads off account-context: a biz
    account names ``team_id``, which the device token's refresh is asked for."""
    if not site.id.startswith("qwenwork"):
        return {}
    if not isinstance(payload, dict):
        return {}
    e = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    user_raw = e.get("user")
    u: dict[str, Any] = {**e, **user_raw} if isinstance(user_raw, dict) else e
    org: dict[str, Any] = u["organization"] if isinstance(u.get("organization"), dict) else {}
    is_biz = u.get("is_biz") if isinstance(u.get("is_biz"), bool) else u.get("isBiz") is True
    org_id = next(
        (v for v in (u.get("orgId"), u.get("organization_id"), u.get("organizationId"), org.get("org_id"), org.get("orgId"), org.get("id")) if isinstance(v, str) and v), None
    )
    team_id = next((v for v in (u.get("team_id"), u.get("teamId"), org.get("team_id"), org.get("teamId")) if isinstance(v, str) and v), None)
    return {"identity": "biz", "team_id": team_id} if is_biz and org_id and team_id else {}


def card_name_of(site: QoderSite, user: dict[str, Any] | None, email: Any, name: Any) -> str:
    shown = real_email_of(email) or phone_label_of(user, email, name)
    if not shown:
        return ""
    vpc = f" ({site.vpc})" if site.vpc else ""
    org = team_of(site, user).get("org_label", "")
    return f"{shown}{vpc}" + (f" · {org}" if org else "")


def fetch_user_info(client: httpx.Client, site: QoderSite, token: str, *, qwenwork_context: bool = False) -> QoderIdentity:
    """Best-effort identity read; an empty identity is not a failure."""
    path = site.user_info_path
    try:
        status, payload, _ = openapi_call(client, site, path, token=token, timeout=USER_INFO_TIMEOUT_SECONDS)
        if status < 200 or status >= 300:
            return QoderIdentity()
    except (PatExchangeError, httpx.HTTPError, ValueError) as exc:
        logger.debug("qoder: userinfo unavailable (%s)", exc)
        return QoderIdentity()
    user = normalize_user(site, payload)
    email = str(user.get("email") or "")
    name = str(user.get("name") or user.get("username") or "")
    uid = str(user.get("id") or user.get("user_id") or user.get("uid") or "")
    team = team_of(site, user)
    label = phone_label_of(user, email, name)
    suffix = f" ({site.vpc})" if site.vpc else ""
    return QoderIdentity(
        user_id=uid,
        email=email,
        name=name,
        org_id=team.get("org_id", ""),
        org_name=team.get("org_name", ""),
        phone_label=f"{label}{suffix}" if label else "",
        card_name=card_name_of(site, user, email, name),
        identity=account_identity(site, payload),
        raw=user,
    )


def pat_identity(
    client: httpx.Client,
    site: QoderSite,
    token: str,
) -> tuple[QoderIdentity, str]:
    """The identity of a token (PAT exchange or job token), raising when no
    user id can be determined (the plugin's ``patSignIn`` reads userinfo)."""
    info = fetch_user_info(client, site, token)
    if info.user_id:
        return info, info.user_id
    # A Qoder CN VPC/device poll may name the user only in userinfo; nothing
    # else to try here.
    return info, ""


def credential_from_pat(client: httpx.Client, site: QoderSite, pat: str, *, machine_id: str = "") -> dict[str, Any]:
    """A full account credential from a PAT (plugin's ``patSignIn``)."""
    job = exchange_job_token(client, site, pat)
    info = fetch_user_info(client, site, job.token)
    if not info.user_id:
        raise PatExchangeError(f"{site.name} PAT sign-in: could not determine user id")
    machine = machine_id or get_machine_id()
    credential: dict[str, Any] = {
        "personal_token": pat,
        "access_token": job.token,
        "security_oauth_token": job.token,
        "refresh_token": job.refresh,
        "expires_at": str(job.expires_at_ms),
        "machine_id": machine,
        "uid": info.user_id,
        "user_id": info.user_id,
    }
    if info.email:
        credential["email"] = info.email
    if info.name:
        credential["nickname"] = info.name
        credential["name"] = info.name
    if info.org_id:
        credential["org_id"] = info.org_id
    if info.org_name:
        credential["org_name"] = info.org_name
    if info.phone_label:
        credential["phone_label"] = info.phone_label
    if info.card_name:
        credential["card_name"] = info.card_name
    if info.identity:
        credential.update(info.identity)
    credential["pat_auth"] = True
    return credential


def credential_from_device(
    client: httpx.Client,
    site: QoderSite,
    device_payload: dict[str, Any],
    *,
    machine_id: str,
) -> dict[str, Any]:
    """A credential from an approved device flow (plugin's ``deviceSignIn``)."""
    dt_token = str(device_payload.get("token") or "").strip()
    dt_refresh = str(device_payload.get("refresh_token") or "")
    device_chat = False
    chat_token = dt_token
    chat_refresh = dt_refresh
    chat_expires = device_expiry(device_payload)
    if site.device_only:
        device_chat = True
    else:
        status, jr, _ = openapi_call(client, site, site.job_token_url, method="POST", token=dt_token, body={"clientId": site.client_id})
        if status == 200 and isinstance(jr, dict):
            job_token = str(jr.get("token") or "").strip()
            if not job_token:
                raise PatExchangeError(f"{site.name} job token: empty token in response")
            chat_token = job_token
            chat_refresh = str(jr.get("refresh_token") or "")
            chat_expires = expires_at(jr)
        elif site.device_chat and 400 <= status < 500:
            device_chat = True
        else:
            raise PatExchangeError(f"{site.name} job token: status {status}")
    info = fetch_user_info(client, site, dt_token)
    uid = str(device_payload.get("user_id") or "") or info.user_id
    email = info.email
    name = info.name or str(device_payload.get("user_name") or "")
    if not uid:
        raise PatExchangeError(f"{site.name}: the sign-in named no user")
    credential: dict[str, Any] = {
        "access_token": chat_token,
        "security_oauth_token": chat_token,
        "refresh_token": chat_refresh,
        "expires_at": str(chat_expires),
        "uid": uid,
        "user_id": uid,
        "machine_id": machine_id,
        "device_token": dt_token,
        "device_refresh": dt_refresh,
    }
    if device_chat:
        credential["device_chat"] = True
    if email:
        credential["email"] = email
    if name:
        credential["nickname"] = name
        credential["name"] = name
    if info.org_id:
        credential["org_id"] = info.org_id
    if info.org_name:
        credential["org_name"] = info.org_name
    if info.phone_label:
        credential["phone_label"] = info.phone_label
    if info.card_name:
        credential["card_name"] = info.card_name
    if info.identity:
        credential.update(info.identity)
    if site.vpc:
        credential["vpc"] = site.vpc
    if site.enterprise_host:
        credential["vpc"] = site.enterprise_host
        credential["enterprise_host"] = site.enterprise_host
    if site.dedicated:
        credential["dedicated"] = site.dedicated
        if site.dedicated_api:
            credential["dedicated_api"] = site.dedicated_api
    return credential


# Kept for the old login module's shape: the account blob a device approval produces.
def refresh_device_body(site: QoderSite, refresh: str, account: dict[str, Any] | None = None) -> dict[str, Any]:
    return device_refresh_body(site, refresh, account)


def openapi_headers(token: str, site: QoderSite | None = None) -> dict[str, str]:
    if site is None:
        return open_api_headers(token)
    return open_api_headers(token, client_type=site.client_type, cosy_version=site.cosy_version)


# Unused placeholder to keep a stable export list for old callers.
QODER_OPENAPI_COSY_VERSION = QODER_COSY_VERSION
