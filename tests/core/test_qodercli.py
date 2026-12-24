"""The magpie-aligned Qoder CLI protocol: identity, codec, catalogue, wire, flows.

Every assertion pins a behaviour taken from magpie's
``@magpie-community/opencode-qoder-auth`` plugin (``packages/qoder/index.mjs``).
MockTransport answers the station, so the tests never touch an account.
"""

from __future__ import annotations

import base64
import hashlib
import json
import queue
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from hoshimi.core.login.common import LoginError, LoginReporter
from hoshimi.core.login.qodercli import start_qodercli_login
from hoshimi.core.providers.base import Account
from hoshimi.core.providers.qodercli import QoderCliProvider
from hoshimi.core.qoder import auth, catalog, cosy, encoding, protocol, usage
from hoshimi.core.qoder.region import CN, GLOBAL, SITES, site_of


def mock_client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


# -- encoding ---------------------------------------------------------------- #
def test_encoding_round_trips_and_rotates_the_three_blocks() -> None:
    raw = json.dumps({"messages": [{"role": "user", "content": "hello"}]}, separators=(",", ":")).encode()
    encoded = encoding.encode_body(raw)
    assert encoding.decode_body(encoded) == raw.decode()
    std = base64.b64encode(raw).decode()
    n = len(std)
    a = n // 3
    rotated = std[n - a :] + std[a : n - a] + std[:a]
    table = {ord(encoding.STANDARD_ALPHABET[i]): encoding.CUSTOM_ALPHABET[i] for i in range(len(encoding.STANDARD_ALPHABET))}
    table[ord("=")] = "$"
    assert encoded.decode() == rotated.translate(table)


def test_encoding_handles_empty_and_short_bodies() -> None:
    assert encoding.encode_body(b"") == b""
    assert encoding.decode_body("") == ""
    for raw in (b"a", b"ab", b"abc", b"abcd", "中文".encode()):
        assert encoding.decode_body(encoding.encode_body(raw)) == raw.decode()


# -- COSY signing (desktop app identity) --------------------------------------- #
def test_cosy_headers_carry_the_desktop_identity_and_sign_the_exact_body() -> None:
    creds = cosy.CosyCredentials(user_id="uid-1", auth_token="jt-token", name="Neo", email="neo@example.com", machine_id="machine-1")
    body = encoding.encode_body(b'{"a":1}')
    url = "https://api3.qoder.sh/algo/api/v2/service/pro/sse/agent_chat_generation?Encode=1"
    headers = cosy.cosy_headers(url, creds, body, GLOBAL)

    assert headers["Cosy-ClientType"] == "10"
    assert headers["Cosy-Version"] == "1.1.107-hotfix.5"
    assert headers["Cosy-User"] == "uid-1"
    assert headers["Cosy-MachineId"] == headers["Cosy-MachineToken"] == "machine-1"
    assert headers["Cosy-MachineType"] == "5"
    assert headers["Cosy-ClientIp"] == "machine-1"
    assert headers["Cosy-Business-Product"] == "app"
    assert headers["Cosy-Business-Type"] == "agent"
    assert headers["Cosy-Scene"] == "app"
    assert headers["Cosy-Data-Policy"] == "disagree"
    assert headers["Login-Version"] == "v2"
    assert headers["Cosy-MachineOS"] == cosy.machine_os()
    # No CLI-only body hash headers on the plugin's envelope
    assert "Cosy-Bodyhash" not in headers and "Cosy-Sigpath" not in headers

    scheme, token = headers["Authorization"].split(" ")
    assert scheme == "Bearer" and token.startswith("COSY.")
    payload_b64, sig = token[len("COSY.") :].split(".")
    expected = hashlib.md5(
        payload_b64.encode()
        + b"\n"
        + headers["Cosy-Key"].encode()
        + b"\n"
        + headers["Cosy-Date"].encode()
        + b"\n"
        + body
        + b"\n"
        + b"/api/v2/service/pro/sse/agent_chat_generation"
    ).hexdigest()
    assert sig == expected
    payload = json.loads(base64.b64decode(payload_b64))
    assert payload["version"] == "v1" and payload["cosyVersion"] == "1.1.107-hotfix.5" and payload["ideVersion"] == ""


def test_chat_headers_use_the_machine_identity_and_model_headers() -> None:
    creds = cosy.CosyCredentials(user_id="uid-1", auth_token="jt-token", machine_id="machine-1")
    h = cosy.chat_headers(GLOBAL.chat_url, creds, b"body", GLOBAL, "dfmodel", "system", {"Cosy-MachineToken": "tok", "Cosy-MachineType": "7", "Cosy-MachineCode": "code"})
    assert h["Accept"] == "text/event-stream"
    assert h["X-Model-Key"] == "dfmodel" and h["X-Model-Source"] == "system"
    assert "Cosy-ClientIp" not in h
    assert h["Cosy-MachineToken"] == "tok" and h["Cosy-MachineType"] == "7" and h["Cosy-MachineCode"] == "code"
    assert h["Cosy-MachineId"] == "machine-1"
    assert "Cosy-MachineHostname" in h


def test_cosy_info_is_aes_cbc_under_an_rsa_encrypted_key(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str] = {}
    original = cosy.rsa_encrypt_base64

    def spy(key: str) -> str:
        captured["key"] = key
        return original(key)

    monkeypatch.setattr(cosy, "rsa_encrypt_base64", spy)
    creds = cosy.CosyCredentials(user_id="uid-1", auth_token="jt-token", name="Neo", email="neo@example.com", machine_id="m")
    headers = cosy.cosy_headers("https://api3.qoder.sh/algo/api/v2/model/list", creds, None, GLOBAL)
    assert len(captured["key"]) == 16
    assert len(base64.b64decode(headers["Cosy-Key"])) == 128  # 1024-bit RSA
    payload = json.loads(base64.b64decode(headers["Authorization"].split("COSY.")[1].split(".")[0]))
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    raw = captured["key"].encode()
    decryptor = Cipher(algorithms.AES(raw), modes.CBC(raw)).decryptor()
    plain = decryptor.update(base64.b64decode(payload["info"])) + decryptor.finalize()
    plain = plain[: -plain[-1]]
    info = json.loads(plain)
    assert info == {"uid": "uid-1", "sid": "", "name": "Neo", "email": "neo@example.com", "security_oauth_token": "jt-token"}


def test_cosy_refuses_an_empty_identity_or_machine() -> None:
    with pytest.raises(ValueError):
        cosy.cosy_headers("https://api3.qoder.sh/algo/x", cosy.CosyCredentials(user_id="", auth_token="t", machine_id="m"), None, GLOBAL)
    with pytest.raises(ValueError):
        cosy.cosy_headers("https://api3.qoder.sh/algo/x", cosy.CosyCredentials(user_id="u", auth_token="", machine_id="m"), None, GLOBAL)
    with pytest.raises(ValueError):
        cosy.cosy_headers("https://api3.qoder.sh/algo/x", cosy.CosyCredentials(user_id="u", auth_token="t"), None, GLOBAL)


def test_machine_hostname_is_ascii_safe_and_bounded() -> None:
    assert cosy.machine_hostname("my-host") == "my-host"
    assert cosy.machine_hostname("") == ""
    long = cosy.machine_hostname("a" * 200)
    assert len(long) <= 96 and "sha" not in long
    assert cosy.machine_hostname("主机").startswith("xn--") or len(cosy.machine_hostname("主机")) > 0


# -- sites --------------------------------------------------------------------- #
def test_site_table_matches_the_plugin() -> None:
    assert set(SITES) == {"qodercli", "qodercli-cn", "qoder-team", "qwenwork", "qwenwork-intl", "qwenwork-enterprise"}
    assert GLOBAL.id == "qodercli" and GLOBAL.api == "https://api3.qoder.sh" and GLOBAL.openapi == "https://openapi.qoder.sh"
    assert CN.api == "https://gateway.qoder.com.cn" and CN.openapi == "https://openapi.qoder.com.cn"
    assert GLOBAL.enterprise_models and not CN.enterprise_models
    assert CN.device_chat and not GLOBAL.device_chat
    qw = SITES["qwenwork"]
    assert (qw.client_type, qw.cosy_version, qw.business_product, qw.session_type, qw.model_scene) == ("6", "1.1.59", "qoder_work", "qoder_work", "qwork")
    assert qw.device_only and not qw.pat and not qw.checkin
    assert SITES["qwenwork-intl"].device_client_id == "cc65e5fc-05bd-4f5d-a4e8-0df19aa3d75a"
    assert SITES["qwenwork-intl"].device_redirect == "qwenwork://"
    assert SITES["qoder-team"].org_label and SITES["qoder-team"].client_id == CN.client_id


def test_vpc_and_dedicated_sites_are_derived_from_the_account() -> None:
    assert site_of(CN, {"vpc": "acme"}).api == "https://acme-gateway.vpc.qoder.com.cn"
    assert site_of(CN, {"vpc": "acme.vpc.qoder.com.cn"}).api == "https://acme-gateway.vpc.qoder.com.cn"
    assert site_of(CN, {"vpc": "acme-openapi.vpc.qoder.com.cn"}).vpc == "acme"
    assert site_of(CN, {"dedicated": "corp.rdc.aliyuncs.com"}).openapi == "https://corp-openapi.rdc.aliyuncs.com"
    assert site_of(CN, {"dedicated": "corp.rdc.aliyuncs.com", "dedicated_api": "https://corp.rdc.aliyuncs.com"}).api == "https://corp.rdc.aliyuncs.com"
    lingma = site_of(CN, {"dedicated": "corp.example.com", "lingma": True})
    assert lingma.lingma and lingma.client_type == "0" and lingma.cosy_version == "2.5.18" and lingma.model_scene == "assistant"
    with pytest.raises(ValueError):
        site_of(CN, {"vpc": "not a vpc!"})


# -- auth --------------------------------------------------------------------- #
def test_expires_at_reads_absolute_then_expires_in_ms_then_a_day() -> None:
    now = 1_000_000_000_000
    assert auth.expires_at({"expire_time": (now + 5000) // 1000}, now) == now + 5000
    assert auth.expires_at({"expires_at": "2026-01-01T00:00:00Z"}, now) > now
    assert auth.expires_at({"expires_in": 3600_000}, now) == now + 3600_000
    assert auth.expires_at({}, now) == now + 86_400_000
    assert auth.device_expiry({"expires_in": 60}, now) == now + 60_000


def test_pat_exchange_refresh_and_device_refresh_shapes() -> None:
    seen: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, str(request.url), body))
        if request.url.path == "/api/v1/jobToken/exchange":
            return httpx.Response(200, json={"token": "jt-1", "refresh_token": "jrt-1", "expires_in": 3600_000})
        if request.url.path == "/api/v1/jobToken/refresh":
            return httpx.Response(200, json={"token": "jt-2", "refresh_token": "jrt-2", "expires_at": "2099-01-01T00:00:00Z"})
        if request.url.path == "/api/v1/deviceToken/refresh":
            return httpx.Response(200, json={"token": "dt-2", "refresh_token": "drt-2", "expires_in": 3600})
        if request.url.path == "/api/v1/userinfo":
            return httpx.Response(200, json={"id": "u1", "email": "a@b.c", "name": "N", "organization_id": "org1"})
        return httpx.Response(404)

    with mock_client(handler) as client:
        pair = auth.exchange_job_token(client, CN, "pt-abc")
        assert pair.token == "jt-1" and pair.refresh == "jrt-1" and pair.refresh_token == "jrt-1"
        assert seen[0] == ("POST", "https://openapi.qoder.com.cn/api/v1/jobToken/exchange", {"personal_token": "pt-abc"})
        pair2 = auth.refresh_job_token(client, CN, "jrt-1")
        assert pair2.token == "jt-2" and pair2.refresh == "jrt-2"
        dev = auth.refresh_device_token(client, SITES["qwenwork"], "drt-1", account={"identity": "biz", "team_id": "t9"})
        assert dev.token == "dt-2" and dev.refresh == "drt-2"
        qw_body = seen[-1][2]
        assert qw_body == {"refresh_token": "drt-1", "target": "biz", "team_id": "t9", "client_id": "e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb", "redirect_uri": "qwenwork-cn://"}
        info = auth.fetch_user_info(client, GLOBAL, "jt-1")
        assert (info.user_id, info.email, info.name, info.org_id) == ("u1", "a@b.c", "N", "org1")


def test_a_refused_pat_exchange_is_reported_and_a_refused_job_refresh_is_lapsed() -> None:
    with mock_client(lambda r: httpx.Response(401, json={"code": "105"})) as client:
        with pytest.raises(auth.PatExchangeError, match="refused the PAT"):
            auth.exchange_job_token(client, GLOBAL, "pt-bad")
        with pytest.raises(auth.SignInGone) as gone:
            auth.refresh_job_token(client, GLOBAL, "jrt-bad")
        assert gone.value.expired is True


def test_credential_from_pat_keeps_the_pat_and_reads_identity() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/jobToken/exchange":
            return httpx.Response(200, json={"token": "jt-1", "refresh_token": "jrt-1", "expires_in": 86400000})
        if request.url.path == "/api/v1/userinfo":
            return httpx.Response(200, json={"id": "u1", "email": "a@b.c", "name": "N", "security_mobile": "13800138000", "organization": {"id": "o1", "name": "Acme"}})
        return httpx.Response(404)

    with mock_client(handler) as client:
        credential = auth.credential_from_pat(client, GLOBAL, "pt-abc", machine_id="m-1")
    assert credential["personal_token"] == "pt-abc" and credential["access_token"] == "jt-1"
    assert credential["uid"] == "u1" and credential["machine_id"] == "m-1"
    assert credential["phone_label"] == "138****8000" and credential["card_name"] == "a@b.c"
    assert credential["org_id"] == "o1" and credential["org_name"] == "Acme" and credential["pat_auth"] is True


def test_phone_and_team_names() -> None:
    user = {"security_mobile": "+86 138 0013 8000", "organization": {"id": "o1", "name": "Acme"}}
    assert auth.mask_phone("+86 138 0013 8000") == "138****8000"
    assert auth.phone_label_of(user, "", "") == "138****8000"
    assert auth.card_name_of(SITES["qoder-team"], user, "a@b.c", "N") == "a@b.c · Acme"
    assert auth.card_name_of(SITES["qodercli-cn"], {**user}, "a@b.c", "N") == "a@b.c"
    assert auth.real_email_of("phone_abc@phone.local") == ""


# -- catalogue ----------------------------------------------------------------- #
def test_catalogue_ids_are_keys_and_the_app_scene_leads() -> None:
    listing = {
        "app": [
            {"key": "fast", "display_name": "Fast", "enable": True},
            {
                "key": "qmodel_latest",
                "display_name": "Qwen4-Max",
                "enable": True,
                "is_vl": True,
                "is_reasoning": True,
                "thinking_config": {"disabled": {}, "enabled": {"efforts": {"low": {}, "high": {"is_default": True}, "max": {}}}},
                "context_config": {"200K": {"token_count": 200000, "is_default": True}, "1M": {"token_count": 1000000}},
                "price_factor": 0.5,
            },
        ],
        "chat": [{"key": "performance", "display_name": "Performance", "enable": True}, {"key": "fast", "display_name": "Fast", "enable": True}],
        "byok_enterprise": [{"key": "org-1", "display_name": "Org Model", "source": "organization", "enable": True}],
    }
    entries, fv, _off, renew = catalog.entries_from_listing(listing, GLOBAL)
    # chat-only models are inserted after the model they followed in chat
    # (``performance`` led chat and is not in app; it lands before app's own)
    assert [e.key for e in entries] == ["performance", "fast", "qmodel_latest", "org-1"]
    assert [e.id for e in entries] == [e.key for e in entries]
    qm = next(e for e in entries if e.key == "qmodel_latest")
    assert qm.context == 1_000_000 and qm.windows == [200000, 1000000] and qm.default_window == 200000
    assert qm.efforts == ["low", "high", "max"] and qm.default_effort == "high"
    assert qm.thinks and not qm.always_thinks and qm.rate == 0.5
    spec = catalog.spec_for(qm, "qodercli")
    assert spec.id == "qmodel_latest" and spec.efforts == ("low", "high", "max", "none") and spec.effort_off_id == "none" and spec.effort_default == "high"
    # an enterprise listing with organization models: a missing key no longer
    # triggers a renewal (only a subscription key explicitly off does)
    assert fv is False and renew is False


def test_free_view_hides_a_stale_token_and_auto_is_dropped() -> None:
    listing = {
        "app": [
            {"key": "auto", "display_name": "Auto", "enable": True},
            {"key": "qfmodel", "display_name": "Qwen3.8-Flash", "enable": True, "price_factor": 0},
            {"key": "dfmodel", "display_name": "DeepSeek-Flash", "enable": False, "price_factor": 1},
        ]
    }
    entries, fv, off, _ = catalog.entries_from_listing(listing, CN)
    assert [e.key for e in entries] == ["qfmodel"] and fv is True and off == {"dfmodel"}


def test_always_thinks_when_disabled_branch_is_absent() -> None:
    row = {"key": "cmodel", "display_name": "Cantus", "enable": True, "is_reasoning": True, "thinking_config": {"enabled": {"efforts": {"low": {}, "high": {}}}}}
    entry = catalog.model_info(row, GLOBAL)
    assert entry.thinks and entry.always_thinks
    spec = catalog.spec_for(entry, "qodercli")
    assert spec.effort_off_id is None and spec.can_disable_thinking is False
    assert protocol.effort_for("none", entry, 32000) == (True, "low")
    assert protocol.effort_for(None, entry, 32000) == (True, "")


def test_catalogue_refresh_signs_with_the_desktop_identity_and_caches(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Cosy-ClientType"] == "10"
        assert request.headers["Authorization"].startswith("Bearer COSY.")
        return httpx.Response(200, json={"app": [{"key": "dfmodel", "display_name": "DeepSeek-Flash", "enable": True}]})

    cat = catalog.ModelCatalog(GLOBAL, path=tmp_path / "m.json")
    creds = cosy.CosyCredentials(user_id="u", auth_token="jt", machine_id="m")
    with mock_client(handler) as client:
        assert cat.refresh(client, creds) is True
    assert cat.ids() == ["dfmodel"]
    again = catalog.ModelCatalog(GLOBAL, path=tmp_path / "m.json")
    assert again.ids() == ["dfmodel"]


def test_public_model_id_is_the_display_name_else_the_key(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"app": [{"key": "gmodel", "display_name": "GLM-5.3", "enable": True}, {"key": "xmodel", "display_name": "xmodel", "enable": True}]},
        )

    creds = cosy.CosyCredentials(user_id="u", auth_token="jt", machine_id="m")
    account = Account({"access_token": "jt", "uid": "u", "machine_id": "m", "expires_at": str(9_999_999_999_999)}, provider_id="qodercli")
    provider = QoderCliProvider(mock_client(handler), [account])
    provider.catalog = catalog.ModelCatalog(GLOBAL, path=tmp_path / "m.json")
    assert provider.catalog.refresh(mock_client(handler), creds) is True
    assert provider.public_model_id("gmodel") == "GLM-5.3"
    assert provider.public_model_id("xmodel") == "xmodel"
    assert provider.public_model_id("unknown") == "unknown"
    assert provider.upstream_model_key("GLM-5.3") == "gmodel"
    assert provider.upstream_model_key("gmodel") == "gmodel"


# -- protocol ------------------------------------------------------------------ #
def test_system_prompt_cleaning_matches_the_plugin() -> None:
    assert protocol.clean_system("You are Claude Code, Anthropic's official CLI for Claude.") == "You are a Claude agent, built on Anthropic's Claude Agent SDK."
    assert protocol.clean_system("You are an AI agent powered by DeepSeek Harness.") == "You are an AI agent, powered by DeepSeek Harness."
    assert protocol.clean_system("You are ZCode, an interactive agent") == "You are ZCode. You are an interactive agent"
    assert protocol.clean_system("You are Kimi Code, an interactive general AI agent") == "You are a coding agent, an interactive general AI agent"
    assert protocol.clean_system("You are Qoder, a helpful agent") == "You are Qoder, a helpful agent"


def test_tool_turns_pair_by_id_and_repair_lost_ids() -> None:
    msgs = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "lost", "content": "result"},
        {"role": "tool", "tool_call_id": "orphan", "content": "dangling"},
    ]
    wire = protocol.qoder_messages(msgs)
    assistant = wire[1]
    call_id = assistant["tool_calls"][0]["id"]
    assert call_id.startswith("call_")
    assert wire[2] == {"role": "tool", "tool_call_id": call_id, "content": "result"}
    # a result with no call left to answer becomes text in a user's turn
    assert wire[3]["role"] == "user" and "dangling" in protocol.text_of(wire[3]["content"])


def test_reasoning_is_replayed_and_call_only_turns_get_a_placeholder() -> None:
    msgs = [
        {"role": "assistant", "content": "", "reasoning_content": "think", "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"}}]},
    ]
    wire = protocol.qoder_messages(msgs)
    assert wire[0]["reasoning_content"] == "think" and wire[0]["content"] == ""
    qwen = protocol.qoder_messages(msgs, call_text=" ")
    assert qwen[0]["content"] == " "


def test_window_for_picks_the_smallest_that_holds_the_request() -> None:
    entry = catalog.model_info(
        {"key": "q", "display_name": "Q", "enable": True, "context_config": {"200K": {"token_count": 200000, "is_default": True}, "1M": {"token_count": 1000000}}},
        GLOBAL,
    )
    small = {"messages": [{"role": "user", "content": "hi"}], "tools": []}
    assert protocol.window_for(small, entry, 1000) == 200000
    big = {"messages": [{"role": "user", "content": "x" * 700_000}], "tools": []}
    assert protocol.window_for(big, entry, 1000) == 1000000


def test_cache_marked_marks_the_last_markable_block() -> None:
    msgs = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "yo"}]},
        {"role": "user", "content": [{"type": "text", "text": "more"}, {"type": "image_url", "image_url": {"url": "data:x"}}]},
    ]
    out = protocol.cache_marked(msgs)
    assert "contents" in out[0] and "contents" in out[2]
    assert "cache_control" not in out[0]["content"][0]
    assert out[2]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert out[2]["contents"][-1]["cache_control"] == {"type": "ephemeral"}
    tool_last = [*msgs[:2], {"role": "tool", "tool_call_id": "x", "content": "r"}]
    assert not any("cache_control" in json.dumps(m) for m in protocol.cache_marked(tool_last))


def test_session_and_task_ids_follow_the_plugin() -> None:
    chat = {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "first"}]}
    a = protocol.session_of(chat)
    assert a == protocol.session_of({"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "first"}, {"role": "assistant", "content": "x"}]})
    assert a != protocol.session_of({"messages": [{"role": "system", "content": "other"}, {"role": "user", "content": "first"}]})
    assert protocol.session_of(chat, "named") != a
    assert protocol.session_of({**chat, "prompt_cache_key": "k"}) == protocol.session_of({**chat, "prompt_cache_key": "k"})
    assert protocol.session_of({**chat, "prompt_cache_key": "k1"}) != protocol.session_of({**chat, "prompt_cache_key": "k2"})
    t1 = protocol.task_of(a, chat, now=1000)
    t2 = protocol.task_of(a, {**chat, "messages": [*chat["messages"], {"role": "assistant", "content": "y"}, {"role": "tool", "tool_call_id": "c", "content": "r"}]}, now=2000)
    assert t1.id == t2.id and t1 is t2
    t3 = protocol.task_of(a, {"messages": [*chat["messages"], {"role": "user", "content": "next"}]}, now=3000)
    assert t3.id != t1.id and t3.name == "next"


def test_typed_unions_types_an_untyped_one_of_of_objects() -> None:
    schema = {
        "type": "object",
        "properties": {"x": {"oneOf": [{"$ref": "#/$defs/A"}, {"type": "object"}]}, "y": {"oneOf": [{"type": "string"}, {"type": "object"}]}},
        "$defs": {"A": {"type": "object"}},
    }
    out = protocol.typed_unions(schema)
    assert out["properties"]["x"]["type"] == "object"
    assert "type" not in out["properties"]["y"]


def test_model_config_carries_only_the_client_fields() -> None:
    entry = catalog.model_info(
        {
            "key": "dfmodel",
            "display_name": "DeepSeek-Flash",
            "enable": True,
            "is_vl": True,
            "is_reasoning": True,
            "max_input_tokens": 180_000,
            "minimal_version": "9",
            "price_factor": 1,
        },
        GLOBAL,
    )
    cfg = protocol.model_config(entry, True, GLOBAL)
    assert cfg == {
        "key": "dfmodel",
        "display_name": "DeepSeek-Flash",
        "model": "",
        "format": "openai",
        "is_vl": True,
        "is_reasoning": True,
        "api_key": "",
        "url": "",
        "source": "system",
        "max_input_tokens": 180_000,
    }
    off = protocol.model_config(entry, False, GLOBAL)
    assert off["is_reasoning"] is False
    bad = catalog.model_info({"key": "auto", "display_name": "Auto", "enable": True}, GLOBAL)
    with pytest.raises(ValueError):
        protocol.model_config(bad, False, GLOBAL)


def test_formatted_turns_an_object_schema_into_the_structured_output_tool() -> None:
    chat = {"response_format": {"type": "json_schema", "json_schema": {"name": "a", "schema": {"type": "object", "properties": {"a": {"type": "string"}}}}}, "messages": []}
    out = protocol.formatted(chat)
    assert out["tools"][0]["function"]["name"] == "StructuredOutput" and out["tool_choice"] == "required"
    entry = catalog.model_info({"key": "dfmodel", "display_name": "D", "enable": True}, GLOBAL)
    body = protocol.qoder_body(out, entry, GLOBAL)
    assert body["tools"][0]["function"]["name"] == "StructuredOutput"
    other = {
        "response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "object"}}},
        "tools": [{"type": "function", "function": {"name": "mine"}}],
        "messages": [],
    }
    assert protocol.formatted(other) is other
    line = protocol.format_line({"response_format": {"type": "json_schema", "schema": {"type": "object"}}})
    assert "Respond with a single JSON value and nothing else" in line


def test_qoder_body_envelope_follows_the_site() -> None:
    entry = catalog.model_info(
        {
            "key": "dfmodel",
            "display_name": "DeepSeek-Flash",
            "enable": True,
            "is_reasoning": True,
            "max_input_tokens": 180000,
            "thinking_config": {"disabled": {}, "enabled": {"efforts": {"high": {}, "max": {"is_default": True}}}},
        },
        GLOBAL,
    )
    chat = {
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [{"type": "function", "function": {"name": "t", "description": "d", "parameters": {"oneOf": [{"type": "object"}]}}}],
        "max_tokens": 2000,
    }
    body = protocol.qoder_body(chat, entry, GLOBAL)
    assert body["session_type"] == "app" and body["business"]["product"] == "app" and body["business"]["version"] == "1.1.107-hotfix.5"
    assert body["business"]["model_key"] == "dfmodel" and body["business"]["stage"] == "start"
    assert body["chat_task"] == "FREE_INPUT" and body["version"] == "3"
    assert body["parameters"]["enable_thinking"] is True and body["parameters"]["reasoning_effort"] == "max"
    assert body["parameters"]["context_length"] == 180000
    qw = protocol.qoder_body(chat, entry, SITES["qwenwork"])
    assert "chat_task" not in qw and qw["session_type"] == "qoder_work" and qw["business"]["product"] == "qoder_work"
    assert "model_key" not in qw["business"] and qw["business"]["version"] == "1.1.59"
    assert protocol.kimi_model(catalog.model_info({"key": "kmodel_latest", "display_name": "Kimi-K3", "enable": True}, GLOBAL), "kmodel_latest")
    assert protocol.reclamp({"maxTokens": 8192}, {"parameters": {"max_tokens": 16000}}, entry) is True
    assert protocol.output_cap(catalog.model_info({"key": "lmodel", "display_name": "L", "enable": True}, CN)) == 131072


# -- login --------------------------------------------------------------------- #
def _reporter() -> tuple[LoginReporter, dict[str, Any]]:
    state: dict[str, Any] = {}

    def update(values: dict[str, Any]) -> None:
        state.update(values)

    return LoginReporter(update, inputs=queue.Queue(), cancelled=threading.Event()), state


def test_pat_login_reports_the_integrations_page_and_files_the_credential() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/jobToken/exchange":
            return httpx.Response(200, json={"token": "jt-1", "refresh_token": "jrt-1", "expires_in": 100})
        if request.url.path == "/api/v1/userinfo":
            return httpx.Response(200, json={"id": "u1", "email": "a@b.c"})
        return httpx.Response(404)

    reporter, state = _reporter()
    import os

    os.environ["QODER_PAT"] = "pt-abc"
    try:
        with mock_client(handler) as client:
            credential = start_qodercli_login(client, reporter, "qodercli")
    finally:
        os.environ.pop("QODER_PAT", None)
    assert credential["access_token"] == "jt-1" and credential["uid"] == "u1"
    assert state["login_url"] == "https://qoder.com/account/integrations"


def test_pat_login_uses_the_cn_hosts() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/jobToken/exchange":
            assert str(request.url).startswith("https://openapi.qoder.com.cn")
            return httpx.Response(200, json={"token": "jt-1", "refresh_token": "jrt-1", "expires_in": 100})
        if request.url.path == "/api/v1/userinfo":
            return httpx.Response(200, json={"id": "u1"})
        return httpx.Response(404)

    reporter, state = _reporter()
    reporter.inputs.put("pt-cn")
    with mock_client(handler) as client:
        # the browser flow is not available in the CN lane's PAT wait; the
        # pasted token answers at once
        from hoshimi.core.login import qodercli as login

        credential = login._wait_for_pat(client, reporter, CN, 5.0)
    assert credential["access_token"] == "jt-1" and state["waiting_for"] == ""


def test_a_token_that_is_not_a_pat_is_refused() -> None:
    reporter, _ = _reporter()
    reporter.inputs.put("not-a-pat")
    with mock_client(lambda r: httpx.Response(404)) as client:
        from hoshimi.core.login import qodercli as login

        with pytest.raises(LoginError, match="starts with 'pt-'"):
            login._wait_for_pat(client, reporter, CN, 2.0)


def test_the_global_lane_runs_the_device_flow_when_no_pat_is_pasted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/deviceToken/poll":
            return httpx.Response(200, json={"token": "dt-1", "refresh_token": "drt-1", "expires_in": 3600, "user_id": "u1"})
        if request.url.path == "/api/v1/me/jobToken":
            return httpx.Response(200, json={"token": "jt-1", "refresh_token": "jrt-1", "expires_in": 86400000})
        if request.url.path == "/api/v1/userinfo":
            return httpx.Response(200, json={"id": "u1", "email": "a@b.c"})
        return httpx.Response(404)

    reporter, state = _reporter()
    with mock_client(handler) as client:
        credential = start_qodercli_login(client, reporter, "qodercli")
    assert credential["access_token"] == "jt-1" and credential["device_token"] == "dt-1"
    assert credential["device_refresh"] == "drt-1" and credential["uid"] == "u1"
    url = urlsplit(state["login_url"])
    assert url.netloc == "qoder.com" and url.path == "/device/selectAccounts"
    q = parse_qs(url.query)
    assert q["client_id"] == ["732aef47-9cf2-46a2-95fe-4cebb5d0d1fa"] and "redirect_uri" not in q
    assert q["challenge_method"] == ["S256"] and q["nonce"] and q["machine_id"] and q["challenge"]


def test_qoder_cn_falls_back_to_device_token_chat_when_job_token_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/deviceToken/poll":
            return httpx.Response(200, json={"token": "dt-1", "refresh_token": "drt-1", "expires_in": 3600, "user_id": "u1"})
        if request.url.path == "/api/v1/me/jobToken":
            return httpx.Response(400, json={"code": "400"})
        if request.url.path == "/api/v1/userinfo":
            return httpx.Response(200, json={"id": "u1"})
        return httpx.Response(404)

    reporter, _ = _reporter()
    from hoshimi.core.login import qodercli as login

    with mock_client(handler) as client:
        cred = login._device_flow(client, CN, reporter)
    assert cred["access_token"] == "dt-1" and cred["device_chat"] is True and cred["device_token"] == "dt-1"


def test_vpc_and_dedicated_login_derive_hosts() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/algo/api/v1/version":
            return httpx.Response(404)
        return httpx.Response(404)

    reporter, _ = _reporter()
    from hoshimi.core.login import qodercli as login

    with mock_client(handler) as client, pytest.raises(LoginError, match="no Qoder CN IDE sign-in"):
        login.start_qodercli_dedicated_login(client, reporter, "qodercli-cn", "corp.example.com")
    from hoshimi.core.qoder.region import vpc_instance

    assert vpc_instance("acme.vpc.qoder.com.cn", "vpc.qoder.com.cn") == "acme"
    assert vpc_instance("https://acme-gateway.vpc.qoder.com.cn/", "vpc.qoder.com.cn") == "acme"
    assert vpc_instance("http://acme.vpc.qoder.com.cn", "vpc.qoder.com.cn") == ""
    assert vpc_instance("1.2.3.4", "vpc.qoder.com.cn") == ""


# -- usage --------------------------------------------------------------------- #
def test_parse_usage_reports_pools_totals_and_dedicated_packages() -> None:
    env = {
        "displayMode": "qoder",
        "qoderUsage": {
            "userType": "personal_pro",
            "expiresAt": 1700000000,
            "userQuota": {"name": "Credits", "total": 1000, "used": 200, "unit": "credits"},
            "addOnQuota": {"name": "Add-on credits", "total": 500, "remaining": 100, "unit": "credits"},
            "dedicatedResourcePackages": [
                {
                    "name": "act-1",
                    "total": 10,
                    "used": 3,
                    "unit": "credits",
                    "expiresAt": "2099-01-01T00:00:00Z",
                    "displayLabels": [{"dimension": "title", "valueI18n": {"en_US": "SOTA"}}],
                }
            ],
        },
    }
    parsed = usage.parse_usage(env)
    assert parsed["plan"] == "personal_pro"
    names = [w["name"] for w in parsed["windows"]]
    assert names[0] == "Total credits" and "Credits" in names and "SOTA" in names
    total = parsed["windows"][0]
    assert total["amount"] == 600 and total["limit"] == 1500
    sota = next(w for w in parsed["windows"] if w["name"] == "SOTA")
    assert sota["aside"] is True and sota["runs_out"] == 7
    assert usage.spent_of({"displayMode": "qoder", "qoderUsage": {"userQuota": {"total": 100, "used": 100}}}) == "100 / 100 credits"
    assert usage.spent_of({"displayMode": "qoder", "qoderUsage": {"userQuota": {"total": 100, "used": 100}, "addOnQuota": {"total": 50, "remaining": 10}}}) == ""
    assert usage.free_plan({"displayMode": "qoder", "qoderUsage": {"userType": "personal_standard"}})


def test_parse_account_context_reports_qwenwork_credits_and_wallets() -> None:
    ctx = {"data": {"plan": {"name": "Pro", "next_refresh_date": "2099-01-01T00:00:00Z"}, "quota": {"total": 100, "used": 25, "remaining": 75}}}
    parsed = usage.parse_account_context(ctx, None)
    assert parsed["plan"] == "Pro" and parsed["windows"][0]["display"] == "25 / 100 credits"
    personal = {"data": {"quota": {"total": None, "remaining": 50}}}
    wallets = {
        "data": {
            "daily_credits": {"total_balance": 10},
            "monthly_credits": {"total_balance": 40},
            "active_wallets": {"wallets": [{"balance": 30, "valid_to": "2099-01-01T00:00:00Z"}]},
        }
    }
    out = usage.parse_account_context(personal, wallets, now_ms=1_000_000)
    assert out["balance"] == "50 credits (daily 10 · monthly 40)"
    assert out["windows"][0]["balance"] == 50 and out["windows"][0]["runs_out"] == 30
    assert "error" in usage.parse_account_context({"data": {}})
