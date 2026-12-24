"""COSY request signing: the client identity Qoder's gateway authenticates.

Aligned with magpie's ``@magpie-community/opencode-qoder-auth`` plugin
(``packages/qoder/index.mjs`` ``userBlob``/``cosyHeaders``/``chatHeaders``/
``lingmaHeaders``): the desktop app identity, ``Cosy-ClientType: 10`` with
``Cosy-Version: 1.1.107-hotfix.5`` and camelCase header names.

The construction, in order:

1. a random 16-character AES key;
2. the user info (``uid``, ``sid``, ``name``, ``email``, ``security_oauth_token``)
   as JSON, AES-128-CBC encrypted with that key used as both key and IV;
3. the AES key itself RSA-encrypted (PKCS#1 v1.5) with Qoder's published public
   key — that ciphertext is ``Cosy-Key``;
4. a payload ``{version, requestId, info, cosyVersion, ideVersion: ""}`` Base64'd;
5. ``sig = MD5(payloadB64 + "\\n" + cosyKey + "\\n" + timestamp + "\\n" + body +
   "\\n" + sigPath)``, where ``sigPath`` is the URL path with the ``/algo``
   prefix removed and ``body`` is the *encoded* request body actually sent.
"""

from __future__ import annotations

import base64
import hashlib
import json
import platform
import socket
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from hoshimi.core.paths import default_data_dir
from hoshimi.core.qoder.region import QODER_CLIENT_TYPE, QODER_COSY_VERSION, QoderSite

QODER_RSA_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDA8iMH5c02LilrsERw9t6Pv5Nc
4k6Pz1EaDicBMpdpxKduSZu5OANqUq8er4GM95omAGIOPOh+Nx0spthYA2BqGz+l
6HRkPJ7S236FZz73In/KVuLnwI8JJ2CbuJap8kvheCCZpmAWpb/cPx/3Vr/J6I17
XcW+ML9FoCI6AOvOzwIDAQAB
-----END PUBLIC KEY-----"""

MACHINE_ID_FILE = "qoder-machine-id"


def machine_os() -> str:
    """The OS string the plugin's ``machineOS`` builds: arch + platform."""
    arch = platform.machine().lower()
    arch = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(arch, arch)
    system = platform.system().lower()
    return f"{arch}_{system}"


def machine_hostname(name: str | None = None) -> str:
    """The ``Cosy-MachineHostname`` the plugin sends: hostname when printable
    ASCII, else its ascii form, else made safe with a hash suffix, at most
    96 characters; "" for an empty name."""
    import hashlib as _h

    raw = (name if name is not None else socket.gethostname() or "").strip()
    if not raw:
        return ""

    def cap(v: str) -> str:
        digest = _h.sha256(v.encode("utf-8")).hexdigest()[:8]
        if len(v) <= 96:
            return v
        head = v[: 96 - 8 - 1].rstrip("- ")
        return f"{head}-{digest}" if head else f"unknown-{digest}"

    if all(0x21 <= ord(c) <= 0x7E for c in raw):
        return cap(raw)
    try:
        ascii_name = raw.encode("idna").decode("ascii")
    except UnicodeError:
        ascii_name = ""
    if ascii_name and all(0x21 <= ord(c) <= 0x7E for c in ascii_name):
        return cap(ascii_name)
    safe = "-".join("".join(c if 0x21 <= ord(c) <= 0x7E else "-" for c in raw).split("-"))
    while "--" in safe:
        safe = safe.replace("--", "-")
    safe = safe.strip("-")
    digest = _h.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return cap(f"{safe}-{digest}" if safe else f"unknown-{digest}")


@dataclass(frozen=True)
class CosyCredentials:
    """The identity a signature is built for."""

    user_id: str
    auth_token: str
    name: str = ""
    email: str = ""
    machine_id: str = ""


def _public_key() -> Any:
    return serialization.load_pem_public_key(QODER_RSA_PUBLIC_KEY.encode("ascii"))


def rsa_encrypt_base64(data: str) -> str:
    encrypted = _public_key().encrypt(data.encode("utf-8"), padding.PKCS1v15())
    return base64.b64encode(encrypted).decode("ascii")


def aes_encrypt_cbc_base64(plaintext: str, key: str) -> str:
    raw = key.encode("ascii")
    encryptor = Cipher(algorithms.AES(raw), modes.CBC(raw)).encryptor()
    data = plaintext.encode("utf-8")
    pad = 16 - (len(data) % 16)
    data += bytes([pad]) * pad
    return base64.b64encode(encryptor.update(data) + encryptor.finalize()).decode("ascii")


def compute_sig_path(url: str) -> str:
    path = urlsplit(url).path
    return path.removeprefix("/algo")


def machine_id_path() -> Path:
    return default_data_dir() / MACHINE_ID_FILE


def get_machine_id() -> str:
    """A stable machine id: the local Qoder install's when it exists, else a
    persisted UUID."""
    candidates = [Path.home() / ".qoder" / ".auth" / "machine_id", machine_id_path()]
    for path in candidates:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    fresh = str(uuid.uuid4())
    try:
        path = machine_id_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(fresh, encoding="utf-8")
    except OSError:
        pass
    return fresh


def user_blob(credentials: CosyCredentials) -> tuple[str, str]:
    """The AES-encrypted account info and its RSA-wrapped key."""
    aes_key = uuid.uuid4().hex[:16]
    info = {
        "uid": credentials.user_id,
        "sid": "",
        "name": credentials.name or "",
        "email": credentials.email or "",
        "security_oauth_token": credentials.auth_token,
    }
    info_b64 = aes_encrypt_cbc_base64(json.dumps(info, separators=(",", ":"), ensure_ascii=False), aes_key)
    return info_b64, rsa_encrypt_base64(aes_key)


def cosy_headers(
    url: str,
    credentials: CosyCredentials,
    body: bytes | str | None,
    site: QoderSite,
    *,
    timestamp: str | None = None,
) -> dict[str, str]:
    """Sign one request as the plugin's ``cosyHeaders`` does."""
    if not credentials.user_id:
        raise ValueError("cosy: user id is empty")
    if not credentials.auth_token:
        raise ValueError("cosy: auth token is empty")
    if not credentials.machine_id:
        raise ValueError(f"{site.name}: the account has no machine id; sign in again")
    ts = timestamp or str(int(time.time()))
    info_b64, cosy_key = user_blob(credentials)
    payload = {
        "version": "v1",
        "requestId": str(uuid.uuid4()),
        "info": info_b64,
        "cosyVersion": site.cosy_version,
        "ideVersion": "",
    }
    payload_b64 = base64.b64encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).decode("ascii")
    sig_path = compute_sig_path(url)
    raw = b"" if body is None else (body.encode("utf-8") if isinstance(body, str) else body)
    digest = hashlib.md5()
    digest.update(payload_b64.encode("ascii"))
    digest.update(b"\n")
    digest.update(cosy_key.encode("ascii"))
    digest.update(b"\n")
    digest.update(ts.encode("ascii"))
    digest.update(b"\n")
    digest.update(raw)
    digest.update(b"\n")
    digest.update(sig_path.encode("utf-8"))
    sig = digest.hexdigest()
    m = credentials.machine_id
    return {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
        "Authorization": f"Bearer COSY.{payload_b64}.{sig}",
        "Cosy-Business-Product": site.business_product,
        "Cosy-Business-Type": "agent",
        "Cosy-ClientIp": m,
        "Cosy-ClientType": site.client_type,
        "Cosy-Data-Policy": "disagree",
        "Cosy-Date": ts,
        "Cosy-Key": cosy_key,
        "Cosy-MachineId": m,
        "Cosy-MachineToken": m,
        "Cosy-MachineType": "5",
        "Cosy-MachineOS": machine_os(),
        "Cosy-Scene": site.model_scene or "app",
        "Cosy-User": credentials.user_id,
        "Cosy-Version": site.cosy_version,
        "Login-Version": "v2",
    }


def chat_headers(
    url: str,
    credentials: CosyCredentials,
    body: bytes | str | None,
    site: QoderSite,
    model_key: str,
    model_source: str,
    identity: dict[str, str] | None = None,
) -> dict[str, str]:
    """A chat call's headers, as the plugin's ``chatHeaders`` builds them."""
    h = cosy_headers(url, credentials, body, site)
    h.pop("Cosy-ClientIp", None)
    h.pop("Cosy-MachineToken", None)
    h.pop("Cosy-MachineType", None)
    for key in ("Cosy-MachineCode", "Cosy-MachineToken", "Cosy-MachineType"):
        if identity and identity.get(key):
            h[key] = identity[key]
    host = machine_hostname()
    if host:
        h["Cosy-MachineHostname"] = host
    h.update(
        {
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
            "X-Model-Key": model_key,
            "X-Model-Source": model_source,
        }
    )
    return h


def lingma_headers(url: str, credentials: CosyCredentials, body: bytes | str | None, site: QoderSite) -> dict[str, str]:
    """A Lingma 1.0 chat's headers: the envelope with no scene or business
    headers, and an ``x-request-id``."""
    h = cosy_headers(url, credentials, body, site)
    for key in ("Cosy-Scene", "Cosy-Business-Product", "Cosy-Business-Type"):
        h.pop(key, None)
    h.update({"Accept": "text/event-stream", "Cache-Control": "no-cache", "x-request-id": str(uuid.uuid4())})
    return h


def open_api_headers(token: str, client_type: str = QODER_CLIENT_TYPE, cosy_version: str = QODER_COSY_VERSION) -> dict[str, str]:
    """The plain bearer header set the openapi host takes."""
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "Qoder",
        "Cosy-ClientType": client_type,
        "Cosy-Version": cosy_version,
    }
