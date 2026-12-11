"""The rules a quota query may not break: where it may go, and what it may send.

A quota query is a GET with the account's key in a header, to a URL built from
the operator's configuration. Every rule here exists because of one way that
can go wrong:

- a look-alike host (``api.deepseek.com.evil.example``) borrowing a profile's
  endpoint, and with it the key;
- a redirect carrying the ``Authorization`` header to somewhere else;
- a station's error page, or a huge body, being read as an answer.

The rules are deliberately strict and deliberately boring. A station that
cannot be queried safely is one this package refuses to query at all, and says
so — a missing number is a small loss next to a leaked key.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
"""A quota answer is a small JSON document. Anything past this is not one."""

MIN_TIMEOUT_SECONDS = 2.0
MAX_TIMEOUT_SECONDS = 30.0
DEFAULT_TIMEOUT_SECONDS = 15.0


class UnsafeEndpoint(ValueError):
    """A quota endpoint this package will not send a credential to."""


def host_of(url: str) -> str:
    """The lower-cased host of ``url``, without a trailing dot or brackets."""
    try:
        host = urlsplit(url.strip()).hostname or ""
    except ValueError:
        return ""
    return host.strip().rstrip(".").lower()


def host_matches(url: str, hosts: tuple[str, ...] | list[str]) -> bool:
    """Is ``url``'s host one of ``hosts``, or a subdomain of one?

    Matching is on label boundaries, so ``api.deepseek.com`` matches
    ``deepseek.com`` only as a *subdomain* — and ``deepseek.com.evil.example``
    matches nothing at all. That is the whole point: a profile says which
    station an endpoint belongs to, and a suffix that merely ends in the same
    letters is a different station.
    """
    host = host_of(url)
    if not host:
        return False
    for candidate in hosts:
        name = candidate.strip().rstrip(".").lower()
        if not name:
            continue
        if host == name or host.endswith("." + name):
            return True
    return False


def path_of(url: str) -> str:
    """The lower-cased path of ``url``, without its query string or fragment."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    return (parts.path or "").lower()


def is_loopback(host: str) -> bool:
    name = host.strip().rstrip(".").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    return address.is_loopback or (address.version == 6 and address.ipv4_mapped is not None and address.ipv4_mapped.is_loopback)


def check_endpoint(url: str, *, allow_http: bool = False) -> str:
    """Return ``url`` when a credential may be sent to it, or raise :class:`UnsafeEndpoint`.

    HTTPS is required unless the host is loopback (a station on this machine)
    or the caller explicitly allowed plain HTTP. Nothing else is inferred:
    a scheme, host or port this function does not recognise is refused rather
    than passed through on the assumption that it is fine.
    """
    candidate = (url or "").strip()
    if not candidate:
        raise UnsafeEndpoint("quota endpoint is empty")
    try:
        parts = urlsplit(candidate)
    except ValueError as exc:
        raise UnsafeEndpoint(f"quota endpoint is not a URL: {exc}") from None
    if parts.scheme not in ("http", "https"):
        raise UnsafeEndpoint(f"quota endpoint must be http(s), not {parts.scheme or 'no scheme'!r}")
    host = (parts.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise UnsafeEndpoint("quota endpoint has no host")
    if parts.scheme == "http" and not (allow_http or is_loopback(host)):
        raise UnsafeEndpoint("quota endpoint must use HTTPS (loopback excepted)")
    if parts.username or parts.password:
        raise UnsafeEndpoint("quota endpoint must not carry credentials in its URL")
    return candidate


def same_origin(a: str, b: str) -> bool:
    """Do two URLs share scheme, host and port? Used to keep a probe on the station it started from."""
    try:
        first, second = urlsplit(a.strip()), urlsplit(b.strip())
    except ValueError:
        return False
    return (
        first.scheme.lower() == second.scheme.lower()
        and (first.hostname or "").lower() == (second.hostname or "").lower()
        and _port(first) == _port(second)
    )


def _port(parts: object) -> int | None:
    scheme = getattr(parts, "scheme", "").lower()
    try:
        port = getattr(parts, "port", None)
    except ValueError:
        return None
    if port is not None:
        return int(port)
    return 443 if scheme == "https" else 80 if scheme == "http" else None
