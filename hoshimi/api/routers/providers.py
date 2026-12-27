"""The enabled providers: id, accounts and the models they advertise, and the stations an ``agg`` account can name."""

from __future__ import annotations

import copy
from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Body, Response
from pydantic import Field, StrictBool

from hoshimi.api.deps import ServicesDep
from hoshimi.api.errors import ERROR_RESPONSES
from hoshimi.core.config import ProviderConfig, save_settings
from hoshimi.core.errors import ConflictError, NotFoundError, ValidationError
from hoshimi.core.login import login_providers
from hoshimi.core.net.client import NetworkClient
from hoshimi.core.presets import PRESETS
from hoshimi.core.provider_forms import account_edit_mode, account_form, credential_forms
from hoshimi.core.providers import PROVIDER_CLASSES, real_account_count
from hoshimi.core.record import Record

router = APIRouter(prefix="/v1", tags=["providers"])


class NetworkDiagnostic(Record):
    provider: str
    operation: str
    kind: str
    status: int | None = None
    at: float
    host: str
    route: str
    transport: str | None = None


@router.get("/network/diagnostics", operation_id="network_diagnostics")
def network_diagnostics(services: ServicesDep) -> list[NetworkDiagnostic]:
    rows = [
        NetworkDiagnostic(provider=pid, **row)
        for pid, provider in services.registry.ordered_providers()
        if isinstance(provider.client, NetworkClient)
        for row in provider.client.diagnostics()
    ]
    if services.login is not None:
        rows.extend(NetworkDiagnostic(provider=pid, **row) for pid, row in services.login.diagnostics())
    latest = {(row.provider, row.operation): row for row in sorted(rows, key=lambda row: row.at)}
    # A later successful account must not conceal a failed catalogue refresh.
    for pid, provider in services.registry.ordered_providers():
        if provider.catalog_failed and provider.catalog_diagnostic:
            latest[pid, "catalog"] = NetworkDiagnostic(provider=pid, **provider.catalog_diagnostic)
    return list(latest.values())


class ProviderSummary(Record):
    id: str
    display_name: str
    accounts: int
    account_ids: list[str]
    models: int | None
    enabled: bool
    keyless: bool
    requires_authorization: bool = False


class AccountRemoval(Record):
    """What "forget" removed: the pool always, the config file when the account was in it."""

    provider: str
    account: str
    removed_from_config: bool


class StationView(Record):
    """One station an ``agg`` account may name in place of a URL."""

    id: str
    display_name: str
    base_url: str
    key_env: str
    catalog_keyless: bool = False


class AccountSubmission(Record):
    """The credential to append, in the shape it takes in ``config.json``."""

    account: dict[str, Any]


class AccountOrder(Record):
    """The lane's accounts in the order a turn should try them."""

    accounts: list[str]


class AccountOrderView(Record):
    """What the reorder accepted: the lane and its accounts in the new order."""

    provider: str
    account_ids: list[str]


class CredentialFieldView(Record):
    key: str
    kind: str
    required: bool
    choices: list[str] = Field(default_factory=list)


class CredentialFormView(Record):
    method: str
    fields: list[CredentialFieldView]
    defaults: dict[str, str]


class ProviderFormsView(Record):
    id: str
    forms: list[CredentialFormView]


@router.get("/provider-forms", operation_id="list_provider_forms")
def list_provider_forms() -> list[ProviderFormsView]:
    return [
        ProviderFormsView(
            id=provider,
            forms=[CredentialFormView(method=form.method, fields=[CredentialFieldView(**asdict(field)) for field in form.fields], defaults=dict(form.defaults)) for form in forms],
        )
        for provider, forms in credential_forms().items()
    ]


class AccountAddition(Record):
    """What the save accepted: the lane, the account's id, and how many it now holds."""

    provider: str
    account: str
    accounts: int


class AccountRename(Record):
    """A label the operator gave one account. Never an identifier."""

    name: str = Field(default="", max_length=64)
    """Empty clears the label, and the row shows its id again."""


class AccountEnabled(Record):
    """Whether the operator wants this account used."""

    enabled: StrictBool


class AccountSwitchView(Record):
    provider: str
    account: str
    enabled: bool


@router.patch("/providers/{provider_id}/accounts/{account_id}/enabled", operation_id="set_provider_account_enabled", responses=ERROR_RESPONSES)
def set_provider_account_enabled(provider_id: str, account_id: str, switch: AccountEnabled, services: ServicesDep) -> AccountSwitchView:
    """Switch one account on or off, without touching its credential or the lane.

    Deliberately in place rather than through ``apply_settings``: rebuilding a
    lane makes fresh :class:`Account` objects and forgets ``needs_login`` and
    the cooling holds it was carrying. Only ``enabled`` moves.

    The account switch is the only door onto ``enabled``: add-account, the
    credential editor and ``PATCH /settings`` all refuse it.
    """
    configured_account(provider_id, account_id, services)
    candidate = copy.deepcopy(services.settings)
    cfg = candidate.providers[provider_id]
    for index, entry in enumerate(cfg.accounts):
        if _config_account_id(provider_id, entry, index) == account_id:
            updated = dict(entry)
            if switch.enabled:
                # On is the default: an account that is on carries no key at all.
                updated.pop("enabled", None)
            else:
                updated["enabled"] = False
            cfg.accounts[index] = updated
            break
    else:
        raise NotFoundError(f"No account '{account_id}' on '{provider_id}'.")
    save_settings(candidate)

    services.settings.providers[provider_id] = cfg
    lane = services.registry.providers.get(provider_id)
    if lane is not None:
        changed = False
        for account in lane.accounts:
            if account.id == account_id and account.enabled != switch.enabled:
                account.data = {key: value for key, value in account.data.items() if key != "enabled"} | ({} if switch.enabled else {"enabled": False})
                changed = True
        if changed:
            # The last catalogue was read with a different set of accounts on.
            services.registry.discovery.invalidate(lane)
    return AccountSwitchView(provider=provider_id, account=account_id, enabled=switch.enabled)


@router.patch("/providers/{provider_id}/accounts/{account_id}/name", operation_id="rename_provider_account", responses=ERROR_RESPONSES)
def rename_provider_account(provider_id: str, account_id: str, rename: AccountRename, services: ServicesDep) -> AccountAddition:
    """Give one account a name, for either kind of credential.

    The account's ``id`` is what the pool, the config and every balance row key
    on, so a name cannot be the identifier — it would move the account out from
    under all of them. This writes only the label, which is why it works for a
    sign-in account as well: renaming is not editing the credential, and a
    sign-in account's credential is not editable here by design.
    """
    # Refuses an id this lane does not have, before anything is written.
    configured_account(provider_id, account_id, services)
    label = rename.name.strip()
    if len(label) > 64:
        raise ValidationError("A name is at most 64 characters.")
    if "\n" in label or "\r" in label or "\t" in label:
        raise ValidationError("A name cannot contain line breaks or tabs.")
    candidate = copy.deepcopy(services.settings)
    cfg = candidate.providers[provider_id]
    for index, entry in enumerate(cfg.accounts):
        if _config_account_id(provider_id, entry, index) == account_id:
            # Everything else is carried across untouched: this is a label.
            updated = dict(entry)
            if label:
                updated["name"] = label
            else:
                updated.pop("name", None)
            cfg.accounts[index] = updated
            break
    else:
        raise NotFoundError(f"No account '{account_id}' on '{provider_id}'.")
    save_settings(candidate)
    services.apply_settings(candidate)
    return AccountAddition(provider=provider_id, account=account_id, accounts=len(cfg.accounts))


class AccountDetail(Record):
    """The actual saved values, fetched only when opening an account editor."""

    account: dict[str, Any]
    form: CredentialFormView


def configured_account(provider_id: str, account_id: str, services: ServicesDep) -> dict[str, Any]:
    cfg = services.settings.providers.get(provider_id)
    for index, raw in enumerate(cfg.accounts if cfg else []):
        if _config_account_id(provider_id, raw, index) == account_id:
            return raw
    raise NotFoundError(f"No configured account '{account_id}' on provider '{provider_id}'.")


@router.get("/providers/{provider_id}/accounts/{account_id}", operation_id="get_provider_account", responses=ERROR_RESPONSES)
def get_provider_account(provider_id: str, account_id: str, services: ServicesDep, response: Response) -> AccountDetail:
    raw = configured_account(provider_id, account_id, services)
    account = {key: value for key, value in raw.items() if key not in ("_hoshimi_login", "enabled") and not (provider_id == "openai" and key == "pending_refresh")}
    form = account_form(provider_id, account)
    response.headers["Cache-Control"] = "no-store"
    return AccountDetail(account=account, form=CredentialFormView(method=form.method, fields=[CredentialFieldView(**asdict(f)) for f in form.fields], defaults=dict(form.defaults)))


@router.put("/providers/{provider_id}/accounts/{account_id}", operation_id="update_provider_account", responses=ERROR_RESPONSES)
def update_provider_account(provider_id: str, account_id: str, submission: AccountSubmission, services: ServicesDep) -> AccountAddition:
    """Validate before writing, preserving the selected ID and unrelated accounts."""
    raw = configured_account(provider_id, account_id, services)
    if account_edit_mode(provider_id, raw, loginable=provider_id in login_providers()) == "login":
        raise ValidationError("Use re-login to update this account.")
    form = account_form(provider_id, raw)
    allowed = {f.key for f in form.fields} | dict(form.defaults).keys()
    if submission.account.keys() - allowed:
        raise ValidationError("The account contains fields outside its credential form.")
    data = {key: value for key, value in raw.items() if key not in allowed}
    data.update(submission.account)
    data.update(id=account_id, _hoshimi_login="config")
    # The switch is not part of a credential edit: carry the stored one, never the submitted one.
    if "enabled" in raw:
        data["enabled"] = raw["enabled"]
    else:
        data.pop("enabled", None)
    if provider_id in {"qodercli", "qodercli-cn", "qoder-team"} and data.get("personal_token") != raw.get("personal_token"):
        # A newly entered PAT must be exchanged, rather than continuing to use
        # the old identity's still-valid job token until its expiry.
        for key in ("access_token", "security_oauth_token", "job_token", "refresh_token", "expires_at", "uid", "user_id", "username", "email"):
            data.pop(key, None)
    for field in form.fields:
        value = data.get(field.key)
        if field.required and not value:
            raise ValidationError(f"Field '{field.key}' is required.")
        if value and field.kind == "select" and value not in field.choices:
            raise ValidationError(f"Invalid choice for '{field.key}'.")
        if value and field.kind in {"json", "list"} and not isinstance(value, dict if field.kind == "json" else list):
            raise ValidationError(f"Invalid value for '{field.key}'.")
    cls = PROVIDER_CLASSES.get(provider_id)
    if cls is None:
        raise NotFoundError(f"No provider '{provider_id}'.")
    cls.check_account(data)
    candidate = copy.deepcopy(services.settings)
    cfg = candidate.providers[provider_id]
    for index, entry in enumerate(cfg.accounts):
        if _config_account_id(provider_id, entry, index) == account_id:
            cfg.accounts[index] = data
            break
    save_settings(candidate)
    services.apply_settings(candidate)
    if services.refresher is not None:
        services.refresher.credentials_updated(provider_id, account_id)
    return AccountAddition(provider=provider_id, account=account_id, accounts=len(cfg.accounts))


@router.get("/providers", operation_id="list_providers")
def list_providers(services: ServicesDep) -> list[ProviderSummary]:
    configured = services.settings.providers
    out: list[ProviderSummary] = []
    for provider_id, provider in services.registry.providers.items():
        cfg = configured.get(provider_id)
        out.append(
            ProviderSummary(
                id=provider_id,
                display_name=provider.display_name or provider_id,
                accounts=real_account_count(provider),
                account_ids=[account.id for account in provider.accounts if not account.anonymous],
                # Metadata must never wait for an upstream catalogue request.
                models=provider.cached_model_count,
                enabled=cfg.enabled if cfg else True,
                keyless=provider.keyless,
                requires_authorization=provider.requires_authorization,
            )
        )
    # Configured but disabled providers are worth showing too.
    for provider_id, cfg in configured.items():
        if cfg.enabled and provider_id in services.registry.providers:
            continue
        if not cfg.enabled:
            out.append(
                ProviderSummary(
                    id=provider_id,
                    display_name=_declared_display_name(provider_id),
                    accounts=len(cfg.accounts),
                    account_ids=[_config_account_id(provider_id, account, index) for index, account in enumerate(cfg.accounts)],
                    models=0,
                    enabled=False,
                    keyless=_declared_keyless(provider_id),
                    requires_authorization=_declared_authorization(provider_id),
                )
            )
    # A lane that cannot be served without an outside authorization is worth
    # listing even unconfigured: that is how the UI knows to ask for one.
    listed = {row.id for row in out}
    for provider_id, cls in PROVIDER_CLASSES.items():
        if provider_id in listed or not (cls.requires_authorization or provider_id in credential_forms()):
            continue
        out.append(
            ProviderSummary(
                id=provider_id,
                display_name=cls.display_name or provider_id,
                accounts=0,
                account_ids=[],
                models=0,
                enabled=False,
                keyless=cls.keyless,
                requires_authorization=cls.requires_authorization,
            )
        )
    # Every browser-login station is actionable before it has an account, even
    # when its provider class is otherwise treated as an ordinary configured
    # lane. Listing these rows is what lets Channels offer CodeArts, Cline,
    # Gemini, and the other sign-in stations from a fresh installation.
    login_pending = sorted(set(login_providers()) - {row.id for row in out})
    for provider_id in login_pending:
        cfg = configured.get(provider_id)
        cls = PROVIDER_CLASSES.get(provider_id)
        out.append(
            ProviderSummary(
                id=provider_id,
                display_name=_pending_login_display_name(provider_id),
                accounts=len(cfg.accounts) if cfg else 0,
                account_ids=[_config_account_id(provider_id, account, index) for index, account in enumerate(cfg.accounts)] if cfg else [],
                models=0,
                enabled=bool(cfg and cfg.enabled),
                keyless=bool(cls.keyless if cls else False),
                requires_authorization=True,
            )
        )
    return out


def _pending_login_display_name(provider_id: str) -> str:
    cls = PROVIDER_CLASSES.get(provider_id)
    if cls is not None:
        return cls.display_name or provider_id
    names = {"codex": "Codex (ChatGPT OAuth)"}
    return names.get(provider_id, provider_id.title())


@router.get("/stations", operation_id="list_stations")
def list_stations() -> list[StationView]:
    """The table behind ``preset``, so a form can offer a name instead of a URL.

    Reference data, and only that: the key stays the operator's to bring.
    ``key_env`` is *reported* rather than read — quietly starting to accept an
    environment variable would be a second credential source with its own
    security story, and the name is here only so an operator knows what to
    export before pasting.
    """
    return [
        StationView(id=preset.id, display_name=preset.display_name, base_url=preset.base_url, key_env=preset.key_env, catalog_keyless=preset.catalog_keyless) for preset in PRESETS
    ]


@router.post("/providers/{provider_id}/accounts", operation_id="add_provider_account", responses=ERROR_RESPONSES)
def add_provider_account(
    provider_id: str,
    services: ServicesDep,
    submission: Annotated[AccountSubmission, Body(description="The credential to append, exactly as it would be written into config.json.")],
) -> AccountAddition:
    """Append one credential to a lane: the config file and the live pool alike.

    Two decisions carry the weight here, and both are about not reporting
    something untrue:

    - *appended, never replaced.* The settings a client can read carry account
      **counts** only, so a caller that let this endpoint overwrite the list
      would be overwriting it blind — and taking away every other account on
      the lane is not what "add" means.
    - *the lane gets to refuse first.* A provider that discards an unusable
      blob while building the pool would otherwise leave this endpoint
      announcing a credential that does not exist, which is exactly the lie
      ``PATCH /settings`` used to tell. ``Provider.check_account`` is where
      that refusal lives.

    A lane that is switched off is switched back on. The promise is that the
    account reaches the **pool**, and a disabled lane has no pool to reach; the
    switch on the settings page turns it straight off again for an operator who
    meant to keep it off.
    """
    cls = PROVIDER_CLASSES.get(provider_id)
    if cls is None:
        raise NotFoundError(f"No provider '{provider_id}'.")
    data = dict(submission.account)
    if "enabled" in data:
        raise ValidationError("Use the account's switch endpoint to change whether an account is enabled.")
    cls.check_account(data)
    data["_hoshimi_login"] = "config"

    # The whole file is taken, copied, edited and only then written: the running
    # services hold the original, so comparing the two is what tells
    # `apply_settings` that this lane actually moved.
    candidate = copy.deepcopy(services.settings)
    cfg = candidate.providers.get(provider_id)
    existing = list(cfg.accounts) if cfg else []
    taken = _account_ids(provider_id, existing)
    wanted = str(data.get("id") or "").strip()
    if wanted and wanted in taken:
        raise ConflictError(f"Provider '{provider_id}' already has an account '{wanted}'.")
    data["id"] = wanted or _free_account_id(provider_id, existing, taken)
    if cfg is None:
        candidate.providers[provider_id] = ProviderConfig(id=provider_id, enabled=True, accounts=[data])
    else:
        cfg.accounts.append(data)
        cfg.enabled = True

    save_settings(candidate)
    services.apply_settings(candidate)
    return AccountAddition(provider=provider_id, account=str(data["id"]), accounts=len(candidate.providers[provider_id].accounts))


@router.delete("/providers/{provider_id}/accounts/{account_id}", operation_id="delete_provider_account", responses=ERROR_RESPONSES)
def delete_provider_account(provider_id: str, account_id: str, services: ServicesDep) -> AccountRemoval:
    """Forget one account: dropped from the config file and from the live pool alike.

    An account imported from an OFM data dir has no entry in ``config.json``; it is
    still removed from the running pool, and the answer says so.
    """
    cfg = services.settings.providers.get(provider_id)
    removed_from_config = False
    if cfg is not None:
        # Compared the way the pool names it, not the way the file stores it: an
        # entry with no `id` is named from its position, so matching on the
        # stored field alone would leave it behind in the file and the next
        # rebuild would hand it straight back.
        keep = [raw for index, raw in enumerate(cfg.accounts) if _config_account_id(provider_id, raw, index) != account_id]
        if len(keep) != len(cfg.accounts):
            cfg.accounts = keep
            removed_from_config = True
    provider = services.registry.providers.get(provider_id)
    in_pool = provider is not None and any(account.id == account_id for account in provider.accounts)
    if provider is not None and in_pool:
        provider.accounts = [account for account in provider.accounts if account.id != account_id]
    if not removed_from_config and not in_pool:
        raise NotFoundError(f"No account '{account_id}' on provider '{provider_id}'.")
    if removed_from_config:
        save_settings(services.settings)
    return AccountRemoval(provider=provider_id, account=account_id, removed_from_config=removed_from_config)


@router.put("/providers/{provider_id}/account-order", operation_id="reorder_provider_accounts", responses=ERROR_RESPONSES)
def reorder_provider_accounts(provider_id: str, submission: AccountOrder, services: ServicesDep) -> AccountOrderView:
    """Set the order this lane's accounts are tried in, and persist it.

    The order is the *file's* order, because that is what a restart rebuilds
    the pool from: a drag that only lived in memory would be undone by the
    next launch. The list has to name every account exactly once — a reorder
    that silently dropped one would delete a credential the operator never
    touched, and one that named an unknown id would write a name no pool has.

    A turn still takes turns (see ``Provider.rotate_accounts``), so this order
    decides who is asked first when nothing has been served yet, not who
    serves every request.
    """
    if provider_id not in PROVIDER_CLASSES:
        raise NotFoundError(f"No provider '{provider_id}'.")
    cfg = services.settings.providers.get(provider_id)
    existing = list(cfg.accounts) if cfg else []
    current = [_config_account_id(provider_id, raw, index) for index, raw in enumerate(existing)]
    wanted = [str(account).strip() for account in submission.accounts]
    if sorted(wanted) != sorted(current):
        missing = sorted(set(current) - set(wanted))
        unknown = sorted(set(wanted) - set(current))
        detail = ", ".join(
            part
            for part in (
                f"missing {', '.join(missing)}" if missing else "",
                f"unknown {', '.join(unknown)}" if unknown else "",
                "duplicated" if len(set(wanted)) != len(wanted) else "",
            )
            if part
        )
        raise ValidationError(f"The new order must name every account of '{provider_id}' exactly once ({detail}).")

    # Compared the way the pool names them, so an entry that carries no `id`
    # keeps answering to the name the pool derived for it.
    by_id = {_config_account_id(provider_id, raw, index): raw for index, raw in enumerate(existing)}
    reordered = [by_id[account] for account in wanted]
    if reordered != existing:
        candidate = copy.deepcopy(services.settings)
        candidate.providers[provider_id].accounts = reordered
        save_settings(candidate)
        services.apply_settings(candidate)
    return AccountOrderView(provider=provider_id, account_ids=wanted)


def _declared_keyless(provider_id: str) -> bool:
    cls = PROVIDER_CLASSES.get(provider_id)
    return cls is not None and cls.keyless


def _declared_display_name(provider_id: str) -> str:
    cls = PROVIDER_CLASSES.get(provider_id)
    return (cls.display_name if cls else "") or provider_id


def _declared_authorization(provider_id: str) -> bool:
    cls = PROVIDER_CLASSES.get(provider_id)
    return cls is not None and cls.requires_authorization


def _config_account_id(provider_id: str, raw: dict[str, Any], index: int) -> str:
    """The name this entry answers to: its own, or its position when it has none.

    ``Account`` derives an id from where the entry sits in the lane, so the file
    and the pool only agree about *which account is which* when they are compared
    this way. Both ends of this module go through here for that reason: the add
    endpoint picks a name the pool has not already handed out, and the forget
    endpoint finds the entry under the name the pool gave it.
    """
    return str(raw.get("id") or f"{provider_id}-{index}")


def _account_ids(provider_id: str, accounts: list[dict[str, Any]]) -> set[str]:
    """The names this lane already answers to, including the ones the pool derives.

    A derived name counts as taken: handing it out again would give two accounts
    the same name, and "forget" would then match whichever it found first — which
    is how an operator deletes the account they meant to keep.
    """
    return {_config_account_id(provider_id, raw, index) for index, raw in enumerate(accounts)}


def _free_account_id(provider_id: str, accounts: list[dict[str, Any]], taken: set[str]) -> str:
    """A name nothing on this lane owns, in the shape the pool generates itself."""
    index = len(accounts)
    while f"{provider_id}-{index}" in taken:
        index += 1
    return f"{provider_id}-{index}"
