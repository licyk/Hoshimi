"""Qoder sites: the agent-chat protocol, aligned with magpie's
``@magpie-community/opencode-qoder-auth`` plugin (0.2.112).

Six lanes, one per site (``SITES`` in :mod:`hoshimi.core.qoder.region`):
``qodercli`` (qoder.com), ``qodercli-cn`` (qoder.cn), ``qoder-team``
(qoder.com.cn), ``qwenwork``, ``qwenwork-intl`` and ``qwenwork-enterprise``.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any, ClassVar

import httpx

from hoshimi.core.catalog import ModelSpec
from hoshimi.core.errors import ValidationError
from hoshimi.core.net.identity import identity as _inference_identity
from hoshimi.core.providers.base import (
    CLAIM_ALREADY,
    CLAIM_CLAIMED,
    CLAIM_FAILED,
    Account,
    AuthFailed,
    BalanceOutcome,
    ClaimOutcome,
    ModelGone,
    PolicyBlocked,
    Provider,
    ProviderError,
    QuotaExceeded,
    QuotaWindow,
    RefreshTokenRejected,
    RequestThrottled,
)
from hoshimi.core.qoder import auth, checkin, protocol, queue, stream, usage
from hoshimi.core.qoder.catalog import ModelCatalog, ModelEntry, spec_for, static_models_for
from hoshimi.core.qoder.cosy import CosyCredentials, chat_headers, get_machine_id, lingma_headers
from hoshimi.core.qoder.encoding import encode_body
from hoshimi.core.qoder.region import SITES, QoderSite, site_of

logger = logging.getLogger(__name__)

TOKEN_REFRESH_LEAD_MS = 5 * 60 * 1000
RELOGIN_GAP_MS = 5 * 60 * 1000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _personal_token(account: Account) -> str:
    data = account.data
    for key in ("personal_token", "pat"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    value = data.get("api_key")
    if isinstance(value, str) and value.strip().startswith("pt-"):
        return value.strip()
    return ""


def _job_token(account: Account) -> str:
    data = account.data
    for key in ("access_token", "security_oauth_token", "job_token"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _device_token(account: Account) -> str:
    data = account.data
    for key in ("device_token", "deviceToken"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _account_site(site: QoderSite, account: Account) -> QoderSite:
    try:
        return site_of(site, account.data)
    except ValueError as exc:
        raise AuthFailed(401, str(exc)) from exc


class QoderCliProvider(Provider):
    """One Qoder site's lane (qoder.com by default)."""

    id = "qodercli"
    display_name = "Qoder CLI"
    site: ClassVar[QoderSite] = SITES["qodercli"]
    probeable = False
    max_concurrency = 2

    def __init__(self, client: httpx.Client, accounts: list[Account], options: dict[str, Any] | None = None) -> None:
        super().__init__(client, accounts, options)
        self.catalog = ModelCatalog(self.site)
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._renewed_at: dict[str, int] = {}

    # -- credentials ------------------------------------------------------- #
    @classmethod
    def check_account(cls, data: dict[str, Any]) -> None:
        if cls.site.id.startswith("qwenwork"):
            if not _job_token(Account(data)) and not _device_token(Account(data)):
                raise ValidationError(f"{cls.id}: the account needs a signed-in device token (access_token)")
            return
        if not _personal_token(Account(data)) and not _job_token(Account(data)) and not data.get("lingma"):
            raise ValidationError(f"{cls.id}: the account needs a Personal Access Token (personal_token) or a job token (access_token)")

    def fallback_models(self) -> list[str]:
        return [m.key for m in static_models_for(self.site)]

    def _account_lock(self, account: Account) -> threading.RLock:
        with self._locks_guard:
            lock = self._locks.get(account.id)
            if lock is None:
                lock = threading.RLock()
                self._locks[account.id] = lock
            return lock

    def _pat(self, account: Account, site: QoderSite) -> str:
        token = _personal_token(account)
        if token:
            return token
        if site.pat:
            return auth.pat_from_env(site)
        return ""

    def _chat_token_kind(self, account: Account, site: QoderSite) -> str:
        """How the chat token is renewed: ``device`` (device token is chat
        token: QwenWork deviceOnly, Qoder CN deviceChat), ``lingma`` (read
        the IDE cache again), ``pat`` (re-exchange a PAT), ``job`` (refresh
        the job refresh token)."""
        if account.get("lingma"):
            return "lingma"
        if site.device_only or account.get("device_chat"):
            return "device"
        if self._pat(account, site):
            return "pat"
        return "job"

    def _credentials(self, account: Account) -> tuple[CosyCredentials, QoderSite]:
        site = _account_site(self.site, account)
        token = self._ensure_token(account, site)
        user_id = str(account.get("uid") or account.get("user_id") or "")
        if not user_id:
            info = auth.fetch_user_info(self.client, site, token)
            if info.user_id:
                account.commit_credentials({"uid": info.user_id, "user_id": info.user_id})
                user_id = info.user_id
        if not user_id:
            raise AuthFailed(401, f"{self.id}: the station reported no user id for this token; sign in again")
        return (
            CosyCredentials(
                user_id=user_id,
                auth_token=token,
                name=str(account.get("name") or account.get("nickname") or ""),
                email=str(account.get("email") or ""),
                machine_id=str(account.get("machine_id") or "") or get_machine_id(),
            ),
            site,
        )

    def _ensure_token(self, account: Account, site: QoderSite) -> str:
        lock = self._account_lock(account)
        with lock:
            if account.needs_login:
                raise AuthFailed(401, f"{self.id}: the sign-in has lapsed; sign in again")
            token = _job_token(account)
            expiry = auth.when_said_ms(account.get("expires_at"))
            if token and (expiry == 0 or expiry - _now_ms() > TOKEN_REFRESH_LEAD_MS):
                return token
            return self._renew_locked(account, site)

    def _renew_locked(self, account: Account, site: QoderSite) -> str:
        kind = self._chat_token_kind(account, site)
        if kind == "lingma":
            from hoshimi.core.qoder.lingma import read_lingma_account

            got = read_lingma_account(site, str(account.get("dedicated") or account.get("vpc") or ""))
            if got is None:
                account.needs_login = True
                raise RefreshTokenRejected(401, f"{self.id}: the sign-in lapsed and Qoder CN IDE holds none newer; open Qoder CN IDE to sign in again")
            return self._store_pair(account, auth.TokenPair(got["access_token"], "", got["expires_at_ms"]), device_chat=False)
        if kind == "device":
            refresh = str(account.get("device_refresh") or account.get("deviceRefresh") or account.get("refresh_token") or "")
            try:
                pair = auth.refresh_device_token(self.client, site, refresh, chat=True, account=account.data)
            except auth.SignInGone as exc:
                account.needs_login = True
                raise RefreshTokenRejected(401, str(exc)) from exc
            except auth.PatExchangeError as exc:
                raise AuthFailed(401, str(exc)) from exc
            self._renewed_at[account.id] = _now_ms()
            return self._store_pair(account, pair, device_chat=True)
        if kind == "pat":
            pat = self._pat(account, site)
            try:
                pair = auth.exchange_job_token(self.client, site, pat)
            except auth.PatExchangeError as exc:
                account.needs_login = True
                raise RefreshTokenRejected(401, str(exc)) from exc
            self._renewed_at[account.id] = _now_ms()
            return self._store_pair(account, pair)
        current = _job_token(account)
        refresh = str(account.get("refresh_token") or "")
        if not refresh:
            if current:
                return current
            account.needs_login = True
            raise RefreshTokenRejected(401, f"{self.id}: the sign-in has lapsed; sign in again")
        try:
            pair = auth.refresh_job_token(self.client, site, refresh, str(account.get("email") or account.get("uid") or ""))
        except auth.SignInGone as exc:
            account.needs_login = True
            raise RefreshTokenRejected(401, str(exc)) from exc
        except auth.PatExchangeError as exc:
            raise AuthFailed(401, str(exc)) from exc
        self._renewed_at[account.id] = _now_ms()
        return self._store_pair(account, pair)

    def _store_pair(self, account: Account, pair: auth.TokenPair, *, device_chat: bool = False) -> str:
        changes: dict[str, Any] = {
            "access_token": pair.token,
            "security_oauth_token": pair.token,
            "expires_at": str(max(0, pair.expires_at_ms - TOKEN_REFRESH_LEAD_MS)),
        }
        if pair.refresh:
            changes["refresh_token"] = pair.refresh
        if device_chat:
            changes["device_token"] = pair.token
            changes["device_refresh"] = pair.refresh
            changes["device_chat"] = True
        if not account.get("machine_id"):
            changes["machine_id"] = get_machine_id()
        account.commit_credentials(changes)
        account.auth_revision += 1
        self._fill_identity(account, pair.token)
        return pair.token

    def _fill_identity(self, account: Account, token: str) -> None:
        if account.get("uid") and account.get("email") and account.get("identity"):
            return
        site = _account_site(self.site, account)
        info = auth.fetch_user_info(self.client, site, token)
        changes: dict[str, Any] = {}
        if info.user_id and not account.get("uid"):
            changes.update(uid=info.user_id, user_id=info.user_id)
        if info.email and not account.get("email"):
            changes["email"] = info.email
        if info.name and not account.get("nickname"):
            changes.update(nickname=info.name, name=info.name)
        if info.org_id and not account.get("org_id"):
            changes["org_id"] = info.org_id
        if info.org_name and not account.get("org_name"):
            changes["org_name"] = info.org_name
        if info.phone_label and not account.get("phone_label"):
            changes["phone_label"] = info.phone_label
        if info.card_name and not account.get("card_name"):
            changes["card_name"] = info.card_name
        for k, v in info.identity.items():
            if not account.get(k):
                changes[k] = v
        if changes:
            account.commit_credentials(changes)
            account.auth_revision += 1

    def refresh_account(self, account: Account) -> bool:
        site = _account_site(self.site, account)
        with self._account_lock(account):
            before = _job_token(account)
            token = self._renew_locked(account, site)
            return token != before

    def _relogin(self, account: Account, site: QoderSite, refused: str | None) -> str | None:
        """A newer token after Qoder refused ``refused`` (plugin's ``relogin``):
        the pair saved since, else a fresh renewal once; None when a token
        renewed minutes ago is refused again."""
        lock = self._account_lock(account)
        with lock:
            token = _job_token(account)
            if refused is not None and token and token != refused:
                return token
            if refused is not None:
                renewed = self._renewed_at.get(account.id, 0)
                if renewed and _now_ms() - renewed < RELOGIN_GAP_MS:
                    return None
            try:
                return self._renew_locked(account, site)
            except RefreshTokenRejected:
                account.needs_login = True
                raise

    # -- catalogue --------------------------------------------------------- #
    def fetch_models(self) -> list[str]:
        accounts = self.active_accounts()
        if not accounts:
            return []
        account = accounts[0]
        try:
            creds, site = self._credentials(account)
        except ProviderError as exc:
            self.record_catalog_failure(exc)
            return []
        if not self.catalog.refresh(self.client, creds):
            return []
        # A listing with every credit-priced model off (the free view) is what
        # Qoder gives a caller it no longer takes in full: renew once and read
        # again (magpie's ``provider.models``).
        if self.catalog.free_view:
            try:
                next_token = self._relogin(account, site, creds.auth_token)
            except RefreshTokenRejected:
                raise AuthFailed(401, f"{self.id}: the sign-in lapsed; sign in again") from None
            if next_token and next_token != creds.auth_token:
                creds, site = self._credentials(account)
                self.catalog.refresh(self.client, creds)
        self.catalog_authoritative = True
        return self.catalog.ids()

    def specs(self) -> dict[str, ModelSpec]:
        # One fetch (not just `models()`) decides whether anything may be listed:
        # when every account is off it returns [] and nothing is fetched.
        models = self.models()
        if not models:
            return {}
        return {key: spec_for(entry, self.id) for key, entry in self.catalog.entries().items()}

    def _entry(self, model: str) -> ModelEntry:
        entry = self.catalog.entry_for(model)
        if entry is None and self.catalog.stale():
            self.models()
            entry = self.catalog.entry_for(model)
        if entry is None:
            raise ModelGone(404, f"{self.id}: the catalogue does not list '{model}'")
        return entry

    def public_model_id(self, key: str) -> str:
        """The id this lane advertises for ``key``: the listing's display name
        (``DeepSeek-Flash`` for ``dfmodel``), the key when it has none."""
        entry = self.catalog.entry_for(key)
        if entry is None:
            return key
        name = (entry.name or "").strip()
        return name if name and name != entry.key else key

    def upstream_model_key(self, requested: str) -> str:
        """The lane's key for a requested id: a public display name or a raw key."""
        entry = self.catalog.entry_for(requested)
        if entry is None and self.catalog.stale():
            # a display name asked for before any catalogue read: read it once
            try:
                self.models()
            except Exception:  # noqa: BLE001 - an unroutable id is answered later
                return requested
            entry = self.catalog.entry_for(requested)
        return entry.key if entry is not None else requested

    # -- inference --------------------------------------------------------- #
    def stream_raw(self, account: Account, model: str, body: dict[str, Any]) -> Iterator[dict[str, Any]]:
        """One turn as the plugin's ``ask``."""
        site = _account_site(self.site, account)
        creds, _ = self._credentials(account)
        chat = protocol.formatted(dict(body))
        fresh = self.catalog.stale()
        if fresh:
            self.models()
        entry = self.catalog.entry_for(model)
        if entry is None and self.catalog.refresh(self.client, creds):
            # The catalogue may be fresh but without this key: ask Qoder once.
            entry = self.catalog.entry_for(model)
        if entry is None:
            raise ModelGone(404, f"{self.id}: the catalogue does not list '{model}'")
        # A listing Qoder gave a caller it doesn't take in full (free view) or
        # an off key renews once and is read again (plugin's ``ask``).
        if self.catalog.free_view or (entry.key in self.catalog.off and self.catalog.renew_missing):
            try:
                next_token = self._relogin(account, site, creds.auth_token)
            except RefreshTokenRejected as exc:
                raise AuthFailed(401, str(exc)) from exc
            if next_token:
                creds, site = self._credentials(account)
                if self.catalog.refresh(self.client, creds):
                    entry = self.catalog.entry_for(model) or entry
        if entry.key in self.catalog.off and self.catalog.free_view:
            spent = self._credits_spent(account, site)
            if spent:
                error = QuotaExceeded(429, f'usage limit reached: the account\'s credits are used up ({spent}), and Qoder lists "{entry.key}" off for it until they refresh')
                error.should_retry = None
                raise error
        named = str(chat.get("qoder_named_session") or _inference_identity.get().session or "")[:128]
        task = protocol.task_of(protocol.session_of(chat, named), chat, on_end=lambda leases: self._finish_leases(account, leases))
        state = {"relogged": False, "paid": False, "renamed": False, "reclamped": False}
        try:
            yield from self._ask_loop(account, site, creds, entry, chat, named, task, state)
        finally:
            protocol.release_leases(task, lambda leases: self._finish_leases(account, leases))

    def _finish_leases(self, account: Account, leases: dict[str, Any]) -> None:
        try:
            creds, site = self._credentials(account)
        except Exception:  # noqa: BLE001
            return
        for lease in leases.values():
            queue.queue_finish(self.client, site, creds, lease)

    def _ask_loop(
        self,
        account: Account,
        site: QoderSite,
        creds: CosyCredentials,
        entry: ModelEntry,
        chat: dict[str, Any],
        named: str,
        task: protocol.Task,
        state: dict[str, bool],
    ) -> Iterator[dict[str, Any]]:
        payload = protocol.qoder_body(chat, entry, site, named=named, task=task)
        tools = payload.get("tools") or []
        began = _now_ms()
        deadline = began + queue.QUEUE["budget"]
        ask = {
            "request_set_id": payload["request_set_id"],
            "request_id": payload["request_id"],
            "session_id": payload["session_id"],
            "model_key": entry.key,
        }
        sent = 0
        waited = 0
        saw_output = False
        task.inflight += 1
        try:
            while True:
                if sent:
                    payload["request_id"] = payload["chat_record_id"] = str(uuid.uuid4())
                    ask["request_id"] = payload["request_id"]
                wire = encode_body(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                url = site.chat_url
                headers = lingma_headers(url, creds, wire, site) if site.lingma else chat_headers(url, creds, wire, site, entry.key, entry.source or "system")
                if state["paid"]:
                    headers[stream.PAID_HEADER] = "true"
                sent += 1
                f: stream.QoderFailure | None = None
                try:
                    with self.client.stream("POST", url, content=wire, headers=headers) as response:
                        if response.status_code >= 400:
                            text = response.read().decode("utf-8", "replace")
                            f = stream.failure(response.status_code, text)
                        else:
                            for ev in stream.iter_events(response.iter_lines(), tools):
                                if "error" in ev:
                                    f = ev["error"]
                                    break
                                if "text" in ev:
                                    saw_output = True
                                    yield {"type": "text_delta", "text": ev["text"]}
                                elif "reasoning" in ev:
                                    saw_output = True
                                    yield {"type": "reasoning_delta", "text": ev["reasoning"]}
                                elif "tool" in ev:
                                    saw_output = True
                                    t = ev["tool"]
                                    yield {"type": "tool_call_start", "id": t["id"], "name": t["name"], "arguments": t.get("args") or "", "index": t["index"]}
                                elif "args" in ev:
                                    saw_output = True
                                    yield {"type": "tool_call_delta", "index": ev["args"]["index"], "arguments": ev["args"]["text"]}
                                elif "stop" in ev:
                                    if ev.get("usage"):
                                        yield {"type": "usage", "usage": ev["usage"]}
                                    yield {"type": "finish", "reason": ev["stop"]}
                                    return
                except httpx.HTTPError as exc:
                    yield {"type": "error", "error": f"{site.name}: {exc}"}
                    return
                assert f is not None
                # Once anything of the answer went out, a retry would duplicate
                # it: the turn ends as an error the caller sees (magpie's
                # ``saw_output`` rule).
                if saw_output:
                    self._raise_failure(f, True)
                    return
                # -- recoveries, as the plugin's ask loop -------------------- #
                if f.lapsed and not state["relogged"]:
                    state["relogged"] = True
                    try:
                        next_token = self._relogin(account, site, creds.auth_token)
                    except RefreshTokenRejected as exc:
                        raise AuthFailed(401, str(exc)) from exc
                    if next_token:
                        creds, site = self._credentials(account)
                        continue
                if f.paid_confirm and not state["paid"] and self._paid_continue():
                    state["paid"] = True
                    continue
                if f.nameless and not state["renamed"]:
                    state["renamed"] = True
                    continue
                if not state["reclamped"] and protocol.reclamp({"maxTokens": f.max_tokens}, payload, entry):
                    state["reclamped"] = True
                    continue
                task.answered = True
                if f.queue is None:
                    self._raise_failure(f, saw_output)
                    return
                lease = {"api": site.api, "site": site, "request_set_id": ask["request_set_id"], "model_key": entry.key, "began": _now_ms()}
                lease_key = json.dumps([ask["request_set_id"], entry.key])
                task.leases.setdefault(lease_key, lease)
                if waited >= queue.QUEUE["recoveries"]:
                    error = self._failure_error(f)
                    error.retry_after = f.retry_after or None
                    raise error
                ok = queue.queue_wait(
                    self.client,
                    site,
                    creds,
                    {**ask, "queue_type": (f.queue or {}).get("queueType")},
                    f.queue,
                    deadline,
                )
                if not ok:
                    task.leases.pop(lease_key, None)
                    queue.queue_finish(self.client, site, creds, lease)
                    error = self._failure_error(f)
                    error.retry_after = float(f.retry_after or 30)
                    if ask.get("stuck"):
                        error = ProviderError(503, f"{f.message} (the queue hasn't moved in 5 minutes with nothing ahead)", retryable=True, retry_after=float(f.retry_after or 30))
                    raise error
                waited += 1
        finally:
            task.inflight = max(0, task.inflight - 1)
            if task.inflight == 0 and task.ended:
                leases = dict(task.leases)
                task.leases.clear()
                self._finish_leases(account, leases)

    def _paid_continue(self) -> bool:
        return bool(self.options.get(stream.PAID_OPTION, False)) and self.site.paid_continue

    def _failure_error(self, f: stream.QoderFailure) -> ProviderError:
        msg = f.message
        if f.type == "content_filter":
            error = PolicyBlocked(f.status, msg)
            error.should_retry = None
            return error
        if f.status == 429 or f.status == 503:
            error_type: type[ProviderError] = QuotaExceeded if f.status == 429 and f.queue is None else RequestThrottled
            error = error_type(f.status, msg, retryable=True, retry_after=(float(f.retry_after) if f.retry_after else None))
            if f.queue is not None:
                error.capacity = True
                error.scope = "account"
            return error
        if f.status == 401:
            error = AuthFailed(401, msg)
            error.should_retry = None
            return error
        error = ProviderError(f.status, msg, retryable=f.status >= 500)
        if f.status in (400, 406, 413, 422):
            error.should_retry = None
        return error

    def _raise_failure(self, f: stream.QoderFailure, saw_output: bool) -> None:
        raise self._failure_error(f)

    def _credits_spent(self, account: Account, site: QoderSite) -> str:
        try:
            token = self._ensure_token(account, site)
            if site.usage_path:
                return ""
            env = self._fetch_usage(account, site, token)
            return usage.spent_of(env)
        except Exception:  # noqa: BLE001
            return ""

    def _fetch_usage(self, account: Account, site: QoderSite, token: str) -> dict[str, Any]:
        status, payload, _text = auth.openapi_call(self.client, site, "/sash/api/v2/me/usage", token=token, timeout=20.0)
        if status != 200 or not isinstance(payload, dict):
            raise ProviderError(status, f"qoder usage: upstream HTTP {status}")
        if payload.get("displayMode") not in ("qoder", "enterprise"):
            raise ProviderError(502, "qoder usage: unknown display mode")
        if payload.get("displayMode") == "qoder" and payload.get("qoderUsage") is None:
            raise ProviderError(502, "qoder usage: missing quota data")
        return payload

    # -- credits ----------------------------------------------------------- #
    def balance_of(self, account: Account) -> BalanceOutcome | None:
        try:
            site = _account_site(self.site, account)
            token = self._ensure_token(account, site)
        except ProviderError as exc:
            return BalanceOutcome(self.id, account.id, None, message=str(exc))
        try:
            if site.usage_path:
                return self._balance_qwenwork(account, site, token)
            env = self._fetch_usage(account, site, token)
            quota = None
            if env.get("displayMode") == "enterprise" and site.enterprise_quota_path and not site.vpc:
                try:
                    status, quota_payload, _ = auth.openapi_call(self.client, site, site.enterprise_quota_path, token=token, timeout=5.0)
                    if status == 200 and isinstance(quota_payload, dict):
                        uid = quota_payload.get("userId") or quota_payload.get("user_id")
                        if uid is None or str(uid) == str(account.get("uid")):
                            quota = quota_payload
                except Exception:  # noqa: BLE001
                    quota = None
            parsed = usage.parse_usage(env, quota)
        except (ProviderError, httpx.HTTPError, ValueError) as exc:
            return BalanceOutcome(self.id, account.id, None, message=str(exc))
        return self._outcome_from_parsed(account, parsed)

    def _balance_qwenwork(self, account: Account, site: QoderSite, token: str) -> BalanceOutcome:
        status, payload, _ = auth.openapi_call(self.client, site, site.usage_path, token=token, timeout=20.0)
        if status != 200 or not isinstance(payload, dict):
            raise ProviderError(status, f"{site.name} usage: upstream HTTP {status}")
        wallets = None
        if site.wallets_path:
            ctx_user = (
                (payload.get("data") if isinstance(payload.get("data"), dict) else payload).get("user")
                if isinstance(payload.get("data") if isinstance(payload.get("data"), dict) else payload, dict)
                else None
            )
            is_biz = isinstance(ctx_user, dict) and (ctx_user.get("is_biz") is True or ctx_user.get("isBiz") is True)
            if not is_biz:
                try:
                    ws, wp, _ = auth.openapi_call(self.client, site, site.wallets_path, token=token, timeout=20.0)
                    if ws == 200 and isinstance(wp, dict):
                        wallets = wp
                except Exception:  # noqa: BLE001
                    wallets = None
        parsed = usage.parse_account_context(payload, wallets)
        return self._outcome_from_parsed(account, parsed)

    def _outcome_from_parsed(self, account: Account, parsed: dict[str, Any]) -> BalanceOutcome:
        windows: list[QuotaWindow] = []
        total_remaining = 0.0
        seen_remaining = False
        for w in parsed.get("windows") or []:
            if not isinstance(w, dict):
                continue
            total = w.get("limit")
            used = w.get("amount")
            remaining = w.get("balance")
            if isinstance(total, (int, float)) and isinstance(used, (int, float)):
                remaining = max(0, float(total) - float(used))
            window = QuotaWindow(
                str(w.get("name") or "Credits"),
                used=float(used) if isinstance(used, (int, float)) else None,
                total=float(total) if isinstance(total, (int, float)) else None,
                remaining=float(remaining) if isinstance(remaining, (int, float)) and not isinstance(remaining, bool) else None,
                unit=str(w.get("unit") or "credits"),
                resets_at=str(w.get("resets_at") or ""),
                percent_used=float(w["used"]) if isinstance(w.get("used"), (int, float)) else None,
            )
            windows.append(window)
            if not w.get("aside") and window.remaining is not None:
                total_remaining += window.remaining
                seen_remaining = True
        return BalanceOutcome(
            self.id,
            account.id,
            int(total_remaining) if seen_remaining else None,
            unit="credits",
            message=str(parsed.get("error") or ""),
            windows=windows,
            plan=str(parsed.get("plan") or ""),
            source="native",
        )

    # -- check-in ---------------------------------------------------------- #
    def claim_daily(self, account: Account) -> ClaimOutcome | None:
        if not self.site.checkin:
            return None
        try:
            site = _account_site(self.site, account)
            token = self._device_or_job_token(account, site)
        except ProviderError as exc:
            return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message=str(exc))
        base = site.openapi + checkin.CAMPAIGNS
        pat_token = bool(account.get("pat_auth")) and not _device_token(account)
        runtime = checkin._runtime_for(site)
        unread: Exception | None = None
        try:
            machine = checkin.campaign_machine(str(account.get("uid") or ""), site)
        except checkin.RuntimeMissing as exc:
            # international Qoder needs the device identity; Qoder CN goes on without it
            if runtime.required:
                return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message=str(exc))
            machine = {}
            unread = exc
        except checkin.HelperFailed as exc:
            if runtime.required:
                return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message=str(exc))
            machine = {}
            unread = exc
        try:
            call_token = token
            res = checkin.campaign_call(self.client, base, "GET", None, call_token, machine)
            if not pat_token and res.status_code in (401, 403):
                refreshed = self._rotate_device(account, site)
                res = checkin.campaign_call(self.client, base, "GET", None, refreshed, machine)
            try:
                payload = res.json()
            except ValueError:
                return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message=f"campaigns: unreadable reply {res.text.strip()[:120] or '(empty)'}")
            if res.status_code != 200:
                return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message=f"campaigns: HTTP {res.status_code}")
            now = _now_ms()

            def active(c: dict[str, Any]) -> bool:
                st = checkin.campaign_at(c.get("startAt"))
                en = checkin.campaign_at(c.get("endAt"))
                return (st if st is not None else float("-inf")) <= now and (en is None or now < en)

            items = [x for x in (payload.get("campaigns") if isinstance(payload, dict) else []) or [] if isinstance(x, dict) and x.get("actionType") == "CLAIM_BENEFIT"]
            campaign = next((x for x in items if x.get("claimStatus") == "CLAIMABLE"), None)
            if campaign is None:
                done = next((x for x in items if x.get("claimStatus") == "CLAIMED" and active(x)), None)
                if done is not None:
                    amount = _to_int((done.get("benefit") or {}).get("amount"))
                    return ClaimOutcome(self.id, account.id, CLAIM_ALREADY, credits=amount, message="already claimed this cycle")
                if items:
                    opens = [t for t in [checkin.campaign_at(x.get("startAt")) for x in items] if t is not None and t > now]
                    if opens:
                        return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message="campaigns: today's credits aren't offered yet")
                if unread is not None:
                    # asked without Qoder CN's identity and offered nothing: an
                    # answer for the day, not a failure retried every 30 min
                    return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message=str(unread))
                return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message="no claimable campaign right now")
            cid = str(campaign.get("campaignId") or "")
            if not cid:
                return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message="claimable campaign missing campaignId")
            claim_url = base.rstrip("/") + "/" + cid + "/claim"
            claim_res = checkin.campaign_call(self.client, claim_url, "POST", "{}", call_token, machine)
            if not pat_token and claim_res.status_code in (401, 403):
                refreshed = self._rotate_device(account, site)
                claim_res = checkin.campaign_call(self.client, claim_url, "POST", "{}", refreshed, machine)
            try:
                claim = claim_res.json()
            except ValueError:
                return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message=f"claim: unreadable reply {claim_res.text.strip()[:120] or '(empty)'}")
            said = claim.get("status") if isinstance(claim, dict) else None
            if isinstance(claim, dict) and isinstance(claim.get("data"), dict):
                said = said or claim["data"].get("status")
            if claim_res.status_code != 200:
                return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message=f"claim: HTTP {claim_res.status_code}")
            if said == "CLAIMED":
                benefit = (
                    claim.get("benefit")
                    if isinstance(claim.get("benefit"), dict)
                    else ((claim.get("data") or {}).get("benefit") if isinstance(claim.get("data"), dict) else {}) or {}
                )
                amount = _to_int(benefit.get("amount")) or _to_int((campaign.get("benefit") or {}).get("amount"))
                return ClaimOutcome(self.id, account.id, CLAIM_CLAIMED, credits=amount, message="claimed")
            return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message=f"claim: {said or 'unknown answer'}")
        except (httpx.HTTPError, RuntimeError, ProviderError, ValueError) as exc:
            return ClaimOutcome(self.id, account.id, CLAIM_FAILED, covers_today=False, message=str(exc))

    def _device_or_job_token(self, account: Account, site: QoderSite) -> str:
        if account.get("pat_auth") and not _device_token(account):
            return self._ensure_token(account, site)
        dt = _device_token(account)
        if dt:
            return dt
        return self._ensure_token(account, site)

    def _rotate_device(self, account: Account, site: QoderSite) -> str:
        lock = self._account_lock(account)
        with lock:
            try:
                pair = auth.refresh_device_token(self.client, site, str(account.get("device_refresh") or account.get("deviceRefresh") or ""), chat=False, account=account.data)
            except auth.PatExchangeError as exc:
                raise AuthFailed(401, str(exc)) from exc
            account.commit_credentials({"device_token": pair.token, "device_refresh": pair.refresh})
            account.auth_revision += 1
            return pair.token


def _to_int(v: Any) -> int:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v)
    return 0


class QoderCliCnProvider(QoderCliProvider):
    """The China Qoder CLI lane: qoder.cn."""

    id = "qodercli-cn"
    display_name = "Qoder CLI (CN)"
    site = SITES["qodercli-cn"]


class QoderTeamProvider(QoderCliProvider):
    id = "qoder-team"
    display_name = "Qoder Teams"
    site = SITES["qoder-team"]


class QwenWorkProvider(QoderCliProvider):
    id = "qwenwork"
    display_name = "QwenWork"
    site = SITES["qwenwork"]


class QwenWorkIntlProvider(QoderCliProvider):
    id = "qwenwork-intl"
    display_name = "QwenWork Intl"
    site = SITES["qwenwork-intl"]


class QwenWorkEnterpriseProvider(QoderCliProvider):
    id = "qwenwork-enterprise"
    display_name = "QwenWork 企业版"
    site = SITES["qwenwork-enterprise"]
