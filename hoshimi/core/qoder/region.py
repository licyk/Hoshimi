"""The Qoder sites and every host the plugin protocol needs.

Aligned with magpie's ``@magpie-community/opencode-qoder-auth`` plugin
(0.2.112, ``packages/qoder/index.mjs`` ``SITES``): six providers, each a
subscription of its own.

| lane id              | site                                        |
|----------------------|---------------------------------------------|
| ``qodercli``         | qoder.com (international)                   |
| ``qodercli-cn``      | qoder.cn (Qoder CN)                         |
| ``qoder-team``       | qoder.com.cn (Qoder CN Teams households)    |
| ``qwenwork``         | gateway.qwenwork.cn (QwenWork public cloud) |
| ``qwenwork-intl``    | qwenwork.ai (QwenWork Intl)                 |
| ``qwenwork-enterprise`` | the enterprise's own domain (QwenWork)   |

An account can be served from a VPC instance (Qoder CN enterprise), a
dedicated domain (Qoder CN / Lingma 1.0), or an enterprise host (QwenWork
enterprise flagship); :func:`site_of` derives the per-account site from
what the sign-in kept on the account, as the plugin's ``siteOf`` does.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from urllib.parse import urlsplit

# The desktop app identity the plugin signs with: Cosy-ClientType 10 and the
# worker runtime version Qoder Desktop 0.6.8 ships (Cosy-Version). The CLI
# identity (ClientType 5) saw a reduced catalogue and no campaigns.
QODER_CLIENT_TYPE = "10"
QODER_COSY_VERSION = "1.1.107-hotfix.5"
QODER_BUSINESS_PRODUCT = "app"
QODER_MODEL_SCENE = "app"
QODER_SESSION_TYPE = "app"

QWENWORK_CLIENT_TYPE = "6"
QWENWORK_COSY_VERSION = "1.1.59"
QWENWORK_BUSINESS_PRODUCT = "qoder_work"
QWENWORK_SESSION_TYPE = "qoder_work"
QWENWORK_MODEL_SCENE = "qwork"

QD_MODELS_PATH = "/algo/api/v2/model/list?Encode=1"
QD_CHAT_PATH = "/algo/api/v2/service/pro/sse/agent_chat_generation?FetchKeys=llm_model_result&AgentId=agent_common&Encode=1"

# Enterprise dedicated-domain (Qoder CN 企业版专属域) client id: the IDE's
# production one, as magpie's DEDICATED_CLIENT.
DEDICATED_CLIENT_ID = "f5a7f67c-11a8-491e-8b8e-a07f2d0df4b7"
DEDICATED_VERSION_PATH = "/algo/api/v1/version"

# QwenWork Intl signs in through a device wrapper of its own (not the Ory
# issuer's client), as magpie's "qwenwork-intl" site does.
QWENWORK_INTL_DEVICE_CLIENT_ID = "cc65e5fc-05bd-4f5d-a4e8-0df19aa3d75a"
QWENWORK_INTL_DEVICE_REDIRECT = "qwenwork://"


@dataclass(frozen=True)
class QoderSite:
    """One provider's hosts and protocol constants."""

    id: str
    name: str
    client_id: str
    web: str
    openapi: str
    api: str
    redirect: str = ""
    device_web: str = ""
    device_client_id: str = ""
    device_redirect: str = ""
    device_chat: bool = False
    device_only: bool = False
    device_refresh_target: str = ""
    vpc_domain: str = ""
    org_label: bool = False
    enterprise_models: bool = False
    enterprise_quota_path: str = ""
    model_scene: str = ""
    list_all_models: bool = False
    business_product: str = QODER_BUSINESS_PRODUCT
    session_type: str = QODER_SESSION_TYPE
    client_type: str = QODER_CLIENT_TYPE
    cosy_version: str = QODER_COSY_VERSION
    system_prompt: str = ""
    fallback_models: tuple[dict, ...] = ()
    pat: bool = True
    checkin: bool = True
    free_pricing: bool = True
    paid_continue: bool = True
    usage_path: str = ""
    wallets_path: str = ""
    user_info_path: str = "/api/v1/userinfo"
    pat_manage_url: str = ""
    free_credits_page: str = ""
    # set per account by site_of()
    vpc: str = ""
    dedicated: str = ""
    dedicated_api: str = ""
    enterprise_host: str = ""
    lingma: bool = False

    @property
    def models_url(self) -> str:
        return self.api + QD_MODELS_PATH

    @property
    def chat_url(self) -> str:
        return self.api + QD_CHAT_PATH

    @property
    def exchange_url(self) -> str:
        return self.openapi + "/api/v1/jobToken/exchange"

    @property
    def job_refresh_url(self) -> str:
        return self.openapi + "/api/v1/jobToken/refresh"

    @property
    def device_refresh_url(self) -> str:
        return self.openapi + "/api/v1/deviceToken/refresh"

    @property
    def device_poll_path(self) -> str:
        return "/api/v1/deviceToken/poll"

    @property
    def job_token_url(self) -> str:
        return "/api/v1/me/jobToken"

    @property
    def user_info_url(self) -> str:
        return self.openapi + self.user_info_path

    @property
    def device_login_url(self) -> str:
        return (self.device_web or self.web) + "/device/selectAccounts"

    @property
    def effective_device_client_id(self) -> str:
        return self.device_client_id or self.client_id

    @property
    def effective_device_redirect(self) -> str:
        return self.device_redirect or self.redirect


SITES: dict[str, QoderSite] = {
    "qodercli": QoderSite(
        id="qodercli",
        name="Qoder",
        client_id="732aef47-9cf2-46a2-95fe-4cebb5d0d1fa",
        web="https://qoder.com",
        openapi="https://openapi.qoder.sh",
        api="https://api3.qoder.sh",
        enterprise_models=True,
        enterprise_quota_path="/api/v2/quota/usage",
        pat_manage_url="https://qoder.com/account/integrations",
        free_credits_page="https://docs.qoder.com/events/100credits",
    ),
    "qodercli-cn": QoderSite(
        id="qodercli-cn",
        name="Qoder CN",
        client_id="e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb",
        web="https://qoder.cn",
        openapi="https://openapi.qoder.com.cn",
        api="https://gateway.qoder.com.cn",
        device_chat=True,
        vpc_domain="vpc.qoder.com.cn",
        pat_manage_url="https://qoder.cn/account/integrations",
        free_credits_page="https://docs.qoder.cn/events/100credits",
    ),
    "qoder-team": QoderSite(
        id="qoder-team",
        name="Qoder Teams",
        client_id="e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb",
        web="https://qoder.com.cn",
        openapi="https://openapi.qoder.com.cn",
        api="https://gateway.qoder.com.cn",
        device_chat=True,
        vpc_domain="vpc.qoder.com.cn",
        org_label=True,
        pat_manage_url="https://qoder.com.cn/account/integrations",
        free_credits_page="https://docs.qoder.cn/events/100credits",
    ),
    "qwenwork": QoderSite(
        id="qwenwork",
        name="QwenWork",
        client_id="e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb",
        web="https://gateway.qwenwork.cn",
        openapi="https://gateway.qwenwork.cn",
        api="https://gateway.qwenwork.cn",
        redirect="qwenwork-cn://",
        device_only=True,
        device_refresh_target="c",
        model_scene=QWENWORK_MODEL_SCENE,
        list_all_models=True,
        business_product=QWENWORK_BUSINESS_PRODUCT,
        session_type=QWENWORK_SESSION_TYPE,
        client_type=QWENWORK_CLIENT_TYPE,
        cosy_version=QWENWORK_COSY_VERSION,
        pat=False,
        checkin=False,
        wallets_path="/api/v1/adapter/user/wallets",
        usage_path="/api/v1/adapter/user/account-context?include=user,plan,quota",
        user_info_path="/api/v1/adapter/user/account-context?include=user,plan,quota,page,data_sharing",
        system_prompt="You are QwenWork (qw), a helpful assistant. Use the instructions below and the tools available to you to assist the user.",
        pat_manage_url="",
        free_credits_page="",
    ),
    "qwenwork-intl": QoderSite(
        id="qwenwork-intl",
        name="QwenWork Intl",
        client_id="qwenwork-desktop-app",
        web="https://qwenwork.ai",
        openapi="https://gateway.qwenwork.ai",
        api="https://gateway.qwenwork.ai",
        redirect="https://gateway.qwenwork.ai/oauth/callback",
        device_web="https://gateway.qwenwork.ai",
        device_client_id=QWENWORK_INTL_DEVICE_CLIENT_ID,
        device_redirect=QWENWORK_INTL_DEVICE_REDIRECT,
        device_only=True,
        device_refresh_target="c",
        model_scene=QWENWORK_MODEL_SCENE,
        list_all_models=True,
        business_product=QWENWORK_BUSINESS_PRODUCT,
        session_type=QWENWORK_SESSION_TYPE,
        client_type=QWENWORK_CLIENT_TYPE,
        cosy_version=QWENWORK_COSY_VERSION,
        pat=False,
        checkin=False,
        free_pricing=False,
        paid_continue=False,
        wallets_path="/api/v1/adapter/user/wallets",
        usage_path="/api/v1/adapter/user/account-context?include=user,plan,quota",
        user_info_path="/api/v1/adapter/user/account-context?include=user,plan,quota,page,data_sharing",
        system_prompt="You are QwenWork (qw), a helpful assistant. Use the instructions below and the tools available to you to assist the user.",
        pat_manage_url="",
        free_credits_page="",
    ),
    "qwenwork-enterprise": QoderSite(
        id="qwenwork-enterprise",
        name="QwenWork 企业版",
        client_id="e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb",
        web="https://gateway.qwenwork.cn",
        openapi="https://gateway.qwenwork.cn",
        api="https://gateway.qwenwork.cn",
        redirect="qwenwork-cn://",
        device_only=True,
        device_refresh_target="c",
        model_scene=QWENWORK_MODEL_SCENE,
        list_all_models=True,
        business_product=QWENWORK_BUSINESS_PRODUCT,
        session_type=QWENWORK_SESSION_TYPE,
        client_type=QWENWORK_CLIENT_TYPE,
        cosy_version=QWENWORK_COSY_VERSION,
        pat=False,
        checkin=False,
        usage_path="/api/v1/adapter/user/account-context?include=user,plan,quota",
        user_info_path="/api/v1/adapter/user/account-context?include=user,plan,quota,page,data_sharing",
        system_prompt="You are QwenWork (qw), a helpful assistant. Use the instructions below and the tools available to you to assist the user.",
        pat_manage_url="",
        free_credits_page="",
    ),
}

# Backwards-compatible names for the two original lanes.
GLOBAL = SITES["qodercli"]
CN = SITES["qodercli-cn"]


def site_of(site: QoderSite, account: dict) -> QoderSite:
    """The site an account is served from: VPC, dedicated domain, or
    enterprise host as the sign-in kept on the account (magpie's ``siteOf``)."""
    host = str(account.get("enterprise_host") or "").strip()
    if host:
        base = f"https://{host}"
        return replace(site, web=base, openapi=base, api=base, vpc=host, redirect="", enterprise_host=host)
    dedicated = str(account.get("dedicated") or "").strip()
    if dedicated:
        if account.get("lingma"):
            return lingma_site(site, dedicated)
        return dedicated_site(site, dedicated, str(account.get("dedicated_api") or ""))
    vpc = account.get("vpc")
    if vpc in (None, ""):
        return site
    derived = vpc_site(site, str(vpc))
    if derived is None:
        raise ValueError(f"{site.name}: the account's VPC instance {vpc!r} isn't one; sign in again")
    return derived


def vpc_instance(value: str, domain: str) -> str:
    """The instance name a VPC input names: a bare name (``acme``), or one of
    its hosts (``acme.vpc.qoder.com.cn``, ``acme-openapi.…`` etc.), as
    magpie's ``vpcInstance`` reads it; "" when it names none."""
    text = str(value or "").strip().lower()
    if not text or not domain:
        return ""
    if "://" in text:
        parts = urlsplit(text)
        if parts.scheme != "https" or parts.username or parts.password or parts.port or parts.query or parts.fragment:
            return ""
        if parts.path not in ("", "/"):
            return ""
        text = parts.hostname or ""
        if not text:
            return ""
    if text.count(".") == 3 and all(p.isdigit() for p in text.split(".")):
        return ""
    name = text
    if text.endswith("." + domain):
        name = text[: -(len(domain) + 1)]
        if name.endswith(("-openapi", "-gateway")):
            name = name[: -len("-openapi")]
    elif "." in text:
        return ""
    if not name or not all(c.isalnum() or c == "-" for c in name):
        return ""
    if not (name[0].isalnum() and name[-1].isalnum()):
        return ""
    return name


def vpc_site(site: QoderSite, instance: str) -> QoderSite | None:
    name = vpc_instance(instance, site.vpc_domain)
    if not name:
        return None
    d = site.vpc_domain
    return replace(
        site,
        web=f"https://{name}.{d}",
        openapi=f"https://{name}-openapi.{d}",
        api=f"https://{name}-gateway.{d}",
        vpc=name,
    )


def dedicated_origin(value: str) -> str:
    """The https origin of a dedicated-domain input (dropping any path), or
    "" when it isn't one."""
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    parts = urlsplit(text)
    if parts.scheme != "https" or parts.username or parts.password or not parts.hostname:
        return ""
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"https://{host}" + (f":{parts.port}" if parts.port else "")


def dedicated_host(origin: str, suffix: str) -> str:
    parts = urlsplit(origin)
    host = parts.hostname or ""
    if not host or ":" in host or host.replace(".", "").isdigit():
        return origin
    if "." not in host or host.startswith(".") or host.endswith("."):
        return origin
    head, tail = host.split(".", 1)
    new_host = f"{head}{suffix}.{tail}"
    return f"{parts.scheme}://{new_host}" + (f":{parts.port}" if parts.port else "")


def dedicated_site(site: QoderSite, domain: str, api: str = "") -> QoderSite:
    origin = dedicated_origin(domain)
    if not origin:
        raise ValueError(f"{site.name}: the account's dedicated domain {domain!r} isn't one; sign in again")
    host = urlsplit(origin).netloc
    chat = dedicated_origin(api) or dedicated_host(origin, "-gateway") if api else dedicated_host(origin, "-gateway")
    return replace(
        site,
        web=origin,
        openapi=dedicated_host(origin, "-openapi"),
        api=chat,
        client_id=DEDICATED_CLIENT_ID,
        redirect="",
        vpc=host,
        dedicated=host,
        dedicated_api=chat if chat != dedicated_host(origin, "-gateway") else "",
    )


LINGMA_VERSION = "2.5.18"


def lingma_site(site: QoderSite, domain: str) -> QoderSite:
    origin = dedicated_origin(domain)
    if not origin:
        raise ValueError(f"{site.name}: the account's dedicated domain {domain!r} isn't one; sign in again")
    host = urlsplit(origin).netloc
    return replace(
        site,
        web=origin,
        openapi=origin,
        api=origin,
        vpc=host,
        dedicated=host,
        lingma=True,
        client_type="0",
        cosy_version=LINGMA_VERSION,
        model_scene="assistant",
        session_type="assistant",
    )


def site_for(provider_id: str) -> QoderSite:
    return SITES.get(provider_id, SITES["qodercli"])


# The two original region names kept for callers that only need the two base
# lanes; ``region_for`` resolves any of the six lanes.
def region_for(provider_id: str) -> QoderSite:
    return site_for(provider_id)


REGIONS: dict[str, QoderSite] = {s.id: s for s in SITES.values()}
BY_PROVIDER: dict[str, QoderSite] = REGIONS


def normalize_base_url(url: str) -> str:
    trimmed = str(url or "").strip()
    if not trimmed:
        return ""
    if "://" not in trimmed:
        trimmed = f"https://{trimmed}"
    return trimmed if trimmed.endswith("/") else f"{trimmed}/"
