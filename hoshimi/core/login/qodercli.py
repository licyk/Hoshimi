"""Qoder CLI login flows, aligned with magpie's plugin (``packages/qoder``).

Each Qoder site signs in one of these ways:

* PAT (``qodercli``, ``qodercli-cn``, ``qoder-team``): a ``pt-…`` token
  posted to ``/api/v1/jobToken/exchange``;
* browser device flow: ``/device/selectAccounts`` (PKCE + nonce + machine id),
  polling ``/api/v1/deviceToken/poll``, then a job token (or, on Qoder CN's
  refused job token / QwenWork's deviceOnly, the device token itself);
* Qoder CN enterprise VPC: the same device flow against the instance's hosts;
* Qoder CN dedicated domain: probe ``/algo/api/v1/version`` — 404 is a Lingma
  1.0 domain (read Qoder CN IDE's cached session), anything else is Qoder CN
  2.0 (device flow against the dedicated origins);
* QwenWork enterprise: the device flow against the enterprise's own host.

``qodercli`` (qoder.com) offers the browser flow and a pasted PAT in the same
session, as the old one did; ``qwenwork``/``qwenwork-intl`` have no PAT; the
enterprise flagship also accepts an enterprise domain input.
"""

from __future__ import annotations

import hashlib
import queue
import secrets
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

from hoshimi.core.login.common import LOGIN_TIMEOUT_SECONDS, LoginError, LoginReporter, b64url, poll_pause
from hoshimi.core.qoder import auth
from hoshimi.core.qoder.lingma import lingma_roots, read_lingma_account
from hoshimi.core.qoder.region import (
    DEDICATED_VERSION_PATH,
    QoderSite,
    dedicated_host,
    dedicated_origin,
    dedicated_site,
    site_for,
    vpc_instance,
    vpc_site,
)

PAT_PROMPT_SECONDS = min(300.0, LOGIN_TIMEOUT_SECONDS)
DEVICE_POLL_INTERVAL_SECONDS = 2.0
SIGN_IN_TIMEOUT_MS = 15 * 60 * 1000


def _pkce() -> tuple[str, str]:
    verifier = b64url(secrets.token_bytes(64))
    challenge = b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def device_url(site: QoderSite, challenge: str, machine_id: str, nonce: str) -> str:
    params = {
        "challenge": challenge,
        "challenge_method": "S256",
        "nonce": nonce,
        "machine_id": machine_id,
        "client_id": site.effective_device_client_id,
    }
    if site.effective_device_redirect:
        params["redirect_uri"] = site.effective_device_redirect
    query = "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items())
    return f"{site.device_login_url}?{query}"


def _poll_device(client: httpx.Client, site: QoderSite, nonce: str, verifier: str, timeout_seconds: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    failures = 0
    while time.monotonic() < deadline:
        poll_pause(DEVICE_POLL_INTERVAL_SECONDS)
        try:
            status, payload, _ = auth.openapi_call(
                client,
                site,
                site.device_poll_path,
                query={"nonce": nonce, "verifier": verifier, "challenge_method": "S256"},
                timeout=15.0,
            )
            failures = 0
        except auth.PatExchangeError as exc:
            failures += 1
            if failures >= 5:
                raise LoginError(f"{site.name}: cannot reach the login service ({exc})") from exc
            continue
        if status in (202, 404):
            continue
        if status >= 400:
            raise LoginError(f"{site.name}: device token polling failed (HTTP {status})")
        if isinstance(payload, dict) and str(payload.get("token") or "").strip():
            return payload
    raise LoginError(f"{site.name}: sign-in timed out before authorization completed")


def _device_flow(
    client: httpx.Client,
    site: QoderSite,
    report: Callable[[str], None],
    *,
    pat_too: bool = False,
    timeout_seconds: float = LOGIN_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    verifier, challenge = _pkce()
    nonce = str(uuid.uuid4())
    machine_id = str(uuid.uuid4())
    report(device_url(site, challenge, machine_id, nonce))
    reporter = report if isinstance(report, LoginReporter) else None
    until = time.monotonic() + timeout_seconds
    if reporter is not None and pat_too:
        reporter.update(
            {
                "waiting_for": "personal_token",
                "instructions": f"Finish sign-in in the browser, or paste a Personal Access Token (pt-…) from {site.pat_manage_url}",
                "expires_at": time.time() + min(PAT_PROMPT_SECONDS, timeout_seconds),
            }
        )
        deadline = min(until, time.monotonic() + PAT_PROMPT_SECONDS)
        while time.monotonic() < deadline:
            reporter.check_cancelled()
            try:
                value = reporter.inputs.get_nowait().strip()
            except queue.Empty:
                value = ""
            if value:
                return _pat_flow(client, site, value)
            poll_pause(DEVICE_POLL_INTERVAL_SECONDS)
            try:
                status, payload, _ = auth.openapi_call(
                    client,
                    site,
                    site.device_poll_path,
                    query={"nonce": nonce, "verifier": verifier, "challenge_method": "S256"},
                    timeout=15.0,
                )
            except auth.PatExchangeError:
                continue
            if status in (202, 404) or status >= 400:
                continue
            if isinstance(payload, dict) and str(payload.get("token") or "").strip():
                return _finish_device(client, site, payload, machine_id)
        return _finish_device(client, site, _poll_device(client, site, nonce, verifier, max(5.0, deadline - time.monotonic())), machine_id)
    return _finish_device(client, site, _poll_device(client, site, nonce, verifier, timeout_seconds), machine_id)


def _finish_device(client: httpx.Client, site: QoderSite, payload: dict[str, Any], machine_id: str) -> dict[str, Any]:
    try:
        credential = auth.credential_from_device(client, site, payload, machine_id=machine_id)
    except auth.PatExchangeError as exc:
        raise LoginError(str(exc)) from exc
    return credential


def _pat_flow(client: httpx.Client, site: QoderSite, pat: str) -> dict[str, Any]:
    if not pat.startswith("pt-"):
        raise LoginError(f"{site.id}: a Personal Access Token starts with 'pt-' (create one at {site.pat_manage_url})")
    try:
        credential = auth.credential_from_pat(client, site, pat)
    except auth.PatExchangeError as exc:
        raise LoginError(str(exc)) from exc
    return credential


def _wait_for_pat(client: httpx.Client, reporter: LoginReporter, site: QoderSite, timeout: float) -> dict[str, Any]:
    reporter.update(
        {
            "waiting_for": "personal_token",
            "instructions": f"Paste the Personal Access Token (pt-…) from {site.pat_manage_url}",
            "expires_at": time.time() + timeout,
        }
    )
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            reporter.check_cancelled()
            try:
                value = reporter.inputs.get_nowait().strip()
            except queue.Empty:
                value = ""
            if value:
                return _pat_flow(client, site, value)
            reporter.wait(0.2)
        raise LoginError(f"{site.id}: login timed out waiting for the Personal Access Token")
    finally:
        reporter.update({"waiting_for": ""})


def _dedicated_probe(client: httpx.Client, origin: str) -> int | None:
    try:
        res = client.get(origin + DEDICATED_VERSION_PATH, headers={"User-Agent": "Qoder"}, timeout=10.0)
        return res.status_code
    except httpx.HTTPError:
        return None


def _dedicated_login(client: httpx.Client, site: QoderSite, domain: str, report: Callable[[str], None]) -> dict[str, Any]:
    origin = dedicated_origin(domain)
    if not origin:
        raise LoginError(f"Not a dedicated domain: {str(domain)[:100]}")
    status = _dedicated_probe(client, origin)
    if status is None:
        raise LoginError(f"{site.name}: {origin} didn't answer ({DEDICATED_VERSION_PATH}); check the address and your network")
    if status == 404:
        return _lingma_login(site, origin, report)
    gateway = dedicated_host(origin, "-gateway")
    api = origin if gateway != origin and _dedicated_probe(client, gateway) is None else ""
    try:
        dedicated = dedicated_site(site, origin, api)
    except ValueError as exc:
        raise LoginError(str(exc)) from exc
    return _device_flow(client, dedicated, report)


def _lingma_login(site: QoderSite, origin: str, report: Callable[[str], None]) -> dict[str, Any]:
    got = read_lingma_account(site, origin)
    if got is None:
        raise LoginError(
            f"{site.name}: no Qoder CN IDE sign-in found on this computer. Sign in to your dedicated domain once in Qoder CN IDE (Settings → 企业版专属域登录), then sign in here again. Looked in {'; '.join(str(p) for p in lingma_roots())}"
        )
    report(origin)
    host = dedicated_origin(origin).split("://", 1)[-1]
    return {
        "access_token": got["access_token"],
        "security_oauth_token": got["access_token"],
        "refresh_token": "",
        "expires_at": str(got["expires_at_ms"] or int(time.time() * 1000) + 86_400_000),
        "uid": got["uid"],
        "user_id": got["uid"],
        "email": got["email"],
        "nickname": got["name"],
        "name": got["name"],
        "org_id": got["org_id"],
        "card_name": f"{got['email'] or got['name'] or got['uid']} ({host})",
        "machine_id": got["machine_id"],
        "device_token": "",
        "device_refresh": "",
        "dedicated": host,
        "lingma": True,
    }


def start_qodercli_login(client: httpx.Client, report: Callable[[str], None], variant: str) -> dict[str, Any]:
    """One Qoder CLI lane login: ``variant`` is the lane id."""
    site = site_for(variant)
    if site.id != variant:
        raise LoginError(f"{variant}: unknown Qoder CLI lane")
    pat = auth.pat_from_env(site)
    if pat and site.pat:
        credential = _pat_flow(client, site, pat)
        if site.pat_manage_url:
            report(site.pat_manage_url)
        return credential
    if not isinstance(report, LoginReporter):
        raise LoginError(f"{variant}: this login needs an interactive session")
    if site.id.startswith("qwenwork"):
        if site.id == "qwenwork-intl":
            return _device_flow(client, site, report, pat_too=False)
        return _device_flow(client, site, report, pat_too=False)
    if site.id == "qodercli":
        return _device_flow(client, site, report, pat_too=True)
    if site.id in ("qodercli-cn", "qoder-team"):
        return _device_flow(client, site, report, pat_too=True, timeout_seconds=min(PAT_PROMPT_SECONDS, LOGIN_TIMEOUT_SECONDS))
    return _wait_for_pat(client, report, site, PAT_PROMPT_SECONDS)


def start_qodercli_global_login(client: httpx.Client, report: Callable[[str], None]) -> dict[str, Any]:
    return start_qodercli_login(client, report, "qodercli")


def start_qodercli_cn_login(client: httpx.Client, report: Callable[[str], None]) -> dict[str, Any]:
    return start_qodercli_login(client, report, "qodercli-cn")


def start_qodercli_vpc_login(client: httpx.Client, report: Callable[[str], None], variant: str, vpc: str) -> dict[str, Any]:
    """Qoder CN enterprise VPC: sign in to the instance's own hosts."""
    site = site_for(variant)
    instance = vpc_instance(vpc, site.vpc_domain)
    if not instance:
        raise LoginError(f"Not a VPC instance: enter its name (letters, digits, -) or https://<instance>.{site.vpc_domain}")
    derived = vpc_site(site, instance)
    assert derived is not None
    return _device_flow(client, derived, report)


def start_qodercli_dedicated_login(client: httpx.Client, report: Callable[[str], None], variant: str, domain: str) -> dict[str, Any]:
    site = site_for(variant)
    return _dedicated_login(client, site, domain, report)


def start_qwenwork_enterprise_login(client: httpx.Client, report: Callable[[str], None], domain: str) -> dict[str, Any]:
    """QwenWork enterprise flagship: the enterprise's own domain, asked at sign-in."""
    host = dedicated_origin(domain)
    if not host:
        raise LoginError(f"Not an enterprise domain: {str(domain)[:100]}")
    site = site_for("qwenwork-enterprise")
    hostname = host.split("://", 1)[-1]
    from dataclasses import replace

    derived = replace(site, web=host, openapi=host, api=host, enterprise_host=hostname, redirect="")
    return _device_flow(client, derived, report)
