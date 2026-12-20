"""Shared key-based account and live catalog handling for fixed services."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import httpx

from hoshimi.core.catalog import ModelSpec, default_spec
from hoshimi.core.errors import ValidationError
from hoshimi.core.modelsdev import enrich_spec, station_limits
from hoshimi.core.providers.base import Account, ProviderError
from hoshimi.core.providers.catalog_profiles import CATALOG_PROFILES, CatalogProfile, discover_catalog
from hoshimi.core.providers.openai_compat import OpenAiCompatProvider


def account_token(account: Account) -> str:
    """Normalize the key field without introducing ambient credential sources."""
    return next((value for key in ("api_key", "access_token", "token") if (value := str(account.get(key, "")).strip())), "")


def modality_names(value: Any) -> set[str]:
    """The names in a modality field, in either shape a station publishes.

    Two shapes are in the wild and both say the same thing: a plain list of
    names (``["text"]``, what the OpenAI-shaped listings carry) and a list of
    descriptors (``[{"type": "text", "max_length": {...}}]``, which the
    Intern/discovery-style catalogues publish instead).

    Reading only the first shape is not "no opinion", it is a verdict. The
    membership test then compares names against descriptors, so ``"text" in
    [...]`` is false for every row, and an account whose entire catalogue is
    object-shaped is filtered down to nothing — which reaches the operator as
    "this account exposes no models", even though its listing answered 200 with
    eleven of them.
    """
    if isinstance(value, str):
        return {value}
    if not isinstance(value, list):
        return set()
    names: set[str] = set()
    for entry in value:
        if isinstance(entry, str):
            names.add(entry)
        elif isinstance(entry, dict) and isinstance(entry.get("type"), str):
            names.add(entry["type"])
    return names


def chat_row(row: dict[str, Any]) -> bool:
    kind = row.get("model_type") or row.get("type")
    if kind in ("embedding", "embeddings", "image", "video", "audio", "rerank", "classifier"):
        return False
    architecture = row.get("architecture")
    architecture = architecture if isinstance(architecture, dict) else {}
    modalities = modality_names(row.get("output_modalities") or architecture.get("output_modalities"))
    return not modalities or "text" in modalities


def _declared_limit(sources: tuple[tuple[dict[str, Any], str], ...]) -> int | None:
    """The first positive integer one of ``sources`` states, or None."""
    for mapping, key in sources:
        value = mapping.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _host_of(base_url: str | None) -> str | None:
    """The station's own host, which is what scopes a borrowed limit."""
    if not isinstance(base_url, str) or not base_url.strip():
        return None
    try:
        return urlsplit(base_url.strip()).hostname
    except ValueError:
        return None


def spec_from_row(model: str, provider: str, row: dict[str, Any], *, wire: str = "chat", base_url: str | None = None) -> ModelSpec:
    """Read only declared capabilities; limits are never borrowed across stations.

    A station's own capacities are the authority. Where it states none,
    ``base_url``'s host may still be answered by models.dev's entry *for that
    same host* — a station the catalogue describes by name, never a flat id
    picked up from whichever reseller published one first. A host the
    catalogue does not carry answers nothing, and the spec keeps the gateway's
    own defaults.
    """
    spec = default_spec(model, provider)
    values: dict[str, Any] = {"wire": wire}
    if isinstance(row.get("name"), str):
        values["name"] = row["name"]
    capabilities = row.get("capabilities") or {}
    if not isinstance(capabilities, dict):
        capabilities = {}
    limits = capabilities.get("limits")
    limits = limits if isinstance(limits, dict) else {}
    # Every spelling a station publishes its capacities under, most explicit
    # first: a flat field, the OpenAI-shaped ``max_input_tokens``/``max_tokens``
    # pair, and Copilot's nested ``capabilities.limits``. A prompt ceiling
    # (``max_prompt_tokens``) is deliberately not a window — it bounds the
    # request, not what the model can hold.
    for target, sources in {
        "context_window": (
            (row, "context_length"),
            (row, "context_window"),
            (row, "contextWindow"),
            (row, "max_input_tokens"),
            (limits, "max_context_window_tokens"),
        ),
        "max_output": (
            (row, "max_output_tokens"),
            (row, "max_completion_tokens"),
            (row, "maxTokens"),
            (row, "max_tokens"),
            (limits, "max_output_tokens"),
        ),
    }.items():
        value = _declared_limit(sources)
        if value is not None:
            values[target] = value
    # What the station left unsaid, the catalogue may state for this very host.
    if base_url is not None and ("context_window" not in values or "max_output" not in values):
        stated = station_limits(model, _host_of(base_url))
        if stated is not None:
            context, output = stated
            if "context_window" not in values and context is not None:
                values["context_window"] = context
            if "max_output" not in values and output is not None:
                values["max_output"] = output
    if "context_window" in values:
        values["window_declared"] = True
    for key in ("reasoning", "vision", "tools"):
        value = row.get(key, capabilities.get(key))
        if isinstance(value, bool):
            values[key] = value
    architecture = row.get("architecture")
    architecture = architecture if isinstance(architecture, dict) else {}
    inputs = row.get("input_modalities") or row.get("input") or architecture.get("input_modalities")
    supports = capabilities.get("supports")
    if isinstance(supports, dict):
        for target, key in (("reasoning", "reasoning_effort"), ("vision", "vision")):
            if isinstance(supports.get(key), bool):
                values[target] = supports[key]
    parameters = row.get("supported_parameters")
    if isinstance(parameters, list):
        values["reasoning"] = any(key in parameters for key in ("reasoning", "reasoning_effort"))
    top = row.get("top_provider")
    if isinstance(top, dict) and isinstance(top.get("max_completion_tokens"), int) and top["max_completion_tokens"] > 0:
        values["max_output"] = top["max_completion_tokens"]
    if isinstance(inputs, list):
        values["vision"] = "image" in modality_names(inputs)
    if isinstance(row.get("isFree"), bool):
        values["free"] = row["isFree"]
    return enrich_spec(replace(spec, **values), declared="reasoning" in values or "vision" in values)


class KeyedProvider(OpenAiCompatProvider):
    """A fixed upstream with configured keys, declared models or a live catalog."""

    chat_path = "/chat/completions"
    models_path = "/models"
    requires_authorization = True

    def __init__(self, client: httpx.Client, accounts: list[Account], options: dict[str, Any] | None = None):
        super().__init__(client, accounts, options)
        self.base_url = str(self.options.get("base_url") or self.base_url).rstrip("/")
        self.listing_rows: dict[str, dict[str, Any]] = {}
        self._account_rows: dict[str, dict[str, dict[str, Any]]] = {}

    @classmethod
    def check_account(cls, data: dict[str, Any]) -> None:
        if not account_token(Account(data)):
            raise ValidationError(f"{cls.id}: the account needs api_key or access_token")

    def build_headers(self, account: Account, model: str) -> dict[str, str]:
        token = account_token(account)
        if not token:
            raise ProviderError(400, f"{self.id}: the account needs api_key or access_token")
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "text/event-stream"}

    def inference_accounts(self) -> list[Account]:
        return self.accounts

    def fetch_models(self) -> list[str]:
        for account in self.inference_accounts():
            declared = account.get("models", self.options.get("models"))
            try:
                if isinstance(declared, list):
                    rows = [item if isinstance(item, dict) else {"id": item} for item in declared]
                elif self.models_path:
                    rows = self.discover_rows(account)
                else:
                    continue
                found = {row["id"]: row for row in rows if isinstance(row.get("id"), str) and row["id"] and self.accepts_row_for(account, row)}
            except (httpx.HTTPError, ValueError, TypeError, ProviderError) as exc:
                self.record_catalog_failure(exc)
                # Keep this account's last complete catalog; another account's
                # success must not discard its previously learned models.
                continue
            self._account_rows[account.id] = found
        self.catalog_authoritative = not self.catalog_failed
        combined: dict[str, dict[str, Any]] = {}
        for account in self.inference_accounts():
            for model, row in self._account_rows.get(account.id, {}).items():
                combined.setdefault(model, row)
        self.listing_rows = combined
        return list(combined)

    def discover_rows(self, account: Account) -> list[dict[str, Any]]:
        profile = CATALOG_PROFILES.get(self.id, CatalogProfile())
        try:
            return discover_catalog(self.client, self.catalog_url(account), self.build_headers(account, ""), profile)
        except httpx.HTTPStatusError as exc:
            if self.id != "openrouter" or exc.response.status_code not in (401, 403, 404):
                raise
            return discover_catalog(self.client, self.catalog_url(account).removesuffix("/user"), self.build_headers(account, ""), profile)

    def _stream_candidates(self, model: str) -> list[Account]:
        if not self._account_rows:
            return self.inference_accounts()
        return [account for account in self.inference_accounts() if model in self._account_rows.get(account.id, {})]

    def accepts_row(self, row: dict[str, Any]) -> bool:
        return chat_row(row)

    def accepts_row_for(self, account: Account, row: dict[str, Any]) -> bool:
        """Whether this account may run the row.

        The default is the lane's own filter. A lane whose accounts differ
        in what they may run — a plan decides that, and two accounts can sit
        on different plans — answers per account, so one account's limit
        does not remove a model from another's catalogue.
        """
        return self.accepts_row(row)

    def catalog_url(self, account: Account) -> str:
        return f"{self.base_url}{self.models_path}"

    def endpoint_base(self, account: Account | None) -> str:
        """The address this lane lists ``account`` at; a subclass narrows it."""
        return str((account.get("base_url") if account is not None else None) or self.base_url).rstrip("/")

    def fallback_models(self) -> list[str]:
        return list(self.listing_rows)

    def row_base_url(self, model: str) -> str | None:
        """The station address the row for ``model`` was listed at.

        A lane whose accounts sit on different stations has one row per model,
        taken from the first account that offered it — so the address that
        scopes a limit this station did not state is that same account's, not
        whichever address the lane happens to default to.
        """
        owner = next((account for account in self.inference_accounts() if model in self._account_rows.get(account.id, {})), None)
        return self.endpoint_base(owner) if owner is not None else self.base_url

    def specs(self) -> dict[str, ModelSpec]:
        models = self.models()
        return {
            model: self._restored_specs[model]
            if self.catalog_failed and model in self._restored_specs
            else spec_from_row(model, self.id, self.listing_rows.get(model, {}), base_url=self.row_base_url(model))
            for model in models
        }
