"""Which host exposes which quota endpoint, and how to read what it answers.

A profile is data. The stations here are the ones a gateway reached with an
API key and a base URL — the shape this package can query — and each entry
says where that station keeps its numbers and which JSON paths hold them.
Adding a station is one frozen dataclass; nothing else changes.

``endpoint`` may be absolute (``https://api.deepseek.com/user/balance``) or
rooted at the account's own origin (``{origin}/coding/v1/usages``). The second
form is what a station with regional domains needs: the operator's key only
works against the region they configured, so the query follows the configured
host instead of a hard-coded one.

Two details are carried over from the reference implementation these profiles
were written against, because both are places a plausible-looking profile is
wrong:

- a station that sells *both* credit and a subscription exposes two different
  endpoints for two different keys, and the path on the base URL says which
  one the operator has (``api.kimi.com/coding`` is the plan; ``/v1`` is not);
- ``is_available`` on a balance answer means "enough to call", not "the key
  still works" — a zero balance is a real answer, not an expired credential.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Path = tuple[Any, ...]
"""A path into a JSON document: object keys, and ``int`` for list indices."""

AuthKind = Literal["bearer", "header", "query", "none"]


@dataclass(frozen=True)
class WindowSpec:
    """How to read one window out of a quota answer.

    Every path is optional: a station that reports ``used`` and ``total`` but
    not ``remaining`` gets the third derived, and one that reports only a
    balance gets a single window with no ceiling.
    """

    name: str
    used: Path | None = None
    total: Path | None = None
    remaining: Path | None = None
    unit: str = "credit"
    resets_at: Path | None = None
    """ISO 8601 string, or epoch seconds/milliseconds — both are normalised."""
    collection: Path | None = None
    """Read one window per item of the array at this path (a station's tier list)."""
    name_key: Path | None = None
    """Which field of a collection item names the window."""


@dataclass(frozen=True)
class QuotaProfile:
    """One station's quota endpoint, and how to read it."""

    id: str
    hosts: tuple[str, ...]
    endpoint: str
    windows: tuple[WindowSpec, ...]
    path_prefixes: tuple[str, ...] = ()
    """Only match when the base URL's path starts with one of these (``/coding``)."""
    path_exact: tuple[str, ...] = ()
    """Only match when the base URL's path is exactly one of these."""
    auth: AuthKind = "bearer"
    auth_header: str = "Authorization"
    auth_prefix: str = "Bearer "
    plan: Path | None = None
    is_valid: Path | None = None
    """A field that says the credential itself is rejected (not merely empty)."""
    headers: tuple[tuple[str, str], ...] = ()
    query: tuple[tuple[str, str], ...] = ()
    method: Literal["GET", "POST"] = "GET"
    body: str = ""
    unit: str = "credit"
    """What a bare ``available`` means, for readers that want one number."""
    primary: int = 0
    """Which window ``available`` mirrors; the one an operator most needs to see."""
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


# -- balance stations ------------------------------------------------------ #
# One number: what is left to spend. The endpoint is a documented account API
# on the same origin as the inference base URL.

DEEPSEEK = QuotaProfile(
    id="deepseek",
    hosts=("api.deepseek.com",),
    endpoint="https://api.deepseek.com/user/balance",
    windows=(WindowSpec("balance", remaining=("balance_infos", 0, "total_balance"), unit="CNY"),),
    notes="balance_infos is per currency; the first entry is the one the account is billed in.",
)

STEPFUN = QuotaProfile(
    id="stepfun",
    hosts=("api.stepfun.com", "api.stepfun.ai"),
    endpoint="{origin}/v1/accounts",
    windows=(WindowSpec("balance", remaining=("balance",), unit="CNY"),),
)

SILICONFLOW = QuotaProfile(
    id="siliconflow",
    hosts=("api.siliconflow.cn", "api.siliconflow.com"),
    endpoint="{origin}/v1/user/info",
    windows=(WindowSpec("balance", remaining=("data", "balance"), total=("data", "totalBalance"), unit="CNY"),),
    plan=("data", "level"),
)

OPENROUTER = QuotaProfile(
    id="openrouter",
    hosts=("openrouter.ai",),
    endpoint="https://openrouter.ai/api/v1/credits",
    windows=(WindowSpec("credits", remaining=("data", "total_credits"), used=("data", "total_usage"), unit="USD"),),
    unit="USD",
)

NOVITA = QuotaProfile(
    id="novita",
    hosts=("api.novita.ai",),
    endpoint="https://api.novita.ai/v3/user/balance",
    windows=(WindowSpec("balance", remaining=("data", "credit_balance"), unit="USD"),),
    unit="USD",
)

MIMO = QuotaProfile(
    id="mimo",
    hosts=("api.xiaomimimo.com",),
    endpoint="{origin}/v1/platform/balance",
    windows=(WindowSpec("balance", remaining=("data", "balance"), unit="CNY"),),
    notes="Pay-as-you-go (sk- keys). The Token Plan is a different host and key: see MIMO_TOKEN_PLAN.",
)

API88 = QuotaProfile(
    id="88api",
    hosts=("88api.ai", "88api.net"),
    endpoint="{origin}/api/user/self",
    windows=(WindowSpec("quota", remaining=("data", "quota"), used=("data", "used_quota"), unit="quota"),),
    notes="A New API deployment: quota is in the deployment's own unit, not a currency.",
)

# -- subscription stations ------------------------------------------------- #
# Several windows at once (five hours, a week, a month). ``primary`` picks the
# one ``available`` mirrors: the window that runs out first is what an operator
# needs to see, which is usually the shortest.

KIMI = QuotaProfile(
    id="kimi",
    hosts=("api.kimi.com", "api.kimi.ai"),
    path_prefixes=("/coding",),
    endpoint="{origin}/coding/v1/usages",
    windows=(
        WindowSpec("5h", collection=("data", "limits"), name_key=("name",), used=("used",), total=("limit",), remaining=("remaining",), unit="request", resets_at=("reset_at",)),
    ),
    primary=0,
    unit="request",
    notes="The Coding data plane's API root is {host}/coding/v1 in both regions; the key only works against its own region.",
)

ZHIPU = QuotaProfile(
    id="zhipu",
    hosts=("bigmodel.cn", "api.z.ai"),
    endpoint="https://open.bigmodel.cn/api/monitor/usage/quota/limit",
    windows=(
        WindowSpec("5h", used=("data", "used"), total=("data", "limit"), remaining=("data", "remaining"), unit="token", resets_at=("data", "reset_time")),
    ),
    plan=("data", "planName"),
    unit="token",
)

MINIMAX = QuotaProfile(
    id="minimax",
    hosts=("api.minimaxi.com", "api.minimax.cn", "api.minimax.io"),
    endpoint="{origin}/v1/quotas",
    windows=(
        WindowSpec("5h", collection=("data", "tiers"), name_key=("name",), used=("used",), total=("total",), remaining=("remaining",), unit="token", resets_at=("reset_at",)),
    ),
    unit="token",
)

ZENMUX = QuotaProfile(
    id="zenmux",
    hosts=("zenmux.ai",),
    endpoint="{origin}/api/v1/quota",
    windows=(WindowSpec("balance", remaining=("data", "balance"), unit="USD"),),
    unit="USD",
)

OPENCODE_GO = QuotaProfile(
    id="opencode_go",
    hosts=("opencode.ai",),
    path_prefixes=("/zen/go", "/inference/go"),
    endpoint="{origin}/zen/go/usage",
    windows=(
        WindowSpec("5h", collection=("data", "windows"), name_key=("label",), used=("used",), total=("limit",), remaining=("remaining",), unit="USD", resets_at=("resets_at",)),
    ),
    unit="USD",
    notes="Zen's pay-as-you-go entry points (/zen/v1, /inference/v1) expose no usage API at all.",
)

COMMAND_CODE = QuotaProfile(
    id="command_code",
    hosts=("api.commandcode.ai",),
    path_exact=("/provider", "/provider/v1"),
    endpoint="https://api.commandcode.ai/provider/quota",
    windows=(
        WindowSpec("window", collection=("windows",), name_key=("name",), used=("used",), total=("limit",), remaining=("remaining",), unit="credit", resets_at=("resets_at",)),
    ),
)

OLLAMA_CLOUD = QuotaProfile(
    id="ollama_cloud",
    hosts=("ollama.com",),
    endpoint="{origin}/api/me/usage",
    windows=(WindowSpec("monthly", used=("used",), total=("limit",), remaining=("remaining",), unit="token", resets_at=("resets_at",)),),
    unit="token",
    notes="Local Ollama (localhost:11434) has no quota and is not matched by this host list.",
)

MIMO_TOKEN_PLAN = QuotaProfile(
    id="mimo_token_plan",
    hosts=("token-plan-cn.xiaomimimo.com",),
    endpoint="{origin}/v1/quotas",
    windows=(
        WindowSpec("plan", collection=("data", "tiers"), name_key=("name",), used=("used",), total=("total",), remaining=("remaining",), unit="token", resets_at=("reset_at",)),
    ),
    unit="token",
    notes="Token Plan (tp- keys). Pay-as-you-go api.xiaomimimo.com is a different key and endpoint: see MIMO.",
)

VOLCENGINE = QuotaProfile(
    id="volcengine",
    hosts=("volces.com",),
    path_prefixes=("/api/plan", "/api/coding"),
    endpoint="{origin}/api/plan/v3",
    auth="header",
    auth_header="Authorization",
    auth_prefix="",
    windows=(
        WindowSpec("session", collection=("Result", "UsageList"), name_key=("Name",), used=("Used",), total=("Limit",), remaining=("Remaining",), unit="token"),
    ),
    unit="token",
    notes="Agent Plan (/api/plan[/v3]) and Coding Plan (/api/coding[/v3]). DouBaoSeed pay-as-you-go (/api/v3) has no plan quota.",
)


PROFILES: tuple[QuotaProfile, ...] = (
    DEEPSEEK,
    STEPFUN,
    SILICONFLOW,
    OPENROUTER,
    NOVITA,
    MIMO,
    API88,
    KIMI,
    ZHIPU,
    MINIMAX,
    ZENMUX,
    OPENCODE_GO,
    COMMAND_CODE,
    OLLAMA_CLOUD,
    MIMO_TOKEN_PLAN,
    VOLCENGINE,
)
