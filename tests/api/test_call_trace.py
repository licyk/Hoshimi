"""Full call payloads stay separate from summaries and follow inference/retention boundaries."""

from __future__ import annotations

import asyncio
import gzip
import json
import random
import re
import sqlite3
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from hoshimi.api.app import create_app
from hoshimi.api.call_trace import CallTraceMiddleware
from hoshimi.api.inference import tracked_chunks
from hoshimi.core.call_trace import ClientExchange, current_trace
from hoshimi.core.db import MIGRATIONS, Database
from hoshimi.core.errors import ModelNotFoundError
from hoshimi.core.net.client import NetworkClient, operation
from hoshimi.core.stats import StatsStore
from tests.conftest import make_services


def detail(client: Any) -> dict[str, Any]:
    row = client.get("/api/v1/stats/calls").json()["calls"][0]
    assert "trace" not in row
    response = client.get(f"/api/v1/stats/calls/{row['seq']}")
    assert response.status_code == 200
    return response.json()["trace"]


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses", "/v1/messages", "/api/v1/playground/chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
def test_client_bodies_match_actual_protocol_reply(client: Any, path: str, stream: bool) -> None:
    body: dict[str, Any] = {"model": "fake-1", "stream": stream}
    if path == "/v1/responses":
        body["input"] = "hello 世界"
    else:
        body["messages"] = [{"role": "user", "content": "hello 世界"}]
        body["max_tokens"] = 20
    response = client.post(path, json=body, headers={"Authorization": "Bearer private-client-key"})
    assert response.status_code == 200
    trace = detail(client)
    assert json.loads(trace["client_request"]["body"]) == body
    assert trace["client_request"]["headers"]["authorization"] == "***"
    assert trace["client_response"]["body"] == response.text
    assert trace["client_response"]["status"] == 200
    assert trace["client_response"]["complete"] is True
    assert trace["response"]["complete"] is True
    assert trace["response"]["chunks"]
    assert "private-client-key" not in json.dumps(trace)


def test_failure_old_record_missing_record_and_reset(client: Any, services: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*args, **kwargs):
        raise ModelNotFoundError("Unknown model")

    monkeypatch.setattr(services.registry, "stream", missing)
    response = client.post("/v1/chat/completions", json={"model": "unknown/model", "messages": []})
    assert response.status_code == 404
    trace = detail(client)
    assert trace["client_response"]["body"] == response.text
    assert trace["client_response"]["status"] == 404
    assert trace["upstream"] == []
    row = services.stats.record(model="historical", ok=True)
    assert client.get(f"/api/v1/stats/calls/{row['seq']}").json()["trace"] is None
    # A row retention removed (or a seq never issued) is an empty detail, not a failure:
    # a client still holding the row from an older page shows "nothing kept".
    client.delete("/api/v1/stats")
    gone = client.get(f"/api/v1/stats/calls/{row['seq']}")
    assert gone.status_code == 200 and gone.json() == {"id": "", "trace": None, "pruned": True}
    assert client.get("/api/v1/stats/calls/999999").json()["pruned"] is True
    assert services.stats.db.fetchall("SELECT * FROM call_traces") == []
    assert client.get(f"/api/v1/stats/calls/{row['seq']}").json()["pruned"] is True


def test_detail_requires_management_key_and_supports_mount_prefix() -> None:
    services = make_services(access_token="management-key", model_api_key="inference-key")
    with TestClient(create_app(services, serve_ui=False, api_prefix="/gateway"), base_url="http://localhost") as client:
        response = client.post("/gateway/v1/chat/completions", headers={"Authorization": "Bearer inference-key"}, json={"model": "fake-1", "messages": []})
        assert response.status_code == 200
        url = "/gateway/api/v1/stats/calls/1"
        assert client.get(url).status_code == 401
        assert client.get(url, headers={"Authorization": "Bearer inference-key"}).status_code == 401
        result = client.get(url, headers={"Authorization": "Bearer management-key"})
        assert result.status_code == 200
        assert result.json()["trace"]["client_request"]["url"] == "/gateway/v1/chat/completions"


class Chunks(httpx.SyncByteStream):
    def __init__(self, parts: list[bytes]):
        self.parts, self.closed = parts, False

    def __iter__(self):
        yield from self.parts

    def close(self):
        self.closed = True


def test_upstream_attempts_sse_compression_and_credentials() -> None:
    store = StatsStore()
    turn = store.turn("m")
    sse = 'data: {"text":"你好"}\n\ndata: [DONE]\n\n'.encode()
    compressed = gzip.compress(sse)
    streams = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fail":
            return httpx.Response(503, text="refused upstream-secret", headers={"set-cookie": "session=cookie-secret"})
        stream = Chunks([compressed[:12], compressed[12:]])
        streams.append(stream)
        return httpx.Response(200, headers={"content-encoding": "gzip", "content-type": "text/event-stream"}, stream=stream)

    with NetworkClient(provider="example", transport=httpx.MockTransport(handle)) as client:

        def generate():
            turn.trace.route = {"account": "a1", "attempt": 1}
            client.post("https://example.test/fail?key=query-secret", json={"messages": ["hi"]}, headers={"Authorization": "Bearer upstream-secret"})
            # Token maintenance inside an inference call must never be captured.
            with operation("token_refresh"):
                client.post("https://example.test/fail", json={"refresh_token": "refresh-secret"})
            turn.trace.route = {"account": "a2", "attempt": 2}
            with client.stream("POST", "https://example.test/good", json={"model": "actual", "stream": True}) as response:
                assert response.read() == sse
                yield {"type": "text_delta", "text": "你好"}

        list(turn.wrap(generate()))
    trace = store.call_trace(1)["trace"]
    first, second = trace["upstream"]
    assert first["response"]["status"] == 503
    assert first["response_body"]["body"] == "refused ***"
    assert first["request"]["headers"]["authorization"] == "***"
    assert first["response"]["headers"]["set-cookie"] == "***"
    assert first["account"] == "a1" and second["account"] == "a2"
    assert json.loads(second["request"]["body"]) == {"model": "actual", "stream": True}
    assert second["response_body"]["body"] == sse.decode()
    assert second["response_body"]["complete"] is True
    assert streams[0].closed
    assert current_trace.get() is None
    assert not any(secret in json.dumps(trace) for secret in ("upstream-secret", "query-secret", "cookie-secret", "refresh-secret"))
    store.close()


def test_partial_stream_and_concurrent_calls_are_isolated() -> None:
    store = StatsStore()

    def run(name: str):
        turn = store.turn(name)
        stream = Chunks([name.encode(), b"unread"])
        with NetworkClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))) as client:

            def generate():
                with client.stream("POST", "https://example.test/infer", json={"model": name}) as response:
                    for chunk in response.iter_bytes():
                        yield {"type": "text_delta", "text": chunk.decode()}

            chunks = turn.wrap(generate())
            assert next(chunks)["text"] == name
            assert current_trace.get() is None
            chunks.close()
        assert stream.closed

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run, ["one", "two"]))
    rows, _ = store.calls()
    for row in rows:
        trace = store.call_trace(row["seq"])["trace"]
        assert trace["response"]["complete"] is False
        assert trace["upstream"][0]["response_body"]["body"] == row["model"]
        assert trace["upstream"][0]["response_body"]["complete"] is False
    store.close()


def test_internal_playground_call_and_persistence_retention(tmp_path: Any) -> None:
    services = make_services()
    db = Database(tmp_path / "trace.db")
    services.stats = StatsStore(db=db)
    body = {"messages": [{"role": "user", "content": "internal call"}]}
    list(tracked_chunks(services, "fake-1", body, origin="playground", stream=True))
    services.stats.close()
    db.close()
    db = Database(tmp_path / "trace.db")
    store = StatsStore(db=db)
    trace = store.call_trace(1)["trace"]
    assert trace["client_request"] is None
    assert trace["request"] == body
    assert trace["response"]["complete"] is True
    with db.transaction() as conn:
        conn.execute("UPDATE calls SET ts = ?", (time.time() - 100 * 86400,))
        store._prune(conn, time.time())
    assert store.call_trace(1) is None
    assert db.fetchall("SELECT * FROM call_traces") == []
    store.save_trace("missing", zlib.compress(json.dumps(trace).encode()))
    store.flush()
    assert db.fetchall("SELECT * FROM call_traces") == []
    store.close()
    db.close()
    services.registry.close()


def test_middleware_marks_failed_delivery_incomplete() -> None:
    store = StatsStore()

    async def app(scope, receive, send):
        await receive()
        turn = store.turn("m")
        turn.finish()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        await send({"type": "http.response.body", "body": b"lost"})

    async def receive():
        return {"type": "http.request", "body": b"{}"}

    async def send(message):
        if message.get("body") == b"lost":
            raise OSError("disconnected")

    with pytest.raises(OSError):
        asyncio.run(CallTraceMiddleware(app)({"type": "http", "method": "POST", "path": "/v1/responses", "headers": []}, receive, send))
    trace = store.call_trace(1)["trace"]
    assert trace["client_response"]["body"] == "first"
    assert trace["client_response"]["complete"] is False
    assert trace["client_response"]["finished"] is True
    store.close()


def test_network_failure_retains_request_without_inventing_response() -> None:
    store = StatsStore()
    turn = store.turn("m")

    def fail(request):
        raise httpx.ConnectError("connection refused", request=request)

    with NetworkClient(transport=httpx.MockTransport(fail)) as client:

        def generate():
            client.post("https://example.test/infer", json={"model": "m"})
            yield {}

        with pytest.raises(httpx.RequestError):
            list(turn.wrap(generate()))
    attempt = store.call_trace(1)["trace"]["upstream"][0]
    assert attempt["error"] == "ConnectError"
    assert json.loads(attempt["request"]["body"]) == {"model": "m"}
    assert "response" not in attempt
    assert attempt["response_body"]["complete"] is False
    assert current_trace.get() is None
    store.close()


def test_bedrock_sdk_records_parameters_and_events(monkeypatch: pytest.MonkeyPatch) -> None:
    from hoshimi.core.providers import bedrock
    from hoshimi.core.providers.base import Account

    events = [{"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "hello"}}}, {"messageStop": {"stopReason": "end_turn"}}]

    class EventStream:
        closed = False

        def __iter__(self):
            yield from events

        def close(self):
            self.closed = True

    stream = EventStream()

    class SDK:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def converse_stream(self, **payload):
            assert payload["modelId"] == "model-a"
            return {"stream": stream, "ResponseMetadata": {"HTTPStatusCode": 200}}

    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "botocore.eventstream", SimpleNamespace(EventStreamBuffer=object))
    monkeypatch.setitem(sys.modules, "botocore.exceptions", SimpleNamespace(ClientError=type("ClientError", (Exception,), {})))
    monkeypatch.setattr(bedrock, "bedrock_config", lambda *args: None)
    monkeypatch.setattr(bedrock.BedrockProvider, "_session", staticmethod(lambda *args: SimpleNamespace(client=lambda *args, **kwargs: SDK())))
    store = StatsStore()
    turn = store.turn("model-a")
    with httpx.Client() as client:
        provider = bedrock.BedrockProvider(client, [Account({"aws_access_key_id": "id", "aws_secret_access_key": "secret"})])
        list(turn.wrap(provider.stream_raw(provider.accounts[0], "model-a", {"messages": [{"role": "user", "content": "hi"}]})))
    attempt = store.call_trace(1)["trace"]["upstream"][0]
    assert attempt["protocol"] == "aws-sdk"
    assert attempt["request"]["modelId"] == "model-a"
    assert attempt["response"]["events"] == events
    assert attempt["response"]["complete"] is True
    assert stream.closed
    store.close()


def _image(mime: str = "image/png", size: int = 64 * 1024, seed: bytes = b"\x01") -> str:
    import base64

    return f"data:{mime};base64," + base64.b64encode(seed * (size // len(seed))).decode()


def test_repeated_bodies_are_stored_once_and_images_by_content(client: Any, services: Any) -> None:
    """The same body seen three times costs one copy; the same image across calls costs one blob."""
    image = _image()
    body = {"model": "fake-1", "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": image}}]}]}
    assert client.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer private-client-key"}).status_code == 200
    assert client.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer private-client-key"}).status_code == 200
    rows = client.get("/api/v1/stats/calls").json()["calls"]
    assert len(rows) == 2
    first = client.get(f"/api/v1/stats/calls/{rows[1]['seq']}").json()["trace"]
    second = client.get(f"/api/v1/stats/calls/{rows[0]['seq']}").json()["trace"]
    # The raw client body is the copy that is kept; the parsed input refers to it, and so does
    # the upstream body when it is the same text.
    assert image not in json.dumps(first)
    assert "$blob" in first["client_request"]["body"]
    assert (
        first["request"]["messages"][0]["content"][0]["image_url"]["url"]["$blob"]
        == json.loads(re.search(r"\{[^{}]*\"\$blob\"[^{}]*\}", first["client_request"]["body"]).group(0))["$blob"]
    )
    # The fake lane has no HTTP transport, so there is no upstream copy here; the next test
    # covers an upstream body that repeats the client's.
    assert first["upstream"] == []
    stored = services.stats.db.fetchall("SELECT id, mime, size FROM trace_blobs")
    assert len(stored) == 1 and stored[0]["mime"] == "image/png" and stored[0]["size"] == 64 * 1024
    # The same image in the second call reuses the first blob: two references, one row.
    assert services.stats.db.fetchone("SELECT COUNT(*) AS n FROM call_trace_blobs")["n"] == 2
    assert second["request"]["messages"][0]["content"][0]["image_url"]["url"]["$blob"] == stored[0]["id"]
    assert client.get(f"/api/v1/stats/blobs/{stored[0]['id']}").content == b"\x01" * (64 * 1024)
    assert client.get("/api/v1/stats/blobs/" + "0" * 32).status_code == 404
    # The blob goes with the last call that referenced it.
    client.delete("/api/v1/stats")
    assert services.stats.db.fetchall("SELECT * FROM trace_blobs") == []
    assert services.stats.db.fetchall("SELECT * FROM call_trace_blobs") == []


def test_upstream_body_identical_to_the_client_body_is_a_reference() -> None:
    """A gateway that forwards the client's JSON unchanged stores that JSON once, not twice."""
    store = StatsStore()
    turn = store.turn("m")
    # Large enough to be worth a reference: below BLOB_MIN_BYTES a body is kept as it is.
    body = {"model": "m", "messages": [{"role": "user", "content": "x" * 40_000}]}
    turn.trace.request = body
    exchange = ClientExchange("POST", "/v1/chat/completions", {"content-type": "application/json"})
    # Serialized the way the client sent it — which is also the way httpx will serialize it upstream.
    exchange.request_body.data.extend(json.dumps(body).encode())
    exchange.request_body.complete = True
    turn.trace.exchange = exchange
    with NetworkClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))) as client:

        def generate():
            turn.trace.route = {"account": "a1", "attempt": 1}
            client.post("https://example.test/infer", json=body)
            yield {"type": "text_delta", "text": "ok"}

        list(turn.wrap(generate()))
    trace = store.call_trace(1)["trace"]
    assert json.loads(trace["client_request"]["body"]) == body
    upstream = trace["upstream"][0]["request"]
    # Only the body text is a reference; the exchange's own facts stay.
    assert upstream["method"] == "POST" and upstream["url"] == "https://example.test/infer"
    assert upstream["body"] == {"$ref": "client_request"}
    assert upstream["bytes"] == len(json.dumps(body, separators=(",", ":")).encode())
    assert upstream["encoding"] == "utf-8" and upstream["complete"] is True
    # The parsed input is a dict, not a body view, so it is kept in full: it is what the
    # reader wants to see expanded, and it compresses to almost nothing next to the raw copy.
    assert trace["request"] == body
    store.close()


def test_small_images_stay_inline(client: Any, services: Any) -> None:
    body = {"model": "fake-1", "messages": [{"role": "user", "content": _image(size=1024)}]}
    assert client.post("/v1/chat/completions", json=body).status_code == 200
    assert services.stats.db.fetchall("SELECT * FROM trace_blobs") == []
    row = client.get("/api/v1/stats/calls").json()["calls"][0]
    assert "data:image/png;base64," in client.get(f"/api/v1/stats/calls/{row['seq']}").json()["trace"]["client_request"]["body"]


def test_turn_finish_keeps_the_blobs_it_extracted(tmp_path: Any) -> None:
    """``Turn.finish`` is the path every inference call takes: its images must reach ``trace_blobs``.

    The payload is packed there and handed to ``record`` on its own; the blobs cut out of it
    travel with it, or the stored body points at images nothing kept.
    """
    db = Database(tmp_path / "turn.db")
    store = StatsStore(db=db, write_interval=3600)
    turn = store.turn("m")
    url = _image()
    turn.trace.request = {"model": "m", "input": [{"image_url": url}]}
    exchange = ClientExchange("POST", "/v1/responses", {})
    exchange.request_body.data.extend(json.dumps(turn.trace.request).encode())
    exchange.request_body.complete = True
    turn.trace.exchange = exchange
    turn.finish()
    store.flush()
    stored = db.fetchall("SELECT id FROM trace_blobs")
    assert len(stored) == 1
    trace = store.call_trace(1)["trace"]
    # The body is still the JSON the client sent, with the reference object where the URL was.
    assert json.loads(trace["client_request"]["body"])["input"][0]["image_url"]["$blob"] == stored[0]["id"]
    assert trace["request"]["input"][0]["image_url"]["$blob"] == stored[0]["id"]
    assert db.fetchone("SELECT COUNT(*) AS n FROM call_trace_blobs")["n"] == 1
    assert store.blob(stored[0]["id"]) == ("image/png", b"\x01" * (64 * 1024))
    store.close()
    db.close()


def test_retention_removes_the_blobs_nothing_references(tmp_path: Any) -> None:
    """A pruned call takes its trace, its blob references and then the blobs themselves with it."""
    db = Database(tmp_path / "gc.db")
    store = StatsStore(db=db, write_interval=3600)
    turn = store.turn("m")
    turn.trace.request = {"model": "m", "input": [{"image_url": _image(seed=b"\x02")}]}
    exchange = ClientExchange("POST", "/v1/responses", {})
    exchange.request_body.data.extend(json.dumps(turn.trace.request).encode())
    exchange.request_body.complete = True
    turn.trace.exchange = exchange
    turn.finish()
    store.flush()
    count = lambda sql: db.fetchone(sql)["n"]
    assert (
        count("SELECT COUNT(*) AS n FROM calls"),
        count("SELECT COUNT(*) AS n FROM call_traces"),
        count("SELECT COUNT(*) AS n FROM call_trace_blobs"),
        count("SELECT COUNT(*) AS n FROM trace_blobs"),
    ) == (1, 1, 1, 1)
    with db.transaction() as conn:
        conn.execute("UPDATE calls SET ts = ?", (time.time() - 100 * 86400,))
        store._prune(conn, time.time())
    assert (
        count("SELECT COUNT(*) AS n FROM calls"),
        count("SELECT COUNT(*) AS n FROM call_traces"),
        count("SELECT COUNT(*) AS n FROM call_trace_blobs"),
        count("SELECT COUNT(*) AS n FROM trace_blobs"),
    ) == (0, 0, 0, 0)
    assert store.call_trace(1) is None
    assert store.blob("0" * 32) is None
    store.close()
    db.close()


def test_auto_clean_off_keeps_every_call(tmp_path: Any) -> None:
    db = Database(tmp_path / "keep.db")
    keeping = StatsStore(db=db, auto_clean=False)
    keeping.record(model="m", ok=True, at=time.time() - 400 * 86400)
    keeping.flush()
    with db.transaction() as conn:
        keeping._prune(conn, time.time())
    assert db.fetchone("SELECT COUNT(*) AS n FROM calls")["n"] == 1
    keeping.auto_clean = True
    with db.transaction() as conn:
        keeping._prune(conn, time.time())
    assert db.fetchone("SELECT COUNT(*) AS n FROM calls")["n"] == 0
    assert keeping.call_trace(1) is None
    keeping.close()
    db.close()


def test_pruning_shrinks_the_file(tmp_path: Any) -> None:
    """Deleted rows hand their pages back to the disk: a file that only grew was the 41 GB report."""
    path = tmp_path / "shrink.db"
    db = Database(path)
    store = StatsStore(db=db, write_interval=3600)
    # Incompressible, so the stored payload really is tens of kilobytes and not 40 bytes of zlib.
    filler = bytes(random.Random(7).randrange(256) for _ in range(200_000))
    for index in range(40):
        store.record(model="m", ok=True, call_id=f"c{index}", trace_payload=filler)
    store.flush()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = path.stat().st_size
    assert before > 4_000_000
    assert int(db.fetchone("PRAGMA auto_vacuum")["auto_vacuum"]) == 1
    with db.transaction() as conn:
        conn.execute("DELETE FROM calls")
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    after = path.stat().st_size
    # FULL auto-vacuum truncates as it deletes: no free list, no VACUUM, the pages are simply gone.
    assert int(db.fetchone("PRAGMA freelist_count")["freelist_count"]) == 0
    assert after < before // 10, (before, after)
    assert db.reclaim() is False  # small and compact: nothing worth a rebuild's write lock
    store.close()
    db.close()


def test_an_old_file_without_auto_vacuum_is_rebuilt_once_at_open(tmp_path: Any) -> None:
    """Every install before this one has a file with auto_vacuum off; opening it turns it on, once."""
    path = tmp_path / "old.db"
    # A real file with real rows, then switched back to the mode every earlier release had.
    db = Database(path)
    store = StatsStore(db=db)
    store.record(model="m", ok=True, call_id="c1", trace_payload=b"\x00" * 3_000_000)
    store.close()
    db.execute("PRAGMA auto_vacuum = NONE")
    db.execute("VACUUM")
    db.close()
    old = sqlite3.connect(path)
    try:
        assert int(old.execute("PRAGMA auto_vacuum").fetchone()[0]) == 0
    finally:
        old.close()
    db = Database(path)
    try:
        assert int(db.fetchone("PRAGMA auto_vacuum")["auto_vacuum"]) == 1
        assert db.fetchone("SELECT COUNT(*) AS n FROM calls")["n"] == 1
        assert db.schema_version == len(MIGRATIONS)
    finally:
        db.close()
    # Reopening finds it already on and does not rebuild again.
    db = Database(path)
    try:
        assert int(db.fetchone("PRAGMA auto_vacuum")["auto_vacuum"]) == 1
    finally:
        db.close()
