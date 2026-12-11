"""Which profile a base URL belongs to — matched on host labels and path shape.

The host rule is the security boundary, not a convenience: a profile names the
station its endpoint belongs to, and a key must never be sent to a host that
merely ends in the same letters. ``api.deepseek.com.evil.example`` is not
DeepSeek, and a base URL whose *path* mentions a station is not that station
either. :func:`hoshimi.core.quota_profiles.safety.host_matches` matches on
label boundaries for exactly this reason.

The path rule is what tells two products of one company apart. Kimi's Coding
plan and its pay-as-you-go API share a host and a key format but not an
endpoint, and the path on the configured base URL is the only thing that says
which one the operator has.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from hoshimi.core.quota_profiles.profiles import PROFILES, QuotaProfile
from hoshimi.core.quota_profiles.safety import host_matches, path_of


def origin_of(url: str) -> str:
    """``scheme://host[:port]`` of ``url``, or ``""`` when it has none."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return ""
    if not parts.scheme or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        return ""
    return f"{parts.scheme.lower()}://{host}:{port}" if port else f"{parts.scheme.lower()}://{host}"


def _path_matches(profile: QuotaProfile, base_url: str) -> bool:
    if not profile.path_prefixes and not profile.path_exact:
        return True
    path = path_of(base_url)
    if profile.path_exact and path in profile.path_exact:
        return True
    return any(path.startswith(prefix) for prefix in profile.path_prefixes)


def detect(base_url: str, profiles: tuple[QuotaProfile, ...] = PROFILES) -> QuotaProfile | None:
    """The profile for ``base_url``, or ``None`` when no known station owns it.

    Order is the declaration order in :data:`PROFILES`, so a station that needs
    a path rule (Kimi's ``/coding``) is tried before one that matches its host
    alone would have been — and a base URL that matches a host but not that
    station's path falls through to the next profile rather than being claimed
    by the wrong one.
    """
    if not base_url:
        return None
    for profile in profiles:
        if host_matches(base_url, profile.hosts) and _path_matches(profile, base_url):
            return profile
    return None
