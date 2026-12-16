"""Shared primitives for the login flows: PKCE, deadlines, the local callback server."""

from __future__ import annotations

import base64
import hashlib
import json
import queue
import secrets
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

LOGIN_TIMEOUT_SECONDS = 600
"""Ten minutes: the stations' own flows allow 5–10, and Google has 2FA."""

POLL_MAX_NETWORK_FAILURES = 5
"""Consecutive transport failures before a polling loop gives up."""


class LoginError(Exception):
    """The flow could not produce a credential; the message is shown to a human."""


class LoginReporter:
    """Callable URL reporter with optional device authorization details."""

    def __init__(self, update: Callable[[dict[str, Any]], None], *, inputs: queue.Queue[str] | None = None, cancelled: threading.Event | None = None):
        self.update = update
        self.inputs = inputs if inputs is not None else queue.Queue()
        self.cancelled = cancelled if cancelled is not None else threading.Event()
        self._commit_actions: list[Callable[[], None]] = []

    def on_commit(self, action: Callable[[], None]) -> None:
        """Defer a flow's local writes to the manager's cancellation boundary."""
        self._commit_actions.append(action)

    def commit(self) -> None:
        self.check_cancelled()
        for action in self._commit_actions:
            action()

    def __call__(self, url: str) -> None:
        self.check_cancelled()
        self.update({"login_url": url})

    def device_code(self, url: str, code: str, expires_in: float) -> None:
        self.check_cancelled()
        self.update({"login_url": url, "user_code": code, "instructions": "Enter this code on the authorization page.", "expires_at": time.time() + expires_in})

    def check_cancelled(self) -> None:
        if self.cancelled.is_set():
            raise LoginError("Login cancelled")

    def wait(self, seconds: float) -> None:
        if self.cancelled.wait(seconds):
            raise LoginError("Login cancelled")

    def authorization(self, server: CallbackServer | None, timeout: float = LOGIN_TIMEOUT_SECONDS, *, callback_state: str | None = None) -> dict[str, str]:
        """Race a loopback callback with an explicit manual submission."""
        self.update(
            {
                "waiting_for": "callback_url" if callback_state else "manual_code",
                "instructions": "" if callback_state else "Complete browser login, or paste the final redirect URL or authorization code.",
                "expires_at": time.time() + timeout,
            }
        )
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                self.check_cancelled()
                try:
                    value = self.inputs.get_nowait().strip()
                except queue.Empty:
                    value = ""
                if value:
                    if callback_state and server is not None:
                        try:
                            return validated_callback(value, server.redirect_uri(), callback_state)
                        except LoginError:
                            continue  # A submission for an earlier attempt may already be queued.
                    split = urlsplit(value)
                    if split.scheme:
                        return {key: items[0] for key, items in parse_qs(split.query).items()}
                    if "#" in value:
                        code, state = value.split("#", 1)
                        return {"code": code, "state": state}
                    return {"code": value}
                if server is None:
                    self.wait(0.1)
                else:
                    try:
                        return server.wait(min(0.1, max(0.001, deadline - time.monotonic())))
                    except LoginError:
                        continue
            raise LoginError("Login timed out waiting for authorization")
        finally:
            self.update({"waiting_for": ""})


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def sha256_b64url(text: str) -> str:
    return b64url(hashlib.sha256(text.encode("ascii")).digest())


def pkce_pair(length: int = 64) -> tuple[str, str]:
    """A PKCE (verifier, S256 challenge) pair over the RFC 7636 alphabet."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    verifier = "".join(secrets.choice(alphabet) for _ in range(length))
    return verifier, sha256_b64url(verifier)


def jwt_claims(token: Any) -> dict[str, Any]:
    """A JWT's payload claims, unverified (identity display only, never trust)."""
    if not isinstance(token, str) or token.count(".") < 1:
        return {}
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, UnicodeDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def ms_timestamp(seconds: Any) -> str | None:
    """An upstream lifetime in seconds as an absolute ms-timestamp string."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0:
        return None
    return str(int((time.time() + seconds) * 1000))


def append_query(url: str, **params: str) -> str:
    """Append query parameters to a URL that may already carry a fragment."""
    split = urlsplit(url)
    query = parse_qs(split.query)
    query.update({key: [value] for key, value in params.items()})
    encoded = "&".join(f"{quote(k)}={quote(v[0])}" for k, v in query.items())
    fragment = f"#{split.fragment}" if split.fragment else ""
    return f"{split.scheme}://{split.netloc}{split.path}?{encoded}{fragment}"


def remaining(deadline: float) -> float:
    """Seconds left before ``deadline``; raises when the wait is over."""
    left = deadline - time.time()
    if left <= 0:
        raise LoginError("login timed out, please start again")
    return left


def poll_pause(seconds: float) -> None:
    """Sleep between polls; the flows own their own deadlines."""
    time.sleep(max(0.0, seconds))


def validated_callback(value: str, redirect: str, state: str) -> dict[str, str]:
    """Parse the exact loopback redirect shared by browser and manual submissions."""
    base, separator, query = value.partition("?")
    if base != redirect or not separator or "#" in query:
        raise LoginError("Paste the complete callback URL from this sign-in attempt.")
    fields = parse_qs(query, keep_blank_values=True)
    if any(len(items) != 1 for items in fields.values()):
        raise LoginError("The callback contains duplicate parameters.")
    if not secrets.compare_digest(fields.get("state", [""])[0].encode(), state.encode()):
        raise LoginError("The callback belongs to a different sign-in attempt.")
    return {key: items[0] for key, items in fields.items()}


class CallbackServer:
    """A one-shot loopback HTTP server that captures a login redirect.

    The browser lands on ``redirect_uri`` with the station's answer in the
    query; the first well-formed hit resolves :meth:`wait` and the server is
    closed by the flow. ``dual_stack`` also binds the same port on ``::1``,
    which Google's ``localhost`` redirect needs on hosts that prefer IPv6.
    """

    def __init__(self, path: str, *, host: str = "127.0.0.1", port: int = 0, dual_stack: bool = False, state: str | None = None):
        if not path.startswith("/"):
            raise ValueError("callback path must start with /")
        self.path = path
        self._answers: queue.Queue[dict[str, str]] = queue.Queue()
        handler = _make_handler(path, self._answers, state)
        self._servers = [_Server((host, port), handler)]
        if dual_stack:
            try:
                self._servers.append(_Server(("::1", self.port), handler))
            except OSError:
                pass  # no IPv6 on this host; the v4 listener still answers
        # ``poll_interval`` is how often the loop looks for ``close()``; the
        # default half second is a wait the browser's answer does not need.
        self._threads = [threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True, name="hoshimi-login-cb") for s in self._servers]
        for thread in self._threads:
            thread.start()

    @property
    def port(self) -> int:
        return int(self._servers[0].server_address[1])

    def redirect_uri(self, *, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{self.path}"

    def wait(self, timeout: float) -> dict[str, str]:
        """Block for the browser's redirect; the query parameters of the hit."""
        try:
            return self._answers.get(timeout=timeout)
        except queue.Empty as exc:
            raise LoginError("login timed out waiting for the browser") from exc

    def close(self) -> None:
        for server in self._servers:
            server.shutdown()
            server.server_close()


class _Server(ThreadingHTTPServer):
    """A callback listener whose ``close()`` waits for the answer to be written.

    The flow wakes the moment the handler *queues* the browser's answer and
    closes the server right there — while the handler is still writing the
    "you may close this tab" page to the browser's socket. Closing the listener
    with that write in flight resets the connection on Windows (the browser, or
    the test playing it, reads ``10054`` instead of the page), so the handler
    threads are waited for here: ``block_on_close`` makes ``server_close`` join
    them, and ``daemon_threads`` is what keeps a stalled browser from keeping
    the process alive at exit.

    ``server_bind`` skips ``HTTPServer``'s ``socket.getfqdn``: the callback
    listens on a numeric loopback address and never uses ``server_name``, while
    the reverse lookup stalls for about half a minute on a macOS runner whose
    ``127.0.0.1`` has no prompt reverse answer. The login URL is published only
    after this bind, so the stall held the browser URL back from the panel.
    """

    daemon_threads = True
    block_on_close = True

    def server_bind(self) -> None:
        TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port


def _make_handler(path: str, answers: queue.Queue[dict[str, str]], state: str | None) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # the browser's hit is not a server log line
            return

        def do_GET(self) -> None:
            if state is not None:
                assert isinstance(self.server, ThreadingHTTPServer)
                expected_host = f"127.0.0.1:{self.server.server_port}"
                if self.headers.get_all("Host") != [expected_host] or self.path.partition("?")[0] != path:
                    self.send_error(404)
                    return
                try:
                    params = validated_callback(f"http://{expected_host}{self.path}", f"http://{expected_host}{path}", state)
                except LoginError:
                    self.send_error(400, "Invalid sign-in callback")
                    return
            elif urlsplit(self.path).path != path:
                self.send_error(404)
                return
            else:
                params = {key: values[0] for key, values in parse_qs(urlsplit(self.path).query).items()}
            answers.put(params)
            page = (
                b"<!doctype html><meta charset=utf-8><h2>Authorization received</h2><p>Return to Hoshimi for the sign-in result.</p>"
                if state is not None
                else b"<!doctype html><meta charset=utf-8><h2>Login complete</h2><p>You can close this tab and return to Hoshimi.</p>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            # The page is sized, so the browser knows the answer is whole the
            # moment it has read that many bytes. Without this the end of the
            # body is "the server closed the connection" — and the flow closes
            # the server the instant the answer is queued, while this write is
            # still in flight; on Windows a close with data unsent resets the
            # connection, and the browser reads a reset instead of the page.
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            self.wfile.flush()

    return Handler
