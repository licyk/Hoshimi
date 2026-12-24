"""The Qoder reply, its failure mapping, the provider's ask loop and the queue."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from hoshimi.core.providers.base import Account, AuthFailed, QuotaExceeded
from hoshimi.core.providers.qodercli import QoderCliCnProvider, QoderCliProvider
from hoshimi.core.qoder import queue, stream
from hoshimi.core.qoder.encoding import decode_body
from hoshimi.core.qoder.region import CN, GLOBAL, SITES


def envelope(body: Any, status: int = 200) -> str:
    payload = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return "data:" + json.dumps({"headers": {}, "body": payload, "statusCodeValue": status, "statusCode": "OK"})


def chunk(delta: dict[str, Any], **extra: Any) -> str:
    return envelope({"id": "chatcmpl-1", "model": "dfmodel", "choices": [{"index": 0, "delta": delta, **extra}]})


def lines(*frames: str) -> list[str]:
    out: list[str] = []
    for frame in frames:
        out.extend([frame, ""])
    return out


def ok_stream(*frames: str):
    return httpx.Response(200, content="\n".join(frames).encode(), headers={"Content-Type": "text/event-stream"})


def chunk_event_text(chunks: list[dict[str, Any]]) -> list[str]:
    return [c["text"] for c in chunks if c["type"] == "text_delta"]


# -- stream.iter_events ---------------------------------------------------------- #
def test_envelopes_become_events_with_usage_and_credit() -> None:
    frames = lines(
        chunk({"role": "assistant", "content": "Hello"}),
        chunk({"content": "!"}),
        chunk({"content": ""}, finish_reason="stop"),
        envelope({"id": "chatcmpl-1", "choices": [], "usage": {"prompt_tokens": 19, "completion_tokens": 2, "credits": 0.0006, "prompt_tokens_details": {"cached_tokens": 4}}}),
        envelope("[DONE]"),
        "event:finish",
    )
    events = list(stream.iter_events(frames, []))
    assert [e["text"] for e in events if "text" in e] == ["Hello", "!"]
    stop = events[-1]
    assert stop["stop"] == "stop" and stop["usage"]["credit"] == 0.0006 and stop["usage"]["prompt_tokens_details"] == {"cached_tokens": 4}


def test_done_sentinel_ends_the_read() -> None:
    events = list(stream.iter_events(lines(chunk({"content": "hi"}), envelope("[DONE]"), chunk({"content": "never"})), []))
    assert "".join(e.get("text", "") for e in events) == "hi"


def test_native_tool_calls_stream_and_keep_ids() -> None:
    frames = lines(
        chunk({"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "get_weather", "arguments": '{"city":'}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": ' "Paris"}'}}]}),
        chunk({}, finish_reason="tool_calls"),
        envelope("[DONE]"),
    )
    events = list(stream.iter_events(frames, []))
    tool = next(e["tool"] for e in events if "tool" in e)
    args = "".join(e["args"]["text"] for e in events if "args" in e)
    assert tool["id"] == "call_1" and tool["name"] == "get_weather" and tool["index"] == 0
    assert json.loads(tool["args"] + args) == {"city": "Paris"}
    assert events[-1]["stop"] == "tool_calls"


def test_two_calls_at_one_index_with_their_own_ids_are_two_calls() -> None:
    frames = lines(
        chunk({"tool_calls": [{"index": 0, "id": "a", "function": {"name": "f", "arguments": "{}"}}]}),
        chunk({"tool_calls": [{"index": 0, "id": "b", "function": {"name": "g", "arguments": "{}"}}]}),
        envelope("[DONE]"),
    )
    events = list(stream.iter_events(frames, []))
    tools = [e["tool"] for e in events if "tool" in e]
    assert [(t["id"], t["name"]) for t in tools] == [("a", "f"), ("b", "g")]


def test_unnamed_native_call_after_output_is_dropped_and_alone_is_a_502() -> None:
    alone = lines(chunk({"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}), envelope("[DONE]"))
    events = list(stream.iter_events(alone, []))
    error = events[-1]["error"]
    assert error.status == 502 and error.nameless
    after_text = lines(chunk({"content": "hi"}), chunk({"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}), envelope("[DONE]"))
    events2 = list(stream.iter_events(after_text, []))
    assert not any("error" in e for e in events2) and events2[-1]["stop"] == "stop"


def test_text_written_json_tool_call_becomes_a_tool() -> None:
    frames = lines(chunk({"content": '{"tool_calls":[{"name":"f","arguments":{"a":1}}]}'}), chunk({}, finish_reason="stop"), envelope("[DONE]"))
    events = list(stream.iter_events(frames, [{"type": "function", "function": {"name": "f"}}]))
    tool = next(e["tool"] for e in events if "tool" in e)
    assert tool["name"] == "f" and json.loads(tool["args"]) == {"a": 1}
    assert events[-1]["stop"] == "tool_calls"


def test_text_written_xml_calls_are_lifted_only_for_declared_tools() -> None:
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"properties": {"city": {"type": "string"}}}}}]
    frames = lines(chunk({"content": '<function_calls><invoke name="get_weather"><parameter name="city">Paris</parameter></invoke></function_calls>'}), envelope("[DONE]"))
    events = list(stream.iter_events(frames, tools))
    tool = next(e["tool"] for e in events if "tool" in e)
    assert tool["name"] == "get_weather" and json.loads(tool["args"]) == {"city": "Paris"}
    # an undeclared tool stays text
    text_events = list(
        stream.iter_events(
            lines(chunk({"content": '<function_calls><invoke name="other"><parameter name="city">x</parameter></invoke></function_calls>'}), envelope("[DONE]")), tools
        )
    )
    assert "".join(e.get("text", "") for e in text_events).startswith("<function_calls>")


def test_a_cut_text_call_is_a_502_and_code_stays_text() -> None:
    frames = lines(chunk({"content": '<tool_call>{"name":"f","arguments":{"a":'}), envelope("[DONE]"))
    events = list(stream.iter_events(frames, []))
    assert events[-1]["error"].status == 502
    fenced = lines(chunk({"content": "```\n<tool_call>x</tool_call>\n```"}), envelope("[DONE]"))
    events2 = list(stream.iter_events(fenced, []))
    assert not any("error" in e for e in events2) and "<tool_call>x" in "".join(e.get("text", "") for e in events2)


def test_failure_mapping_matches_the_plugin() -> None:
    f = stream.failure(429, json.dumps({"code": "110", "message": "Billing daily count exceeded"}))
    assert f.status == 429 and "usage limit reached" in f.message
    f = stream.failure(
        403, json.dumps({"code": "10605", "message": json.dumps({"serviceAvailable": True, "isQueued": True, "queueType": "p2", "queueCount": 3, "retryAfterSeconds": 12})})
    )
    assert f.status == 503 and f.retry_after == 12 and f.queue and "2 ahead" in f.message
    f = stream.failure(401, json.dumps({"message": json.dumps({"code": 10605, "message": json.dumps({"isQueued": False, "retryAfterSeconds": 5})})}))
    assert f.status == 503 and f.queue and f.queue.get("isQueued") is False
    f = stream.failure(400, json.dumps({"code": "406", "message": "Session blocked"}))
    assert f.status == 400 and f.type == "content_filter" and f.code == "406"
    f = stream.failure(400, json.dumps({"code": "100400", "message": "bad"}))
    assert f.status == 400 and "Qoder refused the request (100400)" in f.message
    f = stream.failure(400, json.dumps({"code": "400", "message": "Error in upstream response: Range of max_tokens should be [1, 8192]"}))
    assert f.status == 400 and f.max_tokens == 8192
    f = stream.failure(400, json.dumps({"code": "400", "message": "Error in upstream response"}))
    assert f.status == 502
    f = stream.failure(403, json.dumps({"message": "Daily allowance exhausted. Confirm to continue at 0.8 times the normal model price using credits."}))
    assert f.status == 429 and "usage limit reached" in f.message
    f = stream.failure(403, json.dumps({"code": "146", "message": "Daily free usage limit reached for this model"}))
    assert f.status == 429 and f.paid_confirm == "146"
    f = stream.failure(403, json.dumps({"code": "101400", "upstream_code": "insufficient_quota", "message": {"code": 101400}}))
    assert f.status == 429 and f.code == "insufficient_quota"
    f = stream.failure(401, json.dumps({"code": "401", "message": "Login expired"}))
    assert f.status == 401 and f.lapsed
    f = stream.failure(401, json.dumps({"code": "105", "message": "Login expired"}))
    assert f.status == 401 and f.lapsed


# -- the provider's ask loop ---------------------------------------------------- #
def _provider(site=GLOBAL, accounts=None, *, listings=None):
    account = Account({"access_token": "jt-1", "uid": "u1", "machine_id": "m1", "expires_at": str(9_999_999_999_999), "personal_token": "pt-1"}, provider_id=site.id)
    cls = {s.id: c for s, c in ((GLOBAL, QoderCliProvider), (CN, QoderCliCnProvider))}.get(site.id, QoderCliProvider)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/model/list"):
            rows = (listings or {}).get("app", [{"key": "dfmodel", "display_name": "DeepSeek-Flash", "enable": True}])
            return httpx.Response(200, json={"app": rows})
        if request.url.path.endswith("/agent_chat_generation"):
            return ok_stream(chunk({"content": "hi"}), envelope({"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "credits": 0.002}}), envelope("[DONE]"))
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = cls(client, accounts or [account])
    provider._handler = handler  # type: ignore[attr-defined]
    return provider, account, seen


def test_the_request_body_is_encoded_signed_and_parsed() -> None:
    provider, account, seen = _provider()
    chunks = list(provider.stream_raw(account, "dfmodel", {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 2000}))
    texts = chunk_event_text(chunks)
    assert texts == ["hi"]
    usage = next(c["usage"] for c in chunks if c["type"] == "usage")
    assert usage["credit"] == 0.002
    assert chunks[-1] == {"type": "finish", "reason": "stop"}
    chat_req = next(r for r in seen if r.url.path.endswith("/agent_chat_generation"))
    assert chat_req.headers["Cosy-ClientType"] == "10" and chat_req.headers["X-Model-Key"] == "dfmodel"
    body = json.loads(decode_body(chat_req.content))
    assert body["model_config"]["key"] == "dfmodel" and body["session_type"] == "app"
    assert body["messages"][0]["role"] == "system" and body["parameters"]["enable_thinking"] is False


def test_login_expired_renews_once_and_resends() -> None:
    calls = {"chat": 0}
    account = Account(
        {"access_token": "jt-1", "refresh_token": "jrt-1", "uid": "u1", "machine_id": "m1", "expires_at": str(9_999_999_999_999), "personal_token": "pt-1"}, provider_id="qodercli"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model/list"):
            return httpx.Response(200, json={"app": [{"key": "dfmodel", "display_name": "DeepSeek-Flash", "enable": True}]})
        if request.url.path.endswith("/jobToken/exchange"):
            return httpx.Response(200, json={"token": "jt-2", "refresh_token": "jrt-2", "expires_in": 86400000})
        if request.url.path.endswith("/userinfo"):
            return httpx.Response(200, json={"id": "u1"})
        if request.url.path.endswith("/agent_chat_generation"):
            calls["chat"] += 1
            if calls["chat"] == 1:
                return httpx.Response(401, json={"code": "401", "message": "Login expired"})
            return ok_stream(chunk({"content": "ok"}), envelope("[DONE]"))
        return httpx.Response(404)

    provider = QoderCliProvider(httpx.Client(transport=httpx.MockTransport(handler)), [account])
    chunks = list(provider.stream_raw(account, "dfmodel", {"messages": [{"role": "user", "content": "hi"}]}))
    assert chunk_event_text(chunks) == ["ok"] and calls["chat"] == 2
    assert account.get("access_token") == "jt-2"


def test_a_refused_pat_marks_the_account_lapsed() -> None:
    account = Account({"access_token": "jt-1", "uid": "u1", "machine_id": "m1", "expires_at": str(9_999_999_999_999), "personal_token": "pt-bad"}, provider_id="qodercli")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model/list"):
            return httpx.Response(200, json={"app": [{"key": "dfmodel", "display_name": "D", "enable": True}]})
        if request.url.path.endswith("/agent_chat_generation"):
            return httpx.Response(401, json={"code": "105", "message": "Login expired"})
        if request.url.path.endswith("/jobToken/exchange"):
            return httpx.Response(401, json={"code": "401"})
        return httpx.Response(404)

    provider = QoderCliProvider(httpx.Client(transport=httpx.MockTransport(handler)), [account])
    with pytest.raises(AuthFailed):
        list(provider.stream_raw(account, "dfmodel", {"messages": [{"role": "user", "content": "hi"}]}))
    assert account.needs_login


def test_nameless_native_call_is_retried_once_and_reclamps_max_tokens() -> None:
    account = Account({"access_token": "jt-1", "uid": "u1", "machine_id": "m1", "expires_at": str(9_999_999_999_999)}, provider_id="qodercli")
    state = {"chat": 0, "max": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model/list"):
            return httpx.Response(200, json={"app": [{"key": "l2model", "display_name": "L2", "enable": True, "is_reasoning": True}]})
        if request.url.path.endswith("/agent_chat_generation"):
            state["chat"] += 1
            body = json.loads(decode_body(request.content))
            state["max"].append(body["parameters"]["max_tokens"])
            if state["chat"] == 1:
                return ok_stream(chunk({"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}), envelope("[DONE]"))
            if state["chat"] == 2 and state["max"][-1] > 8192:
                return httpx.Response(400, json={"code": "400", "message": "Error in upstream response: Range of max_tokens should be [1, 8192]"})
            return ok_stream(chunk({"content": "done"}), envelope("[DONE]"))
        return httpx.Response(404)

    provider = QoderCliProvider(httpx.Client(transport=httpx.MockTransport(handler)), [account])
    chunks = list(provider.stream_raw(account, "l2model", {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 200000}))
    assert chunk_event_text(chunks) == ["done"]
    assert state["chat"] == 3 and state["max"][-1] == 8192


def test_paid_continue_sets_the_confirm_header_when_the_option_is_on() -> None:
    account = Account({"access_token": "jt-1", "uid": "u1", "machine_id": "m1", "expires_at": str(9_999_999_999_999)}, provider_id="qodercli")
    state = {"chat": 0, "paid": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model/list"):
            return httpx.Response(200, json={"app": [{"key": "dfmodel", "display_name": "D", "enable": True}]})
        if request.url.path.endswith("/agent_chat_generation"):
            state["chat"] += 1
            state["paid"].append(request.headers.get("Cosy-Paid-Confirmed"))
            if state["chat"] == 1:
                return httpx.Response(403, json={"code": "146", "message": "Daily free usage limit reached for this model"})
            return ok_stream(chunk({"content": "paid"}), envelope("[DONE]"))
        return httpx.Response(404)

    provider = QoderCliProvider(httpx.Client(transport=httpx.MockTransport(handler)), [account], {"continue_with_credits": True})
    chunks = list(provider.stream_raw(account, "dfmodel", {"messages": [{"role": "user", "content": "hi"}]}))
    assert chunk_event_text(chunks) == ["paid"] and state["paid"] == [None, "true"]
    # with the option off, 145/146 is a quota refusal
    provider2 = QoderCliProvider(httpx.Client(transport=httpx.MockTransport(handler)), [account])
    state["chat"] = 0
    with pytest.raises(QuotaExceeded):
        list(provider2.stream_raw(account, "dfmodel", {"messages": [{"role": "user", "content": "hi"}]}))


def test_a_queued_request_polls_waits_and_releases_its_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    account = Account({"access_token": "jt-1", "uid": "u1", "machine_id": "m1", "expires_at": str(9_999_999_999_999)}, provider_id="qodercli")
    state = {"chat": [], "status": 0, "finish": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model/list"):
            return httpx.Response(200, json={"app": [{"key": "dfmodel", "display_name": "D", "enable": True}]})
        if request.url.path.endswith("/agent_chat_generation"):
            body = json.loads(decode_body(request.content))
            state["chat"].append((body["request_id"], body["request_set_id"]))
            if len(state["chat"]) == 1:
                return httpx.Response(
                    503, json={"code": "10605", "message": json.dumps({"serviceAvailable": True, "isQueued": True, "queueType": "p2", "queueCount": 2, "retryAfterSeconds": 1})}
                )
            return ok_stream(chunk({"content": "queued done"}), envelope("[DONE]"))
        if request.url.path.endswith("/queue/status"):
            state["status"] += 1
            return httpx.Response(200, json={"isQueued": False, "serviceAvailable": True, "retryAfterSeconds": 0})
        if request.url.path.endswith("/ask/finish"):
            state["finish"] += 1
            return httpx.Response(200, json={})
        return httpx.Response(404)

    monkeypatch.setattr(queue, "queue_pause_ms", lambda s: 1)
    provider = QoderCliProvider(httpx.Client(transport=httpx.MockTransport(handler)), [account])
    chunks = list(provider.stream_raw(account, "dfmodel", {"messages": [{"role": "user", "content": "hi"}]}))
    assert chunk_event_text(chunks) == ["queued done"]
    assert state["status"] >= 1 and len(state["chat"]) == 2
    first_id, first_set = state["chat"][0]
    second_id, second_set = state["chat"][1]
    assert first_set == second_set and first_id != second_id
    # the lease lives until the task ends: a new prompt in the same session
    # ends it and tells finish (as Qoder's client does)
    assert state["finish"] == 0
    chunks2 = list(
        provider.stream_raw(
            account,
            "dfmodel",
            {"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "queued done"}, {"role": "user", "content": "next"}], "max_tokens": 2000},
        )
    )
    assert chunk_event_text(chunks2) == ["queued done"] and state["finish"] >= 1


def test_an_error_after_partial_output_is_not_retried() -> None:
    account = Account({"access_token": "jt-1", "uid": "u1", "machine_id": "m1", "expires_at": str(9_999_999_999_999)}, provider_id="qodercli")
    state = {"chat": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model/list"):
            return httpx.Response(200, json={"app": [{"key": "dfmodel", "display_name": "D", "enable": True}]})
        if request.url.path.endswith("/agent_chat_generation"):
            state["chat"] += 1
            return ok_stream(chunk({"content": "partial"}), envelope({"code": "110", "message": "Billing daily count exceeded"}, status=200), envelope("[DONE]"))
        return httpx.Response(404)

    provider = QoderCliProvider(httpx.Client(transport=httpx.MockTransport(handler)), [account])
    out = []
    with pytest.raises(QuotaExceeded):
        out.extend(provider.stream_raw(account, "dfmodel", {"messages": [{"role": "user", "content": "hi"}]}))
    assert [c.get("text") for c in out if c.get("type") == "text_delta"] == ["partial"]
    assert state["chat"] == 1


def test_free_view_catalog_renews_and_reads_again() -> None:
    account = Account({"access_token": "jt-1", "uid": "u1", "machine_id": "m1", "expires_at": str(9_999_999_999_999), "personal_token": "pt-1"}, provider_id="qodercli")
    state = {"exchange": 0, "list": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model/list"):
            state["list"] += 1
            if state["list"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "app": [
                            {"key": "qfmodel", "display_name": "Q", "enable": True, "price_factor": 0},
                            {"key": "dfmodel", "display_name": "D", "enable": False, "price_factor": 1},
                        ]
                    },
                )
            return httpx.Response(200, json={"app": [{"key": "dfmodel", "display_name": "D", "enable": True, "price_factor": 1}]})
        if request.url.path.endswith("/jobToken/exchange"):
            state["exchange"] += 1
            return httpx.Response(200, json={"token": "jt-2", "refresh_token": "jrt-2", "expires_in": 86400000})
        if request.url.path.endswith("/userinfo"):
            return httpx.Response(200, json={"id": "u1"})
        if request.url.path.endswith("/agent_chat_generation"):
            return ok_stream(chunk({"content": "ok"}), envelope("[DONE]"))
        return httpx.Response(404)

    provider = QoderCliProvider(httpx.Client(transport=httpx.MockTransport(handler)), [account])
    chunks = list(provider.stream_raw(account, "dfmodel", {"messages": [{"role": "user", "content": "hi"}]}))
    assert chunk_event_text(chunks) == ["ok"] and state["list"] == 2
    # the listing came back as a free view: the provider renewed the job token
    # (re-exchanged the PAT) once and read the listing again
    assert state["exchange"] == 1 and account.get("access_token") == "jt-2"


def test_qwenwork_lane_uses_its_own_client_and_scene() -> None:
    site = SITES["qwenwork"]
    account = Account(
        {"access_token": "dt-1", "device_token": "dt-1", "device_refresh": "drt-1", "uid": "u1", "machine_id": "m1", "expires_at": str(9_999_999_999_999)}, provider_id=site.id
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/model/list"):
            return httpx.Response(200, json={"qwork": [{"key": "flash", "display_name": "标准", "enable": True}]})
        if request.url.path.endswith("/agent_chat_generation"):
            body = json.loads(decode_body(request.content))
            assert body["session_type"] == "qoder_work" and body["business"]["product"] == "qoder_work"
            assert body["business"]["version"] == "1.1.59" and "chat_task" not in body
            return ok_stream(chunk({"content": "qw"}), envelope("[DONE]"))
        return httpx.Response(404)

    from hoshimi.core.providers.qodercli import QwenWorkProvider

    provider = QwenWorkProvider(httpx.Client(transport=httpx.MockTransport(handler)), [account])
    chunks = list(provider.stream_raw(account, "flash", {"messages": [{"role": "user", "content": "hi"}]}))
    assert chunk_event_text(chunks) == ["qw"]
    chat_req = next(r for r in seen if r.url.path.endswith("/agent_chat_generation"))
    assert chat_req.headers["Cosy-ClientType"] == "6" and chat_req.headers["Cosy-Version"] == "1.1.59"
    assert chat_req.headers["Cosy-Business-Product"] == "qoder_work" and chat_req.headers["Cosy-Scene"] == "qwork"
