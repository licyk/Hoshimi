"""Per-call payload capture, scoped to iterator operations rather than worker threads.

Two things keep a trace small enough to keep for every call of a long agent
session, where one request can carry tens of megabytes of context:

- A body is stored once. The gateway sees the same request three times — as
  the client's raw HTTP body, as the parsed model input, and as the body it
  forwards upstream — and a trace used to keep all three in full. Now a body
  that is byte-identical to one already in this trace is replaced by a
  reference to it (``{"$ref": "request"}``), and a body that is merely the
  same JSON is referenced too with its own ``bytes``/``encoding`` kept.
- Large inline media is stored by content. Images inlined as ``data:`` URLs
  are cut out of every body into ``trace_blobs`` (one row per distinct
  content, shared by every call that carries the same image) and replaced by
  ``{"$blob": "<id>", ...}``. The same image re-sent on each turn of a
  session, which is what an agent does, is stored once for the whole session.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import zlib
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)
current_trace: ContextVar[CallTrace | None] = ContextVar("call_trace", default=None)
current_exchange: ContextVar[ClientExchange | None] = ContextVar("call_exchange", default=None)
_SECRET = re.compile(r"authorization|cookie|api[-_]?key|token|secret|password|credential|signature|^key$|^dpop$", re.IGNORECASE)
_DATA_URL = re.compile(r'("?)data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)("?)')
BLOB_MIN_BYTES = 16 * 1024
"""Inline images smaller than this stay inline: a reference row costs more than the bytes."""
BLOB_TAG = "$blob"
REF_TAG = "$ref"


def safe_headers(headers: Any) -> dict[str, str]:
    return {key: "***" if _SECRET.search(key) else value for key, value in dict(headers).items()}


def safe_url(url: str) -> str:
    parts = urlsplit(url)
    host = parts.netloc.rsplit("@", 1)[-1]
    query = urlencode([(key, "***" if _SECRET.search(key) else value) for key, value in parse_qsl(parts.query, keep_blank_values=True)])
    return urlunsplit((parts.scheme, host, parts.path, query, ""))


def json_value(value: Any) -> Any:
    """Snapshot mutable chunks; retain binary protocol data explicitly as base64."""
    if isinstance(value, bytes):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if isinstance(value, dict):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    return value


@dataclass
class TraceBlobs:
    """The inline media cut out of one trace, by content id, and where it was referenced."""

    blobs: dict[str, tuple[str, bytes]] = field(default_factory=dict)
    referenced: set[str] = field(default_factory=set)

    def add(self, mime: str, data: bytes) -> str:
        blob_id = hashlib.sha256(mime.encode("ascii") + b"\0" + data).hexdigest()[:32]
        self.blobs.setdefault(blob_id, (mime, data))
        self.referenced.add(blob_id)
        return blob_id


def extract_blobs(text: str, sink: TraceBlobs) -> tuple[str, bool]:
    """Replace every large ``data:`` image in ``text`` with a reference; also says whether any was.

    ``text`` is a body as sent, so the replacement has to keep it what it was: a JSON body
    stays JSON (a quoted URL value becomes the reference object, quotes included), and
    anything else (SSE, a form) has the reference written where the bare URL stood.
    """
    if "base64," not in text:
        return text, False
    changed = False

    def replace(match: re.Match[str]) -> str:
        nonlocal changed
        quote, mime = match.group(1), match.group(2).lower()
        closing = match.group(4)
        try:
            data = base64.b64decode(re.sub(r"\s+", "", match.group(3)), validate=True)
        except (ValueError, TypeError):
            return match.group(0)
        if len(data) < BLOB_MIN_BYTES:
            return match.group(0)
        if quote != closing:
            # One quote but not the other is not a JSON string value; the URL stays as it is
            # rather than leaving the body unparseable.
            return match.group(0)
        changed = True
        blob_id = sink.add(mime, data)
        # Both quotes: the object takes the quoted string's place and the body is still the JSON
        # it was. No quotes (SSE, a form field, a header): the reference stands where the URL stood.
        return json.dumps({"$blob": blob_id, "mime": mime, "size": len(data)}, ensure_ascii=False)

    return _DATA_URL.sub(replace, text), changed


def _is_body_view(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("body"), str) and "encoding" in value and "complete" in value


def _body_key(body: str) -> str:
    """What makes two bodies the same body: their JSON with keys sorted and no whitespace.

    A gateway serializes the client's JSON again on the way upstream, and the two texts
    differ in nothing but separators. Keying on the text would keep both; keying on the
    canonical form keeps one, and the first copy is still stored exactly as it was sent.
    A body that is not JSON (SSE, a form, binary as base64) is keyed on its text.
    """
    try:
        return "json:" + json.dumps(json.loads(body), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (ValueError, TypeError):
        return "text:" + body


def _media_to_blob(value: Any, sink: TraceBlobs) -> Any:
    """Cut inline images out of a parsed JSON tree (``trace.request``, normalized chunks).

    Only a string that *is* a data URL is replaced — by the reference object, in place,
    so a reader sees ``{"$blob": ...}`` where the URL was. A string that merely contains
    one (prose, a tool argument) is left alone: it is not an image field.
    """
    if isinstance(value, str):
        if value.startswith("data:") and ";base64," in value:
            replaced, changed = extract_blobs(value, sink)
            if changed:
                return json.loads(replaced)
        return value
    if isinstance(value, dict):
        return {key: _media_to_blob(item, sink) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_media_to_blob(item, sink) for item in value]
    return value


def dedupe_trace(trace: dict[str, Any], sink: TraceBlobs) -> dict[str, Any]:
    """Store each distinct body once and each distinct image once, across the whole trace."""
    seen: dict[str, str] = {}

    def walk(value: Any, path: str) -> Any:
        if isinstance(value, dict):
            if _is_body_view(value):
                body, _ = extract_blobs(value["body"], sink)
                if len(body) >= BLOB_MIN_BYTES:
                    key = _body_key(body)
                    first = seen.get(key)
                    if first is not None:
                        # Only the body text is replaced; method, url, headers and the body's
                        # own facts (bytes, encoding, complete) stay, so a reader still sees
                        # this exchange as it happened and follows one pointer for the text.
                        return {**value, "body": {"$ref": first}}
                    seen[key] = path
                return {**value, "body": body}
            return {k: walk(v, f"{path}.{k}" if path else k) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(item, f"{path}[{index}]") for index, item in enumerate(value)]
        if isinstance(value, str):
            return _media_to_blob(value, sink)
        return value

    return walk(trace, "")


class BodyCapture:
    def __init__(self) -> None:
        self.data = bytearray()
        self.complete = False
        self.decoded = False

    def view(self, headers: dict[str, str] | None = None) -> dict[str, Any]:
        raw = bytes(self.data)
        try:
            # HTTPX decodes compression here; transport capture itself never consumes ahead.
            decoded = httpx.Response(200, headers=headers, content=raw).content if headers and not self.decoded else raw
            text = decoded.decode("utf-8")
            encoding = "utf-8"
        except (UnicodeError, httpx.DecodingError):
            text, encoding = base64.b64encode(raw).decode("ascii"), "base64"
        return {"body": text, "encoding": encoding, "complete": self.complete, "bytes": len(raw)}


class ClientExchange:
    def __init__(self, method: str, url: str, headers: dict[str, str]):
        self.request = {"method": method, "url": safe_url(url), "headers": safe_headers(headers)}
        self.secrets = secret_values(headers, url)
        self.request_body = BodyCapture()
        self.response: dict[str, Any] = {}
        self.response_body = BodyCapture()
        self.finished = False
        self.traces: list[CallTrace] = []


class CallTrace:
    def __init__(self, call_id: str, save: Callable[[str, bytes, TraceBlobs | None], None]):
        self.id, self.save = call_id, save
        self.exchange = current_exchange.get()
        if self.exchange is not None:
            self.exchange.traces.append(self)
        self.request: Any = None
        self.chunks: list[Any] = []
        self.complete = False
        self.upstream: list[dict[str, Any]] = []
        self.route: dict[str, Any] = {}
        self.secrets: set[str] = set(self.exchange.secrets) if self.exchange else set()
        # Filled by pack(): the inline media cut out of this trace, handed to the store with it.
        self.blobs = TraceBlobs()

    def view(self) -> dict[str, Any]:
        exchange = self.exchange
        result = {
            "request": json_value(self.request),
            "response": {"chunks": self.chunks, "complete": self.complete},
            "client_request": {**exchange.request, **exchange.request_body.view()} if exchange else None,
            "client_response": {**exchange.response, **exchange.response_body.view(), "finished": exchange.finished} if exchange else None,
            "upstream": [{key: (value.view(row.get("response", {}).get("headers")) if key == "response_body" else value)
                          for key, value in row.items()} for row in self.upstream],
        }
        return redact(result, self.secrets)

    def pack(self) -> bytes | None:
        try:
            return zlib.compress(json.dumps(dedupe_trace(self.view(), self.blobs), ensure_ascii=False).encode("utf-8"))
        except Exception:
            # Observability must never replace the model's answer with a storage error.
            logger.warning("Could not encode call payloads", exc_info=True)
            return None

    def persist(self) -> None:
        data = self.pack()
        if data is not None:
            try:
                self.save(self.id, data, self.blobs)
            except Exception:
                logger.warning("Could not save call payloads", exc_info=True)


class CapturedStream(httpx.SyncByteStream):
    def __init__(self, stream: httpx.SyncByteStream, body: BodyCapture):
        self.stream, self.body = stream, body

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.stream:
            self.body.data.extend(chunk)
            yield chunk
        self.body.complete = True

    def close(self) -> None:
        self.stream.close()


class TraceTransport(httpx.BaseTransport):
    """Capture each HTTP attempt, including redirects and failed attempts, without buffering delivery."""

    def __init__(self, transport: httpx.BaseTransport, provider: str):
        self.transport, self.provider = transport, provider

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        trace = current_trace.get()
        if trace is None or request.extensions.get("hoshimi_operation") not in ("inference", "request"):
            return self.transport.handle_request(request)
        body = BodyCapture()
        trace.secrets.update(secret_values(request.headers, str(request.url)))
        try:
            body.data.extend(request.content)
            body.complete = True
        except httpx.RequestNotRead:
            # Unusual streaming uploads are captured only as the transport reads them.
            assert isinstance(request.stream, httpx.SyncByteStream)
            request.stream = CapturedStream(request.stream, body)
        row: dict[str, Any] = {
            "provider": self.provider, **trace.route,
            "request": {"method": request.method, "url": safe_url(str(request.url)), "headers": safe_headers(request.headers)},
            "response_body": BodyCapture(),
        }
        trace.upstream.append(row)
        try:
            response = self.transport.handle_request(request)
            row["response"] = {"status": response.status_code, "headers": safe_headers(response.headers)}
            trace.secrets.update(secret_values(response.headers, ""))
            assert isinstance(response.stream, httpx.SyncByteStream)
            if response.is_stream_consumed:
                row["response_body"].data.extend(response.content)
                row["response_body"].complete = True
                # Already decoded by HTTPX (notably mock/embedded transports).
                row["response_body"].decoded = True
            else:
                response.stream = CapturedStream(response.stream, row["response_body"])
            return response
        except Exception as exc:
            row["error"] = type(exc).__name__
            raise
        finally:
            row["request"].update(body.view())

    def close(self) -> None:
        self.transport.close()


def secret_values(headers: Any, url: str) -> set[str]:
    values = [value for key, value in dict(headers).items() if _SECRET.search(key)]
    values.extend(value for key, value in parse_qsl(urlsplit(url).query) if _SECRET.search(key))
    result = set(values)
    for value in values:
        if value.lower().startswith(("bearer ", "basic ")):
            result.add(value.split(" ", 1)[1])
        if "=" in value:
            result.update(part.strip().split("=", 1)[1] for part in value.split(";") if "=" in part)
    return {value for value in result if len(value) >= 4}


def redact(value: Any, secrets: set[str]) -> Any:
    """Mask known transport credentials even if an upstream echoes one in its error body."""
    if isinstance(value, str):
        for secret in sorted(secrets, key=len, reverse=True):
            value = value.replace(secret, "***")
        return value
    if isinstance(value, dict):
        return {key: redact(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    return value
