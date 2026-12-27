"""Effective settings (config file) as clients see them, and how to change them."""

from __future__ import annotations

import copy
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Request
from pydantic import Field

from hoshimi.api.deps import ServicesDep
from hoshimi.api.errors import ERROR_RESPONSES
from hoshimi.api.playground import PlaygroundRunner
from hoshimi.core.agent.approval import DEFAULT_APPROVAL, approval_mode
from hoshimi.core.agent.terminals import DEFAULT_COMMAND_TIMEOUT_MINUTES, available_shells, default_shell
from hoshimi.core.agent.tools import GROUPS
from hoshimi.core.config import Settings, save_settings, settings_from_dict, settings_to_dict, validate_settings
from hoshimi.core.context import Services
from hoshimi.core.errors import ValidationError
from hoshimi.core.record import Record

router = APIRouter(prefix="/v1", tags=["settings"])


class ServerView(Record):
    """``server.*`` as configured. ``port`` is the configured first port; the bound one is ``SettingsView.listening``."""

    host: str
    port: int
    strict_port: bool = False
    access_token_configured: bool
    model_api_key_configured: bool
    allow_cidrs: list[str]
    allow_hosts: list[str]
    allow_origins: list[str]
    default_model: str | None
    auto_refresh: bool
    auto_checkin: bool
    check_updates: bool = True
    model_catalog_scope: Literal["provider", "account", "bare"] = "provider"
    stats_auto_clean: bool = True
    stats_keep_days: int = 90


class ListeningView(Record):
    """The socket this process actually serves on.

    ``port`` is the bound port and ``requested_port`` the one the search
    started from (``server.port``, or ``serve --port``). ``fallback`` says the
    requested port was taken and the search moved on — a fact about this run,
    not a pending change, so it never sets ``restart_required``.
    """

    host: str
    port: int
    requested_port: int
    fallback: bool = False


class NetworkView(Record):
    mode: str = "auto"
    proxy_configured: bool = False
    system_proxy: bool = False


class ProviderView(Record):
    id: str
    enabled: bool
    accounts: int
    options: list[str]
    network: NetworkView = Field(default_factory=lambda: NetworkView(mode="inherit"))
    client_profile: str | None = None


def network_view(raw: dict[str, Any], default: str = "auto") -> NetworkView:
    return NetworkView(mode=raw.get("mode", default), proxy_configured=bool(raw.get("proxy")), system_proxy=bool(raw.get("system_proxy")))


class PlaygroundSettingsView(Record):
    """``playground.*``.

    ``system_prompt`` goes first in every Playground conversation (empty sends
    none); ``title_model`` names conversations (empty: the conversation's own
    model); ``vision_model`` describes images for a model that cannot read
    them (``auto`` picks one, ``off`` never asks).
    """

    system_prompt: str = ""
    title_model: str = ""
    vision_model: str = "auto"
    tools: list[str] = Field(default_factory=lambda: list(GROUPS))
    """The built-in tools turned on: ``read``, ``apply_patch``, ``terminal``, ``web_search``, ``web_fetch`` (all of them by default)."""
    workspace: str = ""
    """Where the tools work, as configured; empty for the default."""
    workspace_path: str = ""
    """Where the tools work, in effect."""
    approval: Literal["ask", "workspace", "review", "full"] = "review"
    """When tools ask first, and whom: ``review`` has the reviewer model judge commands, file changes and anything outside the
    workspace (asking the user when it cannot); ``ask`` asks the user before those; ``workspace`` asks the user only before
    reaching outside the workspace; ``full`` never asks. Each conversation can choose its own. ``auto`` is read as ``workspace``."""
    review_model: str = ""
    """The model that reviews calls in ``review`` mode; empty: the conversation's own."""
    shell: str = "auto"
    """The shell commands run in when a call names none: ``auto``, or ``bash``, ``zsh``, ``sh``, ``pwsh``, ``powershell`` or ``cmd``."""
    shell_in_effect: str = ""
    """The shell they run in, in effect (``auto`` resolved, or the one chosen when it is not installed)."""
    shells: list[str] = Field(default_factory=list)
    """The shells installed on this machine."""
    command_timeout_minutes: int = DEFAULT_COMMAND_TIMEOUT_MINUTES
    """How long a command may run from its start before it is stopped (minutes, 1 to 1440), including background sessions;
    changing it applies to commands started after the change."""
    search: dict[str, Any] = Field(default_factory=dict)
    """The engine pool for ``web_search``: engines, disabled, order, keys, searxng_url, instances, language, region,
    cache_minutes. Empty is the default pool."""
    auto_compact: bool = True
    """Compact a conversation by itself as it nears its model's context window."""
    compact_threshold: float = 0.85
    """The share of the window at which a conversation is compacted (0.5 to 0.95)."""
    compact_model: str = ""
    """The model that writes the summary; empty: the conversation's own."""


class SettingsView(Record):
    """Settings as returned to clients: only key presence is disclosed.

    ``restart_required`` says a saved ``server.host``/``server.port`` has not
    taken effect: the socket is bound once, at start, and a settings save
    cannot move it. Compared against the values this process was *started
    with*, not the socket itself, so a port that fell back to the next free
    one (or a ``--port`` override) is not reported as a pending change no
    restart would resolve. False when the process did not bind a socket of
    its own (an embedder, a test, the schema generator).
    """

    data_dir: str
    config_path: str
    server: ServerView
    providers: list[ProviderView]
    network: NetworkView = Field(default_factory=NetworkView)
    playground: PlaygroundSettingsView = Field(default_factory=PlaygroundSettingsView)
    restart_required: bool = False
    listening: ListeningView | None = None


def listening_view(state: Any) -> ListeningView | None:
    """Where this process listens, from the app state; None when it bound no socket of its own."""
    port = getattr(state, "bound_port", None)
    if port is None:
        return None
    requested = getattr(state, "requested_port", None)
    requested = port if requested is None else requested
    return ListeningView(host=getattr(state, "bound_host", None) or "", port=port, requested_port=requested, fallback=requested != 0 and port != requested)


def _view(services: Services, request: Request | None = None) -> SettingsView:
    settings = services.settings
    started = getattr(request.app.state, "started_listen", None) if request is not None else None
    return SettingsView(
        data_dir=str(services.data_dir),
        restart_required=started is not None and tuple(started) != (settings.host, settings.port),
        listening=listening_view(request.app.state) if request is not None else None,
        config_path=str(services.config_path),
        network=network_view(settings.network.as_dict()),
        playground=PlaygroundSettingsView(
            system_prompt=settings.playground_system_prompt,
            title_model=settings.playground_title_model,
            vision_model=settings.playground_vision_model,
            tools=list(settings.playground_tools),
            workspace=settings.playground_workspace,
            workspace_path=str(PlaygroundRunner(services).workspace()),
            approval=approval_mode(settings.playground_approval) or DEFAULT_APPROVAL,
            review_model=settings.playground_review_model,
            shell=settings.playground_shell,
            shell_in_effect=default_shell(settings.playground_shell).kind,
            shells=available_shells(),
            command_timeout_minutes=settings.playground_command_timeout_minutes,
            search=dict(settings.playground_search),
            auto_compact=settings.playground_auto_compact,
            compact_threshold=settings.playground_compact_threshold,
            compact_model=settings.playground_compact_model,
        ),
        server=ServerView(
            host=settings.host,
            port=settings.port,
            strict_port=settings.strict_port,
            access_token_configured=bool(settings.access_token),
            model_api_key_configured=bool(settings.model_api_key),
            allow_cidrs=list(settings.allow_cidrs),
            allow_hosts=list(settings.allow_hosts),
            allow_origins=list(settings.allow_origins),
            default_model=settings.default_model,
            auto_refresh=settings.auto_refresh,
            auto_checkin=settings.auto_checkin,
            check_updates=settings.check_updates,
            model_catalog_scope=settings.model_catalog_scope,
            stats_auto_clean=settings.stats_auto_clean,
            stats_keep_days=settings.stats_keep_days,
        ),
        providers=[
            ProviderView(
                id=pid,
                enabled=cfg.enabled,
                accounts=len(cfg.accounts),
                options=sorted(cfg.options),
                network=network_view(cfg.options.get("network") or {}, "inherit"),
                client_profile=cfg.options.get("client_profile", "sdk") if pid == "cline" else None,
            )
            for pid, cfg in sorted(settings.providers.items())
        ],
    )


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


@router.get("/settings", operation_id="get_settings")
def get_settings(services: ServicesDep, request: Request) -> SettingsView:
    return _view(services, request)


@router.patch("/settings", operation_id="update_settings", responses=ERROR_RESPONSES)
def update_settings(
    services: ServicesDep,
    request: Request,
    patch: Annotated[dict[str, Any], Body(description="Partial settings, deep-merged into the config file. A server.access_token set to null is cleared.")],
) -> SettingsView:
    """Merge ``patch`` into the config file and into the running gateway alike.

    The second half is the point of this endpoint. Saving to the file alone
    would mean the account an operator just added does not exist until the
    process restarts — and a web UI that says "added" while the pool still
    refuses the id is lying to them.
    """
    data = settings_to_dict(services.settings)
    # The per-account switch has one door: its own endpoint. A settings save
    # must never set it — and when a client replaces `accounts` without naming
    # it (an older client that does not know about the switch), keep the state
    # each existing account already had rather than silently turning it on.
    providers_patch = patch.get("providers")
    if isinstance(providers_patch, dict):
        for pid, raw in providers_patch.items():
            accounts = raw.get("accounts") if isinstance(raw, dict) else None
            if not isinstance(accounts, list):
                continue
            if any(isinstance(account, dict) and "enabled" in account for account in accounts):
                raise ValidationError("Use the account's switch endpoint to change whether an account is enabled.")
            current_cfg = services.settings.providers.get(pid)
            current_off = {str(entry.get("id") or f"{pid}-{index}") for index, entry in enumerate(current_cfg.accounts if current_cfg else []) if entry.get("enabled") is False}
            if current_off:
                for index, account in enumerate(accounts):
                    if isinstance(account, dict) and str(account.get("id") or f"{pid}-{index}") in current_off:
                        account["enabled"] = False
    merged = _deep_merge(data, patch)
    try:
        updated = settings_from_dict(merged, Settings())
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Invalid settings: {exc}") from None
    problem = _validate(updated)
    if problem:
        raise ValidationError(problem)
    save_settings(updated)
    services.apply_settings(updated)
    return _view(services, request)


def _validate(settings: Settings) -> str | None:
    from hoshimi.core.security import validate_security_settings

    return validate_settings(settings) or validate_security_settings(settings)
