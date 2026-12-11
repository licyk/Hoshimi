"""What a station's account still has, for stations that are not this gateway's own lanes.

``hoshimi.core.quota`` reads rate-limit headers off responses the gateway was
sending anyway. This package is the other half: a deliberate read-only query
against a station's *balance or quota endpoint*, for the many providers that
are reached through a plain API key and a base URL and that expose nothing
unless asked.

Three things make that work for a station nobody here has seen:

- **Profiles** (:mod:`hoshimi.core.quota_profiles.profiles`) say which host
  exposes which endpoint and how to read the answer. They are data, not code:
  adding a station is one frozen dataclass.
- **Detection** (:mod:`hoshimi.core.quota_profiles.detect`) maps a base URL to
  a profile, matching host labels on their boundaries so a look-alike domain
  cannot borrow another station's endpoint — and with it, the caller's key.
- **Probing** (:mod:`hoshimi.core.quota_profiles.probe`) tries the documented
  endpoint shapes against the *same origin* and keeps what answers, for a
  station no profile names.

Everything here is read-only and GET-only. The security rules are in
:mod:`hoshimi.core.quota_profiles.safety` and are not optional: a query sends
the account's key to a URL derived from configuration, and the one way that
goes wrong is a URL that is not the station the operator named.
"""

from hoshimi.core.quota_profiles.detect import detect, origin_of
from hoshimi.core.quota_profiles.profiles import PROFILES, QuotaProfile, WindowSpec
from hoshimi.core.quota_profiles.query import QuotaReading, query_quota

__all__ = [
    "PROFILES",
    "QuotaProfile",
    "QuotaReading",
    "WindowSpec",
    "detect",
    "origin_of",
    "query_quota",
]
