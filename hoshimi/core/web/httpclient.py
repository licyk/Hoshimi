"""What every engine's request has in common: the client (proxy-routed, or a test's transport), the user agent, and
how a non-2xx answer is turned into a refusal with its cooldown.
"""

from __future__ import annotations

from typing import Any

import httpx

from hoshimi.core.net.policy import NetworkPolicy, proxy_route
from hoshimi.core.web.backoff import FailureClass, classify, cooldown_seconds
from hoshimi.core.web.engines import Engine, facts
from hoshimi.core.web.errors import EngineRefused

TIMEOUT = 30.0
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


class Client:
    """An HTTP client with the gateway's proxy routing, or the transport a test handed in."""

    def __init__(self, url: str, transport: Any, network: NetworkPolicy) -> None:
        self._transport = transport
        self._network = network
        self._url = url
        self._client: httpx.Client | None = None

    def __enter__(self) -> httpx.Client:
        if self._transport is not None:
            self._client = httpx.Client(transport=self._transport, timeout=TIMEOUT, follow_redirects=True)
        else:
            proxy, _ = proxy_route(httpx.URL(self._url), self._network)
            self._client = httpx.Client(proxy=proxy, timeout=TIMEOUT, follow_redirects=True, trust_env=False)
        return self._client

    def __exit__(self, *exc: object) -> None:
        if self._client is not None:
            self._client.close()


def refuse_from_response(response: httpx.Response, engine: Engine) -> EngineRefused:
    """The refusal a non-2xx answer is, with its cooldown; the body is read only to classify it."""
    text = ""
    try:
        text = response.text[:4000]
    except httpx.HTTPError:
        pass
    kind, seconds = cooldown_seconds(response.status_code, text, serp=facts(engine).serp)
    if kind is FailureClass.UNKNOWN:
        kind = classify(response.status_code, "")
    return EngineRefused(kind, f"HTTP {response.status_code}", seconds=seconds)
