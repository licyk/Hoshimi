"""Qoder's scheduler queue (code 10605): status polling, waiting, leases.

Aligned with magpie's plugin (``packages/qoder/index.mjs`` ``QUEUE``,
``queueState``, ``queueStatus``, ``queueWait``, ``queueFinish``,
``leaseOf``/``release``). A queued chat is waited out as Qoder's own client
waits it: poll ``/algo/api/v2/service/ask/queue/status`` until the queue lets
the request through, then re-send it under the same ``request_set_id`` with a
new ``request_id``/``chat_record_id``; release the queue's lease with
``/algo/api/v2/service/ask/finish`` when the wait gives up or the task ends.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

from hoshimi.core.qoder.cosy import CosyCredentials, cosy_headers
from hoshimi.core.qoder.encoding import encode_body
from hoshimi.core.qoder.region import QoderSite

logger = logging.getLogger(__name__)

QUEUE_STATUS_PATH = "/algo/api/v2/service/ask/queue/status"
QUEUE_FINISH_PATH = "/algo/api/v2/service/ask/finish?Encode=1"

QUEUE = {
    "budget": 4 * 60 * 1000,
    "held": 60 * 60 * 1000,
    "beat": 10_000,
    "shortest": 500,
    "longest": 30_000,
    "unsaid": 30_000,
    "recoveries": 10,
    "failures": 3,
    "ask": 30_000,
    "finish": 3_000,
    "silent": 120_000,
    "stuck": 5 * 60 * 1000,
}

QUEUE_FIELDS = ("isQueued", "serviceAvailable", "queueType", "queueCount", "retryAfterSeconds", "waitTime", "subCode", "modelKey")


def _now_ms() -> int:
    return int(time.time() * 1000)


def queue_pause_ms(seconds: Any) -> int:
    try:
        n = float(seconds)
    except (TypeError, ValueError):
        n = QUEUE["unsaid"] / 1000
    return int(min(QUEUE["longest"], max(QUEUE["shortest"], n * 1000)))


def queue_says(st: dict[str, Any] | None) -> str:
    if not isinstance(st, dict):
        return "nothing of the queue"
    said = [f"{k} {st[k]}" for k in QUEUE_FIELDS if st.get(k) is not None and st.get(k) != ""]
    return ", ".join(said) if said else "nothing of the queue"


def queue_log(site: QoderSite, ask: dict[str, Any], text: str) -> None:
    logger.info("%s: %s in request set %s: %s", site.id, ask.get("model_key"), str(ask.get("request_set_id"))[:8], text)


def queue_state(text: str) -> dict[str, Any] | None:
    try:
        root = json.loads(text)
    except ValueError:
        return None
    todo = [root]
    seen: set[int] = set()
    while todo:
        o = todo.pop(0)
        if not isinstance(o, (dict, list)) or id(o) in seen:
            continue
        seen.add(id(o))
        if isinstance(o, list):
            todo.extend(o)
            continue

        def flag(v: Any) -> bool | None:
            if isinstance(v, bool):
                return v
            if v == "true":
                return True
            if v == "false":
                return False
            return None

        def num(v: Any) -> float | None:
            if v is None or v == "":
                return None
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return f if math.isfinite(f) else None

        def txt(v: Any) -> str | None:
            return v if isinstance(v, str) and v else None

        is_queued = flag(o.get("isQueued"))
        available = flag(o.get("serviceAvailable"))
        if is_queued is not None or available is not None:
            return {
                "isQueued": is_queued,
                "serviceAvailable": available,
                "modelKey": txt(o.get("modelKey")),
                "queueType": txt(o.get("queueType")),
                "retryAfterSeconds": num(o.get("retryAfterSeconds")),
                "queueCount": num(o.get("queueCount")),
                "waitTime": num(o.get("waitTime")),
                "subCode": txt(o.get("subCode")),
            }
        for k in ("data", "result", "message", "body"):
            v = o.get(k)
            if isinstance(v, (dict, list)):
                todo.append(v)
            elif isinstance(v, str):
                try:
                    todo.append(json.loads(v))
                except ValueError:
                    pass
    return None


def queue_ready(st: dict[str, Any]) -> bool:
    return st.get("isQueued") is False and st.get("serviceAvailable") is not False


class QueueEnd(Exception):
    pass


def queue_status(
    client: httpx.Client,
    site: QoderSite,
    cred: CosyCredentials,
    ask: dict[str, Any],
    deadline: int,
) -> dict[str, Any]:
    params = {"requestSetId": ask["request_set_id"], "modelKey": ask.get("model_key", "")}
    if ask.get("queue_type"):
        params["queueType"] = ask["queue_type"]
    url = site.api + QUEUE_STATUS_PATH
    headers = cosy_headers(url, cred, "", site)
    headers.pop("Content-Type", None)
    headers["X-Request-ID"] = ask.get("request_id", "")
    headers["X-Session-ID"] = ask.get("session_id", "")
    left = min(QUEUE["ask"], deadline - _now_ms())
    if left <= 0:
        raise QueueEnd("the queue's wait ran out")
    try:
        res = client.get(url, params=params, headers=headers, timeout=left / 1000)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"queue status: {exc}") from exc
    text = res.text
    if res.status_code == 404:
        raise QueueEnd("Qoder has no queue status here")
    if res.status_code >= 400:
        raise RuntimeError(f"queue status: HTTP {res.status_code}")
    st = queue_state(text)
    if st is None:
        raise QueueEnd("the queue status said nothing of the queue")
    return st


def queue_finish(client: httpx.Client, site: QoderSite, cred: CosyCredentials, lease: dict[str, Any]) -> None:
    """POST /algo/api/v2/service/ask/finish: best effort."""
    if not cred.user_id:
        return
    try:
        url = site.api + QUEUE_FINISH_PATH
        payload = json.dumps(
            {
                "model_key": lease.get("model_key"),
                "request_set_id": lease.get("request_set_id"),
                "user_id": cred.user_id,
                "time_consumed": max(0, round(_now_ms() - lease.get("began", _now_ms()))),
            },
            separators=(",", ":"),
        )
        wire = encode_body(json.dumps({"payload": payload, "encodeVersion": "1"}, separators=(",", ":")))
        headers = cosy_headers(url, cred, wire, site)
        client.post(url, content=wire, headers=headers, timeout=QUEUE["finish"] / 1000)
    except Exception as exc:  # noqa: BLE001 - best effort, as the plugin
        logger.debug("qoder queue finish failed: %s", exc)


def _stuck_key(st: dict[str, Any]) -> str:
    raw_count = st.get("queueCount")
    n = float(raw_count) if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool) else None
    if n is not None and n > 1:
        return ""
    return json.dumps(
        [st.get("isQueued"), st.get("serviceAvailable"), n, st.get("queueType"), st.get("subCode"), st.get("retryAfterSeconds")],
        separators=(",", ":"),
    )


def queue_wait(
    client: httpx.Client,
    site: QoderSite,
    cred: CosyCredentials,
    ask: dict[str, Any],
    first: dict[str, Any] | None,
    deadline: int,
    *,
    cancel: threading.Event | None = None,
    on_beat: Callable[[], None] | None = None,
    now: Callable[[], int] = _now_ms,
    sleep: Callable[[float], None] | None = None,
) -> bool:
    """Wait in Qoder's queue until it lets the request through (True) or the
    wait ends (False). Sets ``ask['stuck']`` when nothing ahead and the queue
    doesn't move for ``QUEUE['stuck']``."""
    began = now()
    q: dict[str, Any] = dict(first or {})
    asked = False
    failed = 0
    same = _stuck_key(q)
    since = now()
    sleep_fn = sleep or (lambda s: time.sleep(s))
    last_beat = now()
    while True:
        if cancel is not None and cancel.is_set():
            return False
        if now() >= deadline:
            queue_log(site, ask, f"the wait ran out after {round((now() - began) / 1000)}s")
            return False
        if asked:
            pause = min(queue_pause_ms(q.get("retryAfterSeconds")), max(0, deadline - now()))
            if pause > 0:
                if on_beat is not None and pause > QUEUE["beat"]:
                    # keep the client alive while waiting
                    end = now() + pause
                    while now() < end:
                        step = min(QUEUE["beat"], end - now())
                        sleep_fn(step / 1000)
                        if now() - last_beat >= QUEUE["beat"]:
                            on_beat()
                            last_beat = now()
                        if cancel is not None and cancel.is_set():
                            return False
                else:
                    sleep_fn(pause / 1000)
        asked = True
        if now() >= deadline:
            queue_log(site, ask, f"the wait ran out after {round((now() - began) / 1000)}s")
            return False
        try:
            st = queue_status(
                client,
                site,
                cred,
                {**ask, "model_key": q.get("modelKey") or ask.get("model_key"), "queue_type": q.get("queueType") or ask.get("queue_type")},
                deadline,
            )
        except QueueEnd as e:
            queue_log(site, ask, f"the wait ends: {e}")
            return False
        except Exception as e:  # noqa: BLE001
            queue_log(site, ask, f"queue status ask failed: {e}")
            failed += 1
            if failed >= QUEUE["failures"]:
                queue_log(site, ask, f"the wait ends: {failed} status asks failed in a row")
                return False
            q = {**q, "retryAfterSeconds": None}
            continue
        failed = 0
        ask["last"] = st
        queue_log(site, ask, f"queue status: {queue_says(st)}{'; through, sending it again' if queue_ready(st) else ''}")
        q = {**st, "modelKey": st.get("modelKey") or q.get("modelKey"), "queueType": st.get("queueType") or q.get("queueType")}
        key = _stuck_key(q)
        if not key or key != same:
            same = key
            since = now()
        elif now() - since >= QUEUE["stuck"] and not queue_ready(st):
            ask["stuck"] = True
            queue_log(site, ask, f"the wait ends: the queue hasn't moved in {round(QUEUE['stuck'] / 60_000)} minutes with nothing ahead")
            return False
        if queue_ready(st):
            ra = st.get("retryAfterSeconds")
            if isinstance(ra, (int, float)) and ra > 0:
                pause = min(queue_pause_ms(ra), max(0, deadline - now()))
                if pause > 0:
                    sleep_fn(pause / 1000)
            return now() < deadline
        if st.get("serviceAvailable") is False or st.get("isQueued") is True:
            continue
        queue_log(site, ask, "the wait ends: the status is neither queued nor through")
        return False
