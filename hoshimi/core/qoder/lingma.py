"""Lingma 1.0 dedicated domains (通义灵码专属版), as magpie's plugin reads them.

A domain answering 404 at ``/algo/api/v1/version`` is a Lingma 1.0 deployment;
its sign-in is the session Qoder CN IDE's worker already holds, read from the
IDE's ``SharedClientCache`` (``cache/id`` = machine id, ``cache/user`` =
base64(AES-128-CBC(JSON)) with key = IV = the id's first 16 chars). The
worker renews that session itself, so the account is renewed by reading the
cache again, never by a refresh call.
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from typing import Any

from hoshimi.core.qoder.region import QoderSite

LINGMA_LEAD_MS = 5 * 60 * 1000


def lingma_roots(env: dict[str, str] | None = None, platform_name: str | None = None) -> list[Path]:
    env = dict(os.environ if env is None else env)
    plat = platform_name or ("win32" if sys.platform == "win32" else "darwin" if sys.platform == "darwin" else "linux")
    home = Path(env.get("HOME") or env.get("USERPROFILE") or str(Path.home()))
    roots: list[Path] = []

    def add(p: Path | str | None) -> None:
        if p and Path(p) not in roots:
            roots.append(Path(p))

    add((env.get("QODERCN_COSY_HOME") or "").strip())
    if plat == "darwin":
        add(home / "Library" / "Application Support" / "QoderCN" / "SharedClientCache")
    elif plat == "win32":
        add(Path(env.get("APPDATA") or (home / "AppData" / "Roaming")) / "QoderCN" / "SharedClientCache")
    else:
        add(Path(env.get("XDG_CONFIG_HOME") or (home / ".config")) / "QoderCN" / "SharedClientCache")
    add(home / ".config" / "QoderCN" / "SharedClientCache")
    add(home / ".config" / "Qoder CN" / "SharedClientCache")
    add(home / ".lingma")
    return roots


def decode_lingma_root(root: Path) -> dict[str, Any] | None:
    """The account one cosyHome holds, or None."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    def read(p: Path) -> str:
        try:
            return p.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    machine_id = read(root / "cache" / "id") or read(root / "id")
    blob = read(root / "cache" / "user")
    if not machine_id or not blob:
        return None
    key = machine_id[:16].encode("utf-8")
    if len(key) != 16:
        return None
    try:
        decryptor = Cipher(algorithms.AES(key), modes.CBC(key)).decryptor()
        raw = decryptor.update(base64.b64decode(blob)) + decryptor.finalize()
        pad = raw[-1]
        raw = raw[:-pad] if 0 < pad <= 16 else raw
        account = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError):
        return None
    if not isinstance(account, dict):
        return None
    access = str(account.get("security_oauth_token") or "").strip()
    uid = str(account.get("uid") or "").strip()
    if not access or not uid:
        return None
    end = account.get("expire_time")
    expires = int(end) if isinstance(end, (int, float)) and not isinstance(end, bool) and end > 0 else 0
    return {
        "root": str(root),
        "machine_id": machine_id,
        "uid": uid,
        "access_token": access,
        "email": str(account.get("email") or ""),
        "name": str(account.get("name") or ""),
        "org_id": str(account.get("organization_id") or ""),
        "expires_at_ms": expires,
    }


def read_lingma_account(site: QoderSite, domain: str, *, roots: list[Path] | None = None, now_ms: int | None = None) -> dict[str, Any] | None:
    """The first live account the IDE's caches hold for the dedicated domain."""
    import time

    now = int(time.time() * 1000) if now_ms is None else now_ms
    for root in roots if roots is not None else lingma_roots():
        got = decode_lingma_root(root)
        if got and (not got["expires_at_ms"] or got["expires_at_ms"] - now > LINGMA_LEAD_MS):
            return got
    return None
