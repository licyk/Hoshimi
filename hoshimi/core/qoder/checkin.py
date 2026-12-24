"""Qoder's daily credits check-in (campaigns), as the plugin does it
(``packages/qoder/index.mjs``: ``campaignMachine``, ``campaignCall``,
``checkin``, ``nextOpens``, ``askAgain``).

The campaigns list is ``GET {openapi}/sash/api/v1/me/campaigns`` with the
account's device token (PAT accounts use their job token); the campaign to
claim is one with ``actionType == "CLAIM_BENEFIT"`` and
``claimStatus == "CLAIMABLE"``; the claim is ``POST …/{campaignId}/claim``.
International Qoder lists the daily credits only for a request carrying its
own device identity (the output of its signed ``runtime-info`` helper, read
from an installed Qoder desktop/CLI); Qoder CN sends it when it can.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import platform
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from hoshimi.core.qoder.region import QoderSite

logger = logging.getLogger(__name__)

CAMPAIGNS = "/sash/api/v1/me/campaigns"
CAMPAIGN_MACHINE_TTL = 60 * 60 * 1000
DAY_MS = 86_400_000
OPEN_ROOM_MS = 60_000
FREE_PLAN = "personal_standard"


@dataclass(frozen=True)
class RuntimeInfo:
    name: str
    environment: str
    override: str
    app: str
    linux: str
    cli: str
    directory: str
    required: bool


RUNTIMES: dict[str, RuntimeInfo] = {
    "qodercli": RuntimeInfo("Qoder", "3", "QODER_RUNTIME_INFO", "Qoder", "Qoder", "QODER_", ".qoder", True),
    "qodercli-cn": RuntimeInfo("Qoder CN", "0", "QODERCN_RUNTIME_INFO", "Qoder CN", "Qoder-CN", "QODERCN_", ".qoder-cn", False),
    "qoder-team": RuntimeInfo("Qoder CN", "0", "QODERCN_RUNTIME_INFO", "Qoder CN", "Qoder-CN", "QODERCN_", ".qoder-cn", False),
}


class RuntimeMissing(Exception):
    pass


class HelperFailed(Exception):
    pass


def _runtime_for(site: QoderSite) -> RuntimeInfo:
    return RUNTIMES.get(site.id, RUNTIMES["qodercli"])


def find_runtime(runtime: RuntimeInfo, env: dict[str, str] | None = None, platform_name: str | None = None) -> str:
    """Locate Qoder's ``runtime-info`` helper, as the plugin's
    ``campaignRuntime`` does."""
    env = dict(os.environ if env is None else env)
    plat = platform_name or ("win32" if sys.platform == "win32" else "darwin" if sys.platform == "darwin" else "linux")
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower(), platform.machine().lower())
    home = Path(env.get("HOME") or env.get("USERPROFILE") or str(Path.home()))
    override = env.get(runtime.override)
    if override:
        return override
    name = "runtime-info.exe" if plat == "win32" else "runtime-info"
    candidates: list[Path] = []
    if plat == "win32":
        local = Path(env.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        candidates.append(local / "Programs" / runtime.app / "resources" / "umid" / name)
        for d in (env.get("ProgramFiles") or env.get("PROGRAMFILES"), env.get("ProgramW6432")):
            if d:
                candidates.append(Path(d) / runtime.app / "resources" / "umid" / name)
    elif plat == "darwin":
        for d in (Path("/Applications"), home / "Applications"):
            candidates.append(d / f"{runtime.app}.app" / "Contents" / "Resources" / "umid" / name)
    else:
        candidates.append(Path("/opt") / runtime.linux / "resources" / "umid" / name)
    for c in candidates:
        if c.is_file():
            return str(c)
    cli = lambda key: env.get(runtime.cli + key)
    config = Path(cli("CONFIG_DIR") or (Path(cli("CLI_HOME") or env.get("GEMINI_CLI_HOME") or home) / (cli("CONFIG_DIR_NAME") or runtime.directory)))
    cache = config / ".bin"
    found: list[tuple[float, str]] = []
    try:
        entries = list(cache.iterdir())
    except OSError:
        entries = []
    for d in entries:
        path: Path | None = None
        if plat == "win32" and d.is_dir():
            if d.name.startswith(f"umid-win32-{arch}-"):
                path = d / name
        elif plat == "win32":
            if d.is_file() and d.name.startswith(f"runtime-info-win32-{arch}-") and d.name.lower().endswith(".exe"):
                path = d
        elif d.is_file() and d.name.startswith(f"runtime-info-{plat}-{arch}-") and not d.name.endswith(".tmp"):
            path = d
        if path is not None and path.is_file():
            try:
                found.append((path.stat().st_mtime, str(path)))
            except OSError:
                pass
    if found:
        found.sort(reverse=True)
        return found[0][1]
    raise RuntimeMissing(
        f"{runtime.name} check-in: device identity runtime not found. {runtime.name} gives the daily credits only to a device its own app identifies, "
        f"and this machine has neither {runtime.name} desktop nor {runtime.name} CLI to read that identity from. "
        f"Install {runtime.name} desktop (or install {runtime.name} CLI and sign in to it once), or set {runtime.override} to its runtime-info executable; magpie checks in again the next day"
    )


def campaign_machine(
    uid: str,
    site: QoderSite,
    *,
    runtime: RuntimeInfo | None = None,
    platform_name: str | None = None,
    env: dict[str, str] | None = None,
    runner: Any = None,
) -> dict[str, str]:
    """Run the helper for the SDK identity: environment 3 international, 0
    Qoder CN; Windows/macOS take the uid over stdin."""
    runtime = runtime or _runtime_for(site)
    plat = platform_name or ("win32" if sys.platform == "win32" else "darwin" if sys.platform == "darwin" else "linux")
    if not uid:
        raise HelperFailed("Qoder check-in: device identity needs the account uid; sign in again")
    file = find_runtime(runtime, env=env, platform_name=plat)
    args = [runtime.environment] if plat == "linux" else [runtime.environment, "--account-stdin"]
    run = runner or subprocess.run
    try:
        if plat == "linux":
            res = run([file, *args], capture_output=True, text=True, timeout=20)
        else:
            res = run([file, *args], input=json.dumps({"account": uid}) + "\n", capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HelperFailed(f"{runtime.name} check-in: could not read device identity ({exc}); restart or update {runtime.name}, or check {runtime.override}") from exc
    out = getattr(res, "stdout", "") or ""
    if getattr(res, "returncode", 0) != 0:
        err = (getattr(res, "stderr", "") or str(res)).strip()[:240]
        raise HelperFailed(f"{runtime.name} check-in: could not read device identity ({err}); restart or update {runtime.name}, or check {runtime.override}")
    try:
        line = out.strip().splitlines()[0] if out.strip() else ""
        identity = json.loads(line)
    except (ValueError, IndexError) as exc:
        raise HelperFailed(f"{runtime.name} check-in: invalid device identity from {runtime.name}; restart or update {runtime.name}") from exc
    headers: dict[str, str] = {}
    for key, field_name in (("Cosy-MachineToken", "machineToken"), ("Cosy-MachineType", "machineType")):
        value = identity.get(field_name)
        value = value.strip() if isinstance(value, str) else ""
        if not value or len(value) > 4096 or not all(0x20 <= ord(c) <= 0x7E for c in value):
            raise HelperFailed(f"{runtime.name} check-in: invalid device identity from {runtime.name}; restart or update {runtime.name}")
        headers[key] = value
    code = identity.get("machineCode")
    if isinstance(code, str) and code.strip() and len(code.strip()) <= 4096 and all(0x20 <= ord(c) <= 0x7E for c in code.strip()):
        headers["Cosy-MachineCode"] = code.strip()
    return headers


def campaign_call(
    client: httpx.Client,
    url: str,
    method: str,
    body: str | None,
    device_token: str,
    machine: dict[str, str],
    *,
    timeout: float = 20.0,
) -> httpx.Response:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {device_token}",
        "Cosy-ClientType": "10",
        "User-Agent": "Qoder",
        **machine,
    }
    try:
        return client.request(method, url, headers=headers, content=(body or "{}") if method != "GET" else None, timeout=timeout)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"campaigns: {exc}") from exc


def campaign_at(v: Any) -> int | None:
    """A time Qoder gives (seconds or ms) as ms."""
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if not (n > 0):
        return None
    return int(n if n > 1e12 else n * 1000)


def next_opens(c: dict[str, Any]) -> int | None:
    start = campaign_at(c.get("startAt"))
    end = campaign_at(c.get("endAt"))
    if end is None:
        return None
    return end if start is None else max(end, start + DAY_MS)


def ask_again(t: int | None) -> dict[str, str]:
    if t is None:
        return {}
    return {"until": _dt.datetime.fromtimestamp((t + OPEN_ROOM_MS) / 1000, tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"}
