"""Qoder's agent-chat SDK stream: envelopes, tool-call splitting, failure mapping.

Aligned with magpie's plugin (``packages/qoder/index.mjs``: ``Splitter``,
``events``, ``failure``, ``creditOf``): the SSE envelopes carry an OpenAI
chunk in ``body``; text-written tool calls (``<tool_call>`` JSON or XML,
Anthropic/Qwen bare tags, and a ``{"tool_calls": …}`` JSON object) are lifted
into tool calls; unnamed native calls are dropped (and one with nothing
given before it is a 502 the provider sends once more); usage carries
``credit``.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

CALL_OPEN = "<tool_call>"
CALL_CLOSE = "</tool_call>"
FUNC_RE = re.compile(r"<function=([^>]+)>([\s\S]*?)</function>")
PARAM_RE = re.compile(r"<parameter=([^>]+)>([\s\S]*?)</parameter>")

XML_AT = re.compile(r"<(?:antml:)?(?:function_calls>|invoke\s+name\s*=|function=)")
XML_HOLD = re.compile(r"<(?:antml:)?(?:invoke\s[^<>]{0,300}|function=[^<>]{0,300})$")
XML_STARTS = ("<invoke ", "<antml:invoke ", "<function=")
XML_MARKS = ("<function_calls>", "<antml:function_calls>", *XML_STARTS)
XML_NEXT = re.compile(r"<(?:antml:)?invoke\s+name\s*=|<function=")
XML_PARAM = re.compile(r'<(?:antml:)?parameter(?:\s+name\s*=\s*"([^"]+)"|=([^\s>]+))\s*>')
XML_CLOSES = ("</function_calls>", "</antml:function_calls>", "</invoke>", "</antml:invoke>", "</function>")
XML_LEFT = re.compile(r"^(?:\s+|</(?:antml:)?(?:function_calls|invoke|function)>)+")
JSON_AT_ALL = re.compile(r"(^|\n)[ \t]*\{\s*\"tool_calls\"\s*:")
JSON_KEY = '{"tool_calls"'

CUT_SHORT = "the model's tool call, written as text, was cut short; it is not sent on as the answer"
UNREADABLE = "the model's tool call, written as text, can't be read; it is not sent on as the answer"
NAMELESS = "the model's native tool call has no name; it is not sent on as a tool"

QUEUED = "10605"
QUOTA_CODES = frozenset({"110", "112", "113", "114", "115", "116", "117", "118", "119", "122"})
REQUEST_CODES = frozenset({"406", "416", "430", "80411", "80412", "100400", "100401", "100403"})
SENSITIVE = "406"
BUSY_WAIT = 30
UPSTREAM_FAILED = re.compile(r"\berror in upstream response\b", re.IGNORECASE)
ALLOWANCE_USED = re.compile(r"\b(?:daily allowance exhausted|billing daily count exceeded|user quota exhausted)\b", re.IGNORECASE)
PAID_CONFIRM_CODES = frozenset({"145", "146"})
PAID_HEADER = "Cosy-Paid-Confirmed"
PAID_OPTION = "continue_with_credits"
MAX_TOKENS_RANGE = re.compile(r"\brange of max_tokens should be \[\s*(\d+)\s*,\s*(\d+)\s*\]", re.IGNORECASE)
STATUS_CODES = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    406: "Not Acceptable",
    413: "Payload Too Large",
    422: "Unprocessable Entity",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


# -- tool-call parsing ----------------------------------------------------------- #
def _props_of(tools: list[dict[str, Any]], name: str) -> dict[str, Any]:
    for t in tools:
        fn: dict[str, Any] = t["function"] if isinstance(t.get("function"), dict) else t
        if fn.get("name") == name:
            params = (fn.get("parameters") or {}) if isinstance(fn.get("parameters"), dict) else {}
            props = params.get("properties")
            return props if isinstance(props, dict) else {}
    return {}


def _value_of(v: str, prop: Any) -> Any:
    if isinstance(prop, dict) and prop.get("type") == "string":
        return v
    try:
        return json.loads(v.strip())
    except ValueError:
        return v


def parse_call(v: str, tools: list[dict[str, Any]]) -> dict[str, str] | None:
    try:
        f = json.loads(v.strip())
        name = str(f.get("name") or "").strip() if isinstance(f, dict) else ""
        args = f.get("arguments") if isinstance(f, dict) else None
        if name and isinstance(args, dict):
            return {"name": name, "args": json.dumps(args, separators=(",", ":"), ensure_ascii=False)}
    except ValueError:
        pass
    m = FUNC_RE.search(v)
    if not m or not m.group(1).strip():
        return None
    name = m.group(1).strip()
    props = _props_of(tools, name)
    args: dict[str, Any] = {}
    for pm in PARAM_RE.finditer(m.group(2)):
        key = pm.group(1).strip()
        if key:
            args[key] = _value_of(pm.group(2).strip(), props.get(key))
    return {"name": name, "args": json.dumps(args, separators=(",", ":"), ensure_ascii=False)}


def _xml_args(s: str, props: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    opens = list(XML_PARAM.finditer(s))
    args: dict[str, Any] = {}
    closed = len(opens) > 0
    for k, m in enumerate(opens):
        start = m.end()
        end = opens[k + 1].start() if k + 1 < len(opens) else len(s)
        v = s[start:end]
        c = re.search(r"</(?:antml:)?parameter>", v)
        if c:
            v = v[: c.start()]
        else:
            closed = False
        key = m.group(1) or m.group(2)
        v = re.sub(r"^\r?\n|\r?\n$", "", v)
        args[key] = _value_of(v, props.get(key))
    return args, closed


def _xml_call(s: str, end: bool, tools: list[dict[str, Any]]) -> dict[str, Any]:
    w = re.match(r"^<(?:antml:)?function_calls>", s)
    if w:
        rest = re.sub(r"^\s+", "", s[w.end() :])
        if not end and (not rest or any(k.startswith(rest) for k in XML_STARTS)):
            return {"wait": True}
        s = rest
    m = re.match(r'^<(?:antml:)?invoke\s+name\s*=\s*"([^"<>]+)"\s*>', s)
    close_re = re.compile(r"</(?:antml:)?invoke\s*>")
    if not m:
        m = re.match(r"^<function=([^\s<>]+?)\s*>", s)
        close_re = re.compile(r"</function\s*>")
    if not m:
        if not end and (any(k.startswith(s) for k in XML_STARTS) or re.match(r"^<(?:antml:)?(?:invoke\s|function=)[^<>]{0,300}$", s)):
            return {"wait": True}
        return {"text": True}
    name = m.group(1).strip()
    if not any((t["function"] if isinstance(t.get("function"), dict) else t).get("name") == name for t in tools):
        return {"text": True}
    body = s[m.end() :]
    c = close_re.search(body)
    n = XML_NEXT.search(body)
    stop = c.start() if c else -1
    if n and (stop < 0 or n.start() < stop):
        stop = n.start()
    if stop < 0:
        if not end:
            return {"wait": True}
        stop = len(body)
    whole = bool(c) and c.start() == stop
    args, closed = _xml_args(body[:stop], _props_of(tools, name))
    if not whole and not closed:
        if not re.search(r"<(?:antml:)?parameter\b", body[:stop]):
            return {"text": True}
        return {"error": CUT_SHORT}
    return {
        "call": {"name": name, "args": json.dumps(args, separators=(",", ":"), ensure_ascii=False)},
        "rest": body[stop + len(c.group(0)) :] if whole else body[stop:],
    }


def quoted(text: str) -> bool:
    if text.count("```") % 2:
        return True
    line = text[text.rfind("\n") + 1 :].replace("```", "")
    return line.count("`") % 2 == 1


def _callish(v: str) -> bool:
    return v.lstrip().startswith("{") or "<function=" in v


def _json_hold(comb: str, start: bool) -> int:
    n = comb.rfind("\n")
    if n < 0 and not start:
        return 0
    line = comb[n + 1 :]
    s = re.sub(r"\s+", "", line)
    if not JSON_KEY.startswith(s):
        return 0
    return len(line)


def _json_end(v: str) -> int:
    depth = 0
    in_str = False
    k = 0
    while k < len(v):
        c = v[k]
        if in_str:
            if c == "\\":
                k += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                return k + 1
        k += 1
    return -1


def _json_calls(v: str) -> list[dict[str, str]] | None | bool:
    try:
        f = json.loads(v)
    except ValueError:
        return False
    lst = f.get("tool_calls") if isinstance(f, dict) else None
    if not isinstance(lst, list) or not lst:
        return None
    calls: list[dict[str, str]] = []
    for e in lst:
        fn = e.get("function") if isinstance(e, dict) and isinstance(e.get("function"), dict) else e
        if not isinstance(fn, dict):
            return False
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                return False
        name = str(fn.get("name") or "").strip()
        if not name or not isinstance(args, dict):
            return False
        calls.append({"name": name, "args": json.dumps(args, separators=(",", ":"), ensure_ascii=False)})
    return calls


class Splitter:
    """Lift text-written tool calls out of a content stream (plugin's
    ``Splitter``). ``feed``/``flush`` return dicts: ``{"text": ...}``,
    ``{"call": {"name", "args"}}`` or ``{"error": ...}``."""

    def __init__(self, tools: list[dict[str, Any]] | None = None) -> None:
        self.tools = [t for t in (tools or []) if ((t.get("function") if isinstance(t.get("function"), dict) else t) or {}).get("name")]
        self.text_buf = ""
        self.call_buf = ""
        self.in_call = False
        self.saw_tool = False
        self.after = False
        self.sent = ""
        self.json_buf: str | None = None

    def text(self, out: list[dict[str, Any]], t: str) -> None:
        self.sent += t
        out.append({"text": t})

    def bare(self, out: list[dict[str, Any]], comb: str, x: int, end: bool) -> str | bool | None:
        head = comb[:x]
        at = comb[x:]
        opener_match = re.match(r"^<[^<>]*>?", at)
        opener = opener_match.group(0) if opener_match else ""
        if quoted(self.sent + head):
            self.text(out, head + opener)
            return at[len(opener) :]
        b = _xml_call(at, end, self.tools)
        if b.get("wait"):
            if head:
                self.text(out, head)
            self.text_buf = at
            return None
        if b.get("text"):
            self.text(out, head + opener)
            return at[len(opener) :]
        if head:
            self.text(out, head)
        if b.get("error"):
            out.append({"error": b["error"]})
            return False
        self.saw_tool = True
        out.append({"call": b["call"]})
        self.after = True
        return b["rest"]

    def left(self, comb: str, end: bool) -> str | None:
        rest = XML_LEFT.sub("", comb)
        if not end and (not rest or any(cl.startswith(rest) and len(cl) > len(rest) for cl in XML_CLOSES)):
            return None
        self.after = False
        return rest

    def json_step(self, out: list[dict[str, Any]], end: bool) -> str | bool | None:
        v = self.json_buf or ""
        e = _json_end(v)
        if e < 0:
            if not end:
                return None
            self.json_buf = None
            out.append({"error": CUT_SHORT})
            return False
        self.json_buf = None
        calls = _json_calls(v[:e])
        if calls is False:
            out.append({"error": UNREADABLE})
            return False
        if not calls or calls is True:
            self.text(out, v[:e])
            return v[e:]
        self.saw_tool = True
        for c in calls:
            out.append({"call": c})
        return re.sub(r"^\s+", "", v[e:])

    def feed(self, input_text: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        while input_text:
            if self.json_buf is not None:
                self.json_buf += input_text
                nxt = self.json_step(out, False)
                if nxt is False:
                    return out
                if nxt is None:
                    break
                input_text = nxt if isinstance(nxt, str) else ""
                continue
            if not self.in_call:
                comb = self.text_buf + input_text
                self.text_buf = ""
                if self.after:
                    rest = self.left(comb, False)
                    if rest is None:
                        self.text_buf = comb
                        break
                    comb = rest
                    if not comb:
                        break
                i = comb.find(CALL_OPEN)
                xm = XML_AT.search(comb) if self.tools else None
                x = xm.start() if xm else -1
                start = not self.sent or self.sent.endswith("\n")
                k = -1
                for jm in JSON_AT_ALL.finditer(comb):
                    at = jm.start() + len(jm.group(1))
                    if (bool(jm.group(1)) or start) and not quoted(self.sent + comb[:at]):
                        k = at
                        break
                if k >= 0 and (i < 0 or k < i) and (x < 0 or k < x):
                    if k > 0:
                        self.text(out, comb[:k])
                    self.json_buf = re.sub(r"^[ \t]+", "", comb[k:])
                    input_text = ""
                    nxt = self.json_step(out, False)
                    if nxt is False:
                        return out
                    if nxt is None:
                        break
                    input_text = nxt if isinstance(nxt, str) else ""
                    continue
                if x >= 0 and (i < 0 or x < i):
                    nxt = self.bare(out, comb, x, False)
                    if nxt is False:
                        return out
                    if nxt is None:
                        break
                    input_text = nxt if isinstance(nxt, str) else ""
                    continue
                if i < 0:
                    keep = 0
                    marks = (CALL_OPEN, *XML_MARKS) if self.tools else (CALL_OPEN,)
                    for mark in marks:
                        for n in range(min(len(mark) - 1, len(comb)), keep, -1):
                            if comb.endswith(mark[:n]):
                                keep = n
                                break
                    hm = XML_HOLD.search(comb) if self.tools else None
                    if hm:
                        keep = max(keep, len(comb) - hm.start())
                    keep = max(keep, _json_hold(comb, not self.sent or self.sent.endswith("\n")))
                    if keep < len(comb):
                        self.text(out, comb[: len(comb) - keep])
                    self.text_buf = comb[len(comb) - keep :]
                    break
                if i > 0:
                    self.text(out, comb[:i])
                input_text = comb[i + len(CALL_OPEN) :]
                self.in_call = True
                continue
            comb = self.call_buf + input_text
            self.call_buf = ""
            j = comb.find(CALL_CLOSE)
            if j < 0:
                self.call_buf = comb
                break
            body = comb[:j]
            c = parse_call(body, self.tools)
            if c:
                self.saw_tool = True
                out.append({"call": c})
            elif _callish(body) and not quoted(self.sent):
                self.in_call = False
                out.append({"error": UNREADABLE})
                return out
            else:
                self.text(out, CALL_OPEN + body + CALL_CLOSE)
            input_text = comb[j + len(CALL_CLOSE) :]
            self.in_call = False
        return out

    def flush(self) -> list[dict[str, Any]]:
        if self.json_buf is not None:
            out: list[dict[str, Any]] = []
            nxt = self.json_step(out, True)
            if isinstance(nxt, str) and nxt:
                self.text(out, nxt)
            return out
        if self.in_call:
            body = self.call_buf
            self.in_call = False
            self.call_buf = ""
            if _callish(body) and not quoted(self.sent):
                c = parse_call(body, self.tools)
                if not c:
                    return [{"error": CUT_SHORT}]
                self.saw_tool = True
                return [{"call": c}]
            t = CALL_OPEN + body
            self.sent += t
            return [{"text": t}]
        if self.text_buf:
            t = self.text_buf
            self.text_buf = ""
            if self.after:
                left = self.left(t, True)
                t = left or ""
            out = []
            while t:
                xm = XML_AT.search(t) if self.tools else None
                if not xm:
                    self.text(out, t)
                    break
                nxt = self.bare(out, t, xm.start(), True)
                if nxt is False:
                    break
                t = nxt if isinstance(nxt, str) else ""
                if self.after:
                    left = self.left(t, True)
                    t = left or ""
            return out
        return []


# -- failures ------------------------------------------------------------------- #
@dataclass
class QoderFailure:
    status: int
    message: str
    code: str = ""
    sign_in: str = ""
    retry_after: int = 0
    queue: dict[str, Any] | None = None
    type: str = "qoder_error"
    lapsed: bool = False
    paid_confirm: str = ""
    nameless: bool = False
    max_tokens: int = 0

    def as_error(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "message": self.message,
            "code": self.code or str(self.status),
            "type": self.type,
            "sign_in": self.sign_in,
            "retry_after": self.retry_after,
            "queue": self.queue,
            "lapsed": self.lapsed,
            "paid_confirm": self.paid_confirm,
            "nameless": self.nameless,
            "max_tokens": self.max_tokens,
        }


def _unwrap_queue(msg: str, outer_code: str) -> tuple[str, str, dict[str, Any] | None]:
    """Unwrap a message-embedded 10605 queue body when the outer code is
    empty/401/403; returns (code, message, queue)."""
    queue = None
    try:
        inner = json.loads(msg.strip())
    except ValueError:
        return outer_code, msg, None
    if isinstance(inner, dict):
        if outer_code in ("", "401", "403") and isinstance(inner.get("message"), str):
            try:
                nested = json.loads(inner["message"].strip())
                if isinstance(nested, dict) and str(nested.get("code")) == QUEUED:
                    inner = nested
            except ValueError:
                pass
        code = str(inner.get("code")) if inner.get("code") is not None else ""
        text = str(inner.get("message")) if inner.get("message") else msg
        if isinstance(inner.get("queue"), dict):
            queue = inner["queue"]
        elif text.strip().startswith("{"):
            try:
                q = json.loads(text.strip())
                if isinstance(q, dict) and any(k in q for k in ("isQueued", "serviceAvailable", "retryAfterSeconds")):
                    queue = q
            except ValueError:
                pass
        return code, text, queue
    return outer_code, msg, None


def failure(status: int, text: str) -> QoderFailure:
    """Map a Qoder failure to a status and message (plugin's ``failure``)."""
    if status < 400 or status > 599:
        status = 502
    msg = str(text or "").strip()
    code = ""
    queue: dict[str, Any] | None = None
    try:
        j = json.loads(msg)
        if not isinstance(j, dict):
            j = None
    except ValueError:
        j = None
    if isinstance(j, dict):
        code, msg, queue = _unwrap_queue(msg, str(j.get("code")) if j.get("code") is not None else "")
        if code == "101400" and j.get("upstream_code") == "insufficient_quota":
            data = re.search(r"^data: *(.+)$", msg, re.MULTILINE)
            if data:
                try:
                    msg = json.loads(data.group(1)).get("error", {}).get("message") or msg
                except ValueError:
                    pass
            return QoderFailure(429, f"usage limit reached: {msg} (Qoder {code}: {j.get('upstream_code')})", code=str(j.get("upstream_code")), sign_in="")
        details = j.get("details")
        if isinstance(details, str):
            try:
                details = json.loads(details.strip())
            except ValueError:
                details = None
        if isinstance(details, dict) and isinstance(details.get("error"), dict) and details["error"].get("message"):
            msg = f"{msg}: {details['error']['message']}"
    msg = msg or STATUS_CODES.get(status, f"HTTP {status}")
    if code == QUEUED or queue is not None and (queue.get("isQueued") is True or queue.get("serviceAvailable") is False):
        q: dict[str, Any] = queue if isinstance(queue, dict) else {}
        ra_raw = q.get("retryAfterSeconds")
        wait = int(float(ra_raw)) if isinstance(ra_raw, (int, float)) and not isinstance(ra_raw, bool) else 0
        wait = wait if wait > 0 else BUSY_WAIT
        model = f" for {q.get('modelKey')}" if q.get("modelKey") else ""
        qc_raw = q.get("queueCount")
        count = int(qc_raw) if isinstance(qc_raw, (int, float)) and not isinstance(qc_raw, bool) else 0
        ahead = f", {count - 1} ahead" if count > 1 else ""
        tier = f" (this plan's queue: {q.get('queueType')}{ahead})" if q.get("queueType") else (f" ({ahead[2:]})" if ahead else "")
        what = "queued the request" if q.get("isQueued") is True else "is busy"
        return QoderFailure(503, f"Qoder {what}{model}{tier}; try again in {wait}s", retry_after=wait, sign_in="", queue=q, code=QUEUED, type="qoder_queue")
    if code in QUOTA_CODES:
        return QoderFailure(429, "usage limit reached: " + msg, sign_in="", code=code)
    if code in PAID_CONFIRM_CODES:
        return QoderFailure(429, "usage limit reached: " + msg, sign_in="", paid_confirm=code, code=code)
    if code == SENSITIVE or (status == 406 and not code.isdigit()):
        return QoderFailure(
            400,
            f"{msg} — Qoder's content safety check refused this conversation (406); sent again with the same history it is refused again, so start a new conversation",
            sign_in="",
            type="content_filter",
            code="406",
        )
    if code in REQUEST_CODES:
        return QoderFailure(400, f"Qoder refused the request ({code}): {msg}", sign_in="", code=code)
    rng = MAX_TOKENS_RANGE.search(msg)
    if rng:
        return QoderFailure(400, f"Qoder refused the request's max_tokens: {msg}", sign_in="", max_tokens=int(rng.group(2)), code=code)
    if UPSTREAM_FAILED.search(msg):
        return QoderFailure(502, msg, sign_in="", code=code)
    if status in (401, 403):
        if code != "105" and ALLOWANCE_USED.search(msg):
            return QoderFailure(429, f"usage limit reached: {msg} (Qoder said {status}; the plugin never confirms paying with credits for you)", sign_in="", code=code)
        said = f" (Qoder said {status}: {msg[:300]})" if msg and msg != STATUS_CODES.get(status) else ""
        return QoderFailure(401, "the sign-in lapsed — sign in again" + said, lapsed=True, sign_in="", code=code)
    if status == 429 or "quota" in msg.lower():
        return QoderFailure(429, f"usage limit reached: {msg} (Qoder replied HTTP {status}{', code ' + code if code else ''})", sign_in="", code=code)
    return QoderFailure(status, msg, code=code)


def credit_of(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
        return float(v)
    return None


def map_usage(raw: dict[str, Any]) -> dict[str, Any]:
    credit = raw.get("credits")
    usage: dict[str, Any] = {
        "prompt_tokens": int(raw.get("prompt_tokens") or 0),
        "completion_tokens": int(raw.get("completion_tokens") or 0),
        "total_tokens": int(raw.get("prompt_tokens") or 0) + int(raw.get("completion_tokens") or 0),
    }
    ptd = raw.get("prompt_tokens_details")
    if isinstance(ptd, dict) and ptd.get("cached_tokens"):
        usage["prompt_tokens_details"] = {"cached_tokens": ptd["cached_tokens"]}
    ctd = raw.get("completion_tokens_details")
    if isinstance(ctd, dict) and ctd.get("reasoning_tokens"):
        usage["completion_tokens_details"] = {"reasoning_tokens": ctd["reasoning_tokens"]}
    if credit is not None:
        usage["credit"] = credit
    return usage


def _line_envelope(line: str) -> dict[str, Any] | None:
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if payload == "[DONE]":
        return {"done": True}
    try:
        env = json.loads(payload)
    except ValueError:
        return None
    return env if isinstance(env, dict) else None


def iter_events(lines, tools: list[dict[str, Any]] | None = None) -> Iterator[dict[str, Any]]:
    """Turn Qoder's SSE lines into events: ``text``, ``reasoning``, ``tool``
    (start), ``args`` (delta), ``stop``, ``error``."""
    splitter = Splitter(tools)
    index = -1
    native: dict[int, dict[str, Any]] = {}
    begun: list[dict[str, Any]] = []
    usage: dict[str, Any] | None = None
    fr = ""
    said = False

    def piece(f: dict[str, Any]) -> dict[str, Any]:
        nonlocal index
        if "call" in f:
            index += 1
            return {"tool": {"index": index, "id": "call_" + __import__("uuid").uuid4().hex, "name": f["call"]["name"], "args": f["call"]["args"]}}
        if "error" in f:
            return {"error": failure(502, f["error"])}
        return {"text": f.get("text", "")}

    for raw in lines:
        line = raw.strip() if isinstance(raw, str) else str(raw).strip()
        env = _line_envelope(line)
        if env is None:
            continue
        if env.get("done"):
            break
        body_val = env.get("body")
        inner: str = body_val if isinstance(body_val, str) else ""
        if env.get("statusCodeValue") is not None and env.get("statusCodeValue") != 200:
            yield {"error": failure(int(env["statusCodeValue"]), inner or json.dumps(env, ensure_ascii=False))}
            return
        if inner.strip() == "[DONE]":
            break
        try:
            chunk = json.loads(inner.strip()) if inner.strip() else None
        except ValueError:
            continue
        if not isinstance(chunk, dict):
            continue
        if not isinstance(chunk.get("choices"), list) and (chunk.get("error") or (chunk.get("code") is not None and chunk.get("message"))):
            yield {"error": failure(502, inner)}
            return
        choices = chunk.get("choices") or []
        choice: dict[str, Any] = choices[0] if choices and isinstance(choices[0], dict) else {}
        delta: dict[str, Any] = choice["delta"] if isinstance(choice.get("delta"), dict) else {}
        if delta.get("reasoning_content"):
            said = True
            yield {"reasoning": str(delta["reasoning_content"])}
        content = delta.get("content")
        if isinstance(content, str):
            for f in splitter.feed(content):
                if not any(k in f for k in ("call", "error", "text")):
                    continue
                e = piece(f)
                yield e
                if "error" in e:
                    return
                said = True
        for tc in delta.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            idx = int(tc.get("index") or 0)
            fn: dict[str, Any] = tc["function"] if isinstance(tc.get("function"), dict) else {}
            name = str(fn["name"]).strip() if isinstance(fn.get("name"), str) else ""
            args = fn["arguments"] if isinstance(fn.get("arguments"), str) else ""
            tc_id = str(tc.get("id") or "")
            if not tc_id and not name and not args:
                continue
            call: dict[str, Any] | None = native.get(idx)
            if call is None or (tc_id and call["id"] and tc_id != call["id"]):
                call = {"id": "", "args": "", "index": None}
                native[idx] = call
                begun.append(call)
            if tc_id:
                call["id"] = tc_id
            if call["index"] is None:
                call["args"] = str(call["args"]) + args
                if not name:
                    continue
                for f in splitter.flush():
                    if not any(k in f for k in ("call", "error", "text")):
                        continue
                    e = piece(f)
                    yield e
                    if "error" in e:
                        return
                splitter.saw_tool = said = True
                index += 1
                call["index"] = index
                yield {"tool": {"index": index, "id": call["id"] or "call_" + __import__("uuid").uuid4().hex, "name": name, "args": call["args"]}}
            elif args:
                yield {"args": {"index": call["index"], "text": args}}
        fr = (choice.get("finish_reason") or fr) if isinstance(choice.get("finish_reason"), str) else fr
        u = chunk.get("usage")
        if isinstance(u, dict):
            credit = credit_of(u.get("credits"))
            if credit is None and usage is not None:
                credit = usage.get("credit")
            mapped = map_usage(u)
            if credit is not None:
                mapped["credit"] = credit
            usage = mapped
    for f in splitter.flush():
        if not any(k in f for k in ("call", "error", "text")):
            continue
        e = piece(f)
        yield e
        if "error" in e:
            return
        said = True
    nameless = [c for c in begun if c["index"] is None]
    if nameless and not said:
        yield {"error": QoderFailure(502, NAMELESS, nameless=True)}
        return
    if nameless:
        logger.warning("qoder: dropped %d native tool call%s the model never named", len(nameless), "s" if len(nameless) > 1 else "")
    yield {"stop": "tool_calls" if splitter.saw_tool else ("length" if fr == "length" else "stop"), "usage": usage}
