"""The agent-chat request: OpenAI chat body -> Qoder's ``agent_chat_generation``.

Aligned with magpie's plugin (``packages/qoder/index.mjs``: ``effortFor``,
``qoderMessages``, ``windowFor``, ``cacheMarked``, ``sessionOf``, ``taskOf``,
``typedUnions``, ``modelConfig``, ``formatted``/``formatLine``, ``qoderBody``).
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from hoshimi.core.qoder.catalog import MAX_OUTPUT_TOKENS, ModelEntry
from hoshimi.core.qoder.region import QODER_COSY_VERSION, QoderSite

QODER_SYS = "You are a Qoder agent. Use the instructions below and the tools available to you to assist the user."

OFF_RUNGS = frozenset({"none"})
EFFORT_RANK = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")

CLAUDE_CODE_LINE = re.compile(r"You\s+are\s+Claude\s+Code,\s+Anthropic's\s+official\s+CLI\s+for\s+Claude(?:,\s+running\s+within\s+the\s+Claude\s+Agent\s+SDK)?\.")
AGENT_SDK_LINE = "You are a Claude agent, built on Anthropic's Claude Agent SDK."
HARNESS_OPENER = re.compile(
    r"(\bYou are (?:an?|the)\s[^\n.,]{0,60}?\b(?:agent|assistant))\s+(powered by|running on|running in|built on|based on)\b",
    re.IGNORECASE,
)
KIMI_CODE_OPENER = re.compile(r"(^|\n)([ \t]*)You\s+are\s+Kimi(?:\s+Code)?\b", re.IGNORECASE)
AGENT_NAMED = re.compile(
    r"\bYou are ((?!Qoder\b|Lingma\b|QwenWork\b)[A-Z][\w.+-]*(?:[ \t][A-Z][\w.+-]*){0,2}),[ \t]*(?=(?:an?|the|based|built|powered|running|made|created|developed|trained)\b)"
)

UNCACHED = frozenset({"thinking", "redacted_thinking", "tool_use", "tool_result"})
FORMAT_TOOL = "StructuredOutput"
SMALL_BUDGET = 1024

TASK_MAX = 512
TASK_IDLE_MS = 2 * 60 * 60 * 1000


def as_agent_sdk(text: str) -> str:
    return CLAUDE_CODE_LINE.sub(AGENT_SDK_LINE, text)


def harness_comma(text: str) -> str:
    return HARNESS_OPENER.sub(lambda m: f"{m.group(1)}, {m.group(2)}", text)


def neutral_kimi(text: str) -> str:
    return KIMI_CODE_OPENER.sub(lambda m: f"{m.group(1)}{m.group(2)}You are a coding agent", text)


def name_alone(text: str) -> str:
    return AGENT_NAMED.sub(lambda m: f"You are {m.group(1)}. You are ", text)


def clean_system(text: str) -> str:
    return name_alone(harness_comma(as_agent_sdk(neutral_kimi(text))))


# -- content helpers ------------------------------------------------------------ #
def image_block(part: Any) -> dict[str, Any] | None:
    if not isinstance(part, dict):
        return None
    image_url = part.get("image_url")
    url = image_url if isinstance(image_url, str) else (image_url.get("url") if isinstance(image_url, dict) else None)
    return {"type": "image_url", "image_url": {"url": url}} if url else None


def blocks_of(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    out: list[dict[str, Any]] = []
    for p in content or []:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "text" and p.get("text") is not None:
            out.append({"type": "text", "text": str(p["text"])})
        elif p.get("type") == "image_url":
            b = image_block(p)
            if b:
                out.append(b)
    return out


def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(b["text"] for b in blocks_of(content) if b.get("type") == "text")


def reasoning_of(message: dict[str, Any]) -> str:
    text = ""
    for k in ("reasoning_content", "reasoning"):
        if not text and isinstance(message.get(k), str):
            text = message[k]
    details = message.get("reasoning_details")
    if not text and isinstance(details, list):
        text = "".join(
            (d.get("text") if isinstance(d.get("text"), str) else (d.get("summary") if isinstance(d.get("summary"), str) else "")) for d in details if isinstance(d, dict)
        )
    return text if text.strip() else ""


def _call_id(index: int, k: int, call: dict[str, Any]) -> str:
    args = (call.get("function") or {}).get("arguments")
    said = args if isinstance(args, str) else json.dumps(args if args is not None else {}, separators=(",", ":"))
    name = (call.get("function") or {}).get("name") or ""
    digest = hashlib.sha256(f"{index}\0{k}\0{name}\0{said}".encode()).hexdigest()
    return "call_" + digest[:32]


def kimi_model(entry: ModelEntry | None, model_key: str) -> bool:
    key = model_key or ""
    display = (entry.config.get("display_name") if entry and entry.config else "") or (entry.name if entry else "")
    return bool(re.match(r"^kmodel", key, re.IGNORECASE)) or "kimi" in (key + " " + str(display)).lower()


@dataclass
class _Turn:
    open: list[str]
    kept: set[str]


def qoder_messages(messages: list[Any], *, call_text: str = "") -> list[dict[str, Any]]:
    """The chat's turns as Qoder takes them (plugin's ``qoderMessages``)."""
    out: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    seen: list[dict[str, Any]] = []

    def show_seen() -> None:
        nonlocal seen
        if seen:
            out.append({"role": "user", "content": seen})
            seen = []

    turn: _Turn | None = None

    def as_text(txt: str, ims: list[dict[str, Any]]) -> None:
        said = txt.strip()
        if not said and not ims:
            return
        if seen:
            seen.append({"type": "text", "text": "\n\n"})
        if said:
            seen.append({"type": "text", "text": said})
        seen.extend(ims)

    for i, m in enumerate(messages or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role in ("system", "developer"):
            continue
        if role == "user":
            turn = None
        if role not in ("user", "tool"):
            show_seen()
        if role == "tool":
            txt = text_of(m.get("content"))
            ims = [b for b in (image_block(p) for p in (m.get("content") if isinstance(m.get("content"), list) else [])) if b]
            named = str(m.get("tool_call_id") or "").strip()
            pick = -1
            if turn is not None:
                if named and named in turn.open:
                    pick = turn.open.index(named)
                if pick < 0:
                    pick = next((idx for idx, cid in enumerate(turn.open) if cid not in turn.kept), -1)
            if turn is None or pick < 0:
                as_text(txt, ims)
                continue
            answered = turn.open.pop(pick)
            if ims:
                name = names.get(answered) or m.get("name") or ""
                of = f"{name} (tool call {answered})" if name else f"tool call {answered}"
                seen.append({"type": "text", "text": f"[From the result of {of}:]"})
                seen.extend(ims)
                note = (
                    "[The tool returned an image; it follows in the next message.]" if len(ims) == 1 else f"[The tool returned {len(ims)} images; they follow in the next message.]"
                )
                txt = (txt.strip() + "\n\n" + note) if txt.strip() else (txt + note)
            out.append({"role": "tool", "tool_call_id": answered, "content": txt})
            continue
        if role == "assistant" and m.get("tool_calls"):
            calls = []
            for k, c in enumerate(m.get("tool_calls") or []):
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "").strip() or _call_id(i, k, c)
                fn = c.get("function") if isinstance(c.get("function"), dict) else {}
                names[cid] = str(fn.get("name") or "")
                args = fn.get("arguments")
                calls.append(
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": fn.get("name"), "arguments": args if isinstance(args, str) else json.dumps(args if args is not None else {}, separators=(",", ":"))},
                    }
                )
            think = reasoning_of(m)
            entry: dict[str, Any] = {"role": "assistant", "content": text_of(m.get("content")) or call_text}
            if think:
                entry["reasoning_content"] = think
            entry["tool_calls"] = calls
            out.append(entry)
            open_ids: list[str] = [str(c["id"]) for c in calls]
            kept: set[str] = set()
            for j in range(i + 1, len(messages)):
                nxt = messages[j]
                if not isinstance(nxt, dict) or nxt.get("role") != "tool":
                    break
                cid = str(nxt.get("tool_call_id") or "").strip()
                if cid in open_ids:
                    kept.add(cid)
            turn = _Turn(open_ids, kept)
            continue
        blocks = blocks_of(m.get("content"))
        if role == "assistant":
            blocks = [b for b in blocks if b.get("type") == "text"]
        if not blocks:
            continue
        if role == "user" and seen:
            blocks, seen = [*seen, *blocks], []
        think = reasoning_of(m) if role == "assistant" else ""
        entry = {"role": role, "content": blocks}
        if think:
            entry["reasoning_content"] = think
        out.append(entry)
        turn = None
    show_seen()
    return out


def qoder_system(messages: list[Any]) -> str:
    return "\n\n".join(text_of(m.get("content")) for m in (messages or []) if isinstance(m, dict) and m.get("role") in ("system", "developer"))


def transform_messages(messages: Any) -> tuple[list[dict[str, Any]], str]:
    """The wire messages and the system text (kept for older tests/callers)."""
    rows = [row for row in (messages or []) if isinstance(row, dict)]
    return qoder_messages(rows), qoder_system(rows)


# -- typed unions (Qoder CN's kmodel fails a oneOf with no type) ---------------- #
SUB_ONE = ("items", "additionalItems", "unevaluatedItems", "contains", "not", "if", "then", "else", "propertyNames", "additionalProperties", "unevaluatedProperties")
SUB_LIST = ("anyOf", "oneOf", "allOf", "prefixItems")
SUB_MAP = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")


def typed_unions(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return schema
    root = copy.deepcopy(schema)

    def is_obj(v: Any) -> bool:
        return isinstance(v, dict)

    def target(ref: str) -> Any:
        if not ref.startswith("#/"):
            return None
        at: Any = root
        for k in ref[2:].split("/"):
            k = k.replace("~1", "/").replace("~0", "~")
            if not isinstance(at, dict) or k not in at:
                return None
            at = at[k]
        return at if is_obj(at) else None

    def is_object(branch: Any, seen_refs: tuple[str, ...] = ()) -> bool:
        if not is_obj(branch):
            return False
        if "type" in branch:
            return branch.get("type") == "object"
        ref = branch.get("$ref")
        if not isinstance(ref, str) or ref in seen_refs or len(seen_refs) > 16:
            return False
        return is_object(target(ref), (*seen_refs, ref))

    def walk(s: Any, depth: int) -> None:
        if not isinstance(s, dict) or depth > 64:
            return
        if "type" not in s and isinstance(s.get("oneOf"), list) and s["oneOf"] and all(is_object(b) for b in s["oneOf"]):
            s["type"] = "object"
        for k in SUB_ONE:
            walk(s.get(k), depth + 1)
        for k in SUB_LIST:
            if isinstance(s.get(k), list):
                for v in s[k]:
                    walk(v, depth + 1)
        for k in SUB_MAP:
            if isinstance(s.get(k), dict):
                for v in s[k].values():
                    walk(v, depth + 1)

    walk(root, 0)
    return root


def transform_tools(tools: Any, *, tool_choice: Any = None) -> list[dict[str, Any]]:
    if tool_choice == "none":
        return []
    out: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else {}
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        params = fn.get("parameters")
        out.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": fn.get("description") or "",
                    "parameters": typed_unions(params) if params is not None else {"type": "object", "properties": {}},
                },
            }
        )
    return out


# -- effort and windows --------------------------------------------------------- #
def fit_effort(want: str, levels: list[str]) -> str:
    if want == "ultra" and "ultra" not in levels:
        want = "max"
    if not levels or want in levels:
        return want
    if want not in EFFORT_RANK:
        return want
    at = EFFORT_RANK.index(want)
    best = want
    dist = len(EFFORT_RANK)
    for lvl in levels:
        if lvl not in EFFORT_RANK or lvl == "none":
            continue
        i = EFFORT_RANK.index(lvl)
        d = abs(i - at)
        if d < dist or (d == dist and i > at):
            best, dist = lvl, d
    return best


def effort_for(asked: Any, entry: ModelEntry | None, budget: int = 0) -> tuple[bool, str]:
    """(thinking on, effort level) as the plugin's ``effortFor``."""
    want = str(asked).lower() if isinstance(asked, str) else ""
    if want not in EFFORT_RANK:
        want = ""
    if want == "" and 0 < budget <= SMALL_BUDGET:
        want = "none"
    thinks = entry.thinks if entry else False
    always = entry.always_thinks if entry else False
    efforts = list(entry.efforts) if entry else []
    if not thinks or (want == "none" and not always):
        return False, ""
    if not efforts:
        return True, ""
    if want == "":
        return True, (entry.default_effort if entry else "")
    if want == "none":
        return True, efforts[0]
    return True, fit_effort(want, efforts)


def requested_effort(body: dict[str, Any]) -> Any:
    if isinstance(body.get("reasoning_effort"), str):
        return body["reasoning_effort"]
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict):
        return reasoning.get("effort")
    return None


def window_for(chat: dict[str, Any], entry: ModelEntry, reply: int = 0) -> int:
    max_input = entry.config.get("max_input_tokens")
    if not isinstance(max_input, int) or isinstance(max_input, bool) or max_input <= 0:
        max_input = 0
    base = entry.default_window or max_input or entry.context
    if not entry.windows:
        return entry.context
    raw = json.dumps({"m": chat.get("messages") or [], "t": chat.get("tools") or []}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    need = (len(raw) + 2) // 3 + max(0, reply)
    if base > 0 and need <= base:
        return base
    return next((w for w in entry.windows if w >= need), entry.windows[-1])


def cache_marked(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = [({**m, "contents": m["content"]} if m.get("role") == "user" and isinstance(m.get("content"), list) else m) for m in messages]
    if not out or out[-1].get("role") != "user" or not isinstance(out[-1].get("content"), list):
        return out
    content = out[-1]["content"]
    at = -1
    for i in range(len(content) - 1, -1, -1):
        b = content[i]
        if isinstance(b, dict) and b.get("type") and b.get("type") not in UNCACHED:
            at = i
            break
    if at < 0:
        return out
    blocks = list(content)
    blocks[at] = {**blocks[at], "cache_control": {"type": "ephemeral"}}
    out[-1] = {**out[-1], "content": blocks, "contents": blocks}
    return out


# -- session and task ----------------------------------------------------------- #
def session_of(chat: dict[str, Any], named: str = "") -> str:
    """The ``session_id`` a request goes out under (plugin's ``sessionOf``)."""
    seed = ""
    key = str(chat.get("prompt_cache_key") or "").strip()
    user = str(chat.get("user") or "").strip()
    if named:
        seed = "session\0" + named
    elif key:
        seed = "key\0" + str(chat.get("prompt_cache_key"))
    elif user:
        seed = "user\0" + str(chat.get("user"))
    else:
        msgs = chat.get("messages") or []
        sys_parts = [text_of(x.get("content")) for x in msgs if isinstance(x, dict) and x.get("role") in ("system", "developer")]
        first = next((x for x in msgs if isinstance(x, dict) and x.get("role") == "user"), None)
        seed = "chat\0" + json.dumps([sys_parts, first.get("content") if first else ""], separators=(",", ":"), ensure_ascii=False)
    h = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


@dataclass
class Task:
    id: str
    sid: str
    begin: int
    answered: bool = False
    name: str = ""
    used: int = 0
    inflight: int = 0
    ended: bool = False
    leases: dict[str, Any] = field(default_factory=dict)


_TASKS_LOCK = threading.Lock()
_TASKS: dict[str, Task] = {}


def _task_name(prompt: str) -> str:
    return prompt[:10] if len(prompt) > 10 else prompt


def task_of(sid: str, chat: dict[str, Any], now: int | None = None, *, on_end: Any = None) -> Task:
    """The task a call belongs to: one per session's last user prompt."""
    stamp = int(time.time() * 1000) if now is None else now
    msgs = chat.get("messages") or []
    at = -1
    for i, x in enumerate(msgs):
        if isinstance(x, dict) and x.get("role") == "user":
            at = i
    key = hashlib.sha256(json.dumps([sid, at, msgs[at].get("content") if at >= 0 else None], separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
    with _TASKS_LOCK:
        # expire idle tasks
        for k in list(_TASKS):
            if stamp - _TASKS[k].used > TASK_IDLE_MS:
                t = _TASKS.pop(k)
                _end_task(t, on_end)
        t = _TASKS.pop(key, None)
        if t is not None and stamp - t.used > TASK_IDLE_MS:
            _end_task(t, on_end)
            t = None
        if t is None:
            for other in list(_TASKS.values()):
                if other.sid == sid:
                    _TASKS.pop(next((k for k, v in _TASKS.items() if v is other), ""), None)
                    _end_task(other, on_end)
            prompt = text_of(msgs[at].get("content")) if at >= 0 else ""
            t = Task(id=str(uuid.uuid4()), sid=sid, begin=stamp, name=_task_name(prompt))
        t.used = stamp
        _TASKS[key] = t
        while len(_TASKS) > TASK_MAX:
            k = next(iter(_TASKS))
            old = _TASKS.pop(k)
            _end_task(old, on_end)
        return t


def _end_task(t: Task, on_end: Any = None) -> None:
    if t.inflight:
        t.ended = True
    elif on_end is not None and t.leases:
        leases = dict(t.leases)
        t.leases.clear()
        on_end(leases)


def release_leases(task: Task, on_finish: Any) -> None:
    """Called when a request finishes: end the task's leases if it ended."""
    task.inflight = max(0, task.inflight - 1)
    if task.inflight == 0 and task.ended and task.leases:
        leases = dict(task.leases)
        task.leases.clear()
        on_finish(leases)


# -- model_config --------------------------------------------------------------- #
def model_config(entry: ModelEntry, thinking: bool, site: QoderSite) -> dict[str, Any]:
    raw = entry.config or {}
    key = str(raw.get("key") or entry.key or "").strip()
    if not key or key in ("auto", "default") or key != entry.key:
        raise ValueError(f'no Qoder model key for "{entry.key}"')
    max_input = raw.get("max_input_tokens")
    max_input = max_input if isinstance(max_input, int) and not isinstance(max_input, bool) and max_input > 0 else 200_000
    cfg: dict[str, Any] = {"key": key}
    if site.enterprise_models and raw.get("source") == "organization" and raw.get("enterprise_model_id") is not None:
        cfg["enterprise_model_id"] = raw["enterprise_model_id"]
    cfg["display_name"] = raw.get("display_name") or key
    if raw.get("outer_provider"):
        cfg["outer_provider"] = raw["outer_provider"]
    else:
        cfg["model"] = ""
    cfg["format"] = raw.get("format") or "openai"
    cfg["is_vl"] = bool(raw.get("is_vl"))
    cfg["is_reasoning"] = bool(raw.get("is_reasoning")) and thinking
    cfg["api_key"] = ""
    cfg["url"] = ""
    cfg["source"] = raw.get("source") or "system"
    cfg["max_input_tokens"] = max_input
    return cfg


# -- structured output ---------------------------------------------------------- #
FORMAT_KEY = "__qoder_format__"


def format_schema(fmt: Any) -> dict[str, Any] | None:
    if not isinstance(fmt, dict):
        return None
    schema = fmt.get("json_schema", {}).get("schema") if isinstance(fmt.get("json_schema"), dict) else fmt.get("schema")
    return schema if isinstance(schema, dict) else None


def formatted(chat: dict[str, Any]) -> dict[str, Any]:
    """A json_schema answer asked as Qoder's client asks it (StructuredOutput)."""
    f = chat.get("response_format")
    if not isinstance(f, dict) or f.get("type") != "json_schema" or chat.get(FORMAT_KEY):
        return chat
    schema = format_schema(f)
    if not schema or schema.get("type") != "object":
        return chat
    own = (
        []
        if chat.get("tool_choice") == "none"
        else [t for t in (chat.get("tools") or []) if isinstance(t, dict) and t.get("type") == "function" and (t.get("function") or {}).get("name")]
    )
    if own:
        return chat
    said = str((f.get("json_schema") or {}).get("description") or f.get("description") or "").strip()
    description = "Return the answer as this tool's arguments. You MUST call this tool exactly once." + (f" {said}" if said else "")
    return {
        **chat,
        "tools": [{"type": "function", "function": {"name": FORMAT_TOOL, "description": description, "parameters": schema}}],
        "tool_choice": "required",
        FORMAT_KEY: FORMAT_TOOL,
    }


def format_line(chat: dict[str, Any]) -> str:
    if chat.get(FORMAT_KEY):
        return ""
    f = chat.get("response_format")
    if not isinstance(f, dict) or f.get("type") not in ("json_schema", "json_object"):
        return ""
    schema = format_schema(f) if f.get("type") == "json_schema" else None
    if schema:
        return "Respond with a single JSON value and nothing else, matching this JSON schema:\n" + json.dumps(schema, separators=(",", ":"), ensure_ascii=False) + "."
    return "Respond with a single JSON object and nothing else."


# -- the envelope --------------------------------------------------------------- #
APP_CHAT = {"stream": True, "chat_task": "FREE_INPUT", "is_reply": True, "is_retry": False, "source": 1, "version": "3", "aliyun_user_type": ""}


def qoder_body(
    chat: dict[str, Any],
    entry: ModelEntry,
    site: QoderSite,
    *,
    named: str = "",
    task: Task | None = None,
) -> dict[str, Any]:
    """The plaintext ``agent_chat_generation`` body (plugin's ``qoderBody``)."""
    msgs = chat.get("messages") or []
    given = "\n\n".join(text_of(m.get("content")) for m in msgs if isinstance(m, dict) and m.get("role") in ("system", "developer") and text_of(m.get("content")))
    system = clean_system(given)
    tools = transform_tools(chat.get("tools"), tool_choice=chat.get("tool_choice"))
    base_system = site.system_prompt or QODER_SYS
    sys_text = f"{base_system}\n\n{system}" if system else base_system
    if chat.get("tool_choice") == "required" and tools:
        sys_text += "\nYou must call an available function in this response."
    fmt = format_line(chat)
    if fmt:
        sys_text += "\n\n" + fmt
    sys_block = {"type": "text", "text": sys_text}
    budget = chat.get("max_completion_tokens") or chat.get("max_tokens") or 0
    thinking, effort = effort_for(requested_effort(chat), entry, budget if isinstance(budget, (int, float)) and not isinstance(budget, bool) else 0)
    asked = chat.get("max_completion_tokens") or chat.get("max_tokens") or 32000
    asked = int(asked) if isinstance(asked, (int, float)) and not isinstance(asked, bool) and asked > 0 else 32000
    cap = output_cap(entry)
    params: dict[str, Any] = {"enable_thinking": thinking, "max_tokens": min(asked, cap) if cap > 0 and asked > cap else asked}
    if effort:
        params["reasoning_effort"] = effort
    window = window_for(chat, entry, params["max_tokens"])
    if window > 0:
        params["context_length"] = window
    request_id = str(uuid.uuid4())
    session = session_of(chat, named)
    if task is None:
        task = task_of(session, chat)
    messages = [{"role": "system", "content": [sys_block]}, *cache_marked(qoder_messages(msgs, call_text=" " if kimi_model(entry, entry.key) else ""))]
    business: dict[str, Any] = {
        "product": site.business_product,
        "version": site.cosy_version,
        "type": "agent",
        "id": task.id,
        "name": task.name or "",
        "begin_at": task.begin,
        "stage": "processing" if task.answered else "start",
    }
    if site.id not in ("qwenwork", "qwenwork-intl", "qwenwork-enterprise"):
        business["model_key"] = entry.key
    body: dict[str, Any] = {
        "request_id": request_id,
        "request_set_id": task.id,
        "chat_record_id": request_id,
        "session_id": session,
        # APP_CHAT goes to the sites that speak as the desktop app (Qoder and
        # Qoder CN); QwenWork has its own cosyVersion and sends its own body.
        **({} if site.cosy_version != QODER_COSY_VERSION else APP_CHAT),
        "parameters": params,
        "business": business,
        "agent_id": "agent_common",
        "task_id": "common",
        "session_type": site.session_type,
        "model_config": model_config(entry, thinking, site),
        "system": [sys_block],
        "messages": messages,
    }
    if tools:
        body["tools"] = tools
    return body


OUTPUT_CAPS: dict[str, int] = {"lmodel": 131072}
_LEARNED_CAPS: dict[str, int] = {}
MAX_TOKENS_RANGE = re.compile(r"\brange of max_tokens should be \[\s*(\d+)\s*,\s*(\d+)\s*\]", re.IGNORECASE)


def output_cap(entry: ModelEntry | None) -> int:
    if entry is None:
        return 0

    def positive(v: Any) -> int:
        return int(v) if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0

    raw = entry.config or {}
    return positive(_LEARNED_CAPS.get(entry.key)) or positive(raw.get("max_output_tokens")) or positive(raw.get("maxOutputTokens")) or positive(OUTPUT_CAPS.get(entry.key))


def reclamp(failure: dict[str, Any], body: dict[str, Any], entry: ModelEntry | None) -> bool:
    cap = failure.get("maxTokens")
    if not isinstance(cap, int) or cap <= 0:
        return False
    params = body.get("parameters") or {}
    if not isinstance(params.get("max_tokens"), int) or params["max_tokens"] <= cap:
        return False
    if entry is not None and entry.key:
        _LEARNED_CAPS[entry.key] = cap
    params["max_tokens"] = cap
    return True


def output_ceiling(body: dict[str, Any]) -> int:
    for key in ("max_tokens", "max_completion_tokens"):
        value = body.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return min(value, MAX_OUTPUT_TOKENS)
    return MAX_OUTPUT_TOKENS
