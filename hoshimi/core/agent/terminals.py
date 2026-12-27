"""Commands: ``exec_command`` runs one and ``write_stdin`` interacts with it while it runs.

Shaped after Codex's tools of the same names. A command runs in the shell
its call names (``posix``, ``bash``, ``sh``, ``power_shell``, ``pwsh``,
``powershell`` or ``cmd``), or else the one Settings choose
(``playground.shell``; ``auto`` is PowerShell on Windows and bash, sh
without it, elsewhere), in a process group of its own, so stopping it
stops whatever it started. Output
(standard error merged in) is read as it comes; what a model is sent of it is
cut in the middle past the call's ``max_output_bytes``.

A background command (``exec_command``) is waited for a little while; if it is
still running then, it keeps running as a *session*, which belongs to the
conversation that started it. The model reads its new output and writes to
its input with ``write_stdin`` (or sends Ctrl+C), and the page lists and stops
them too. Every session, foreground or background, is stopped when it reaches
the command timeout Settings choose (``playground.command_timeout_minutes``),
fixed when the command starts. Stopping a reply only stops waiting: a command
still running keeps running as a session. Sessions end with their conversation
and with the server.

There is no sandbox: a command can do whatever the user running Hoshimi can.
"""

from __future__ import annotations

import codecs
import functools
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any

from hoshimi.core.agent.base import Permission, Tool, ToolContext, ToolError, ToolResult, clip, integer, string

DEFAULT_COMMAND_TIMEOUT_MINUTES = 10
COMMAND_TIMEOUT_MINUTES_LIMITS = (1, 24 * 60)
"""The bounds of ``playground.command_timeout_minutes``: a minute to a day."""
TIMEOUT_EXIT_CODE = 124
"""The exit code of a command stopped for running too long, as ``timeout`` gives it."""
YIELD_MS = 10_000
YIELD_MIN_MS = 1
YIELD_MAX_MS = 30_000
WRITE_YIELD_MS = 250
POLL_YIELD_MS = 5_000
MAX_OUTPUT_BYTES = 262_144
DEFAULT_MAX_OUTPUT_BYTES = 65_536
MAX_STDIN_CHARS = 16_384
DRAIN_TIMEOUT = 2.0
"""Seconds to wait for a finished command's output, which something it left running may hold open."""
MAX_SESSIONS = 16
CAPTURE_LIMIT = 1_000_000
"""Characters of unread output a command keeps; the middle of more is dropped."""

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_ENV = {"PAGER": "cat", "GIT_PAGER": "cat", "NO_COLOR": "1", "CLICOLOR": "0", "TERM": "dumb", "GIT_TERMINAL_PROMPT": "0"}


# -- shells -------------------------------------------------------------------------- #
SHELL_KINDS = ("bash", "zsh", "sh", "pwsh", "powershell", "cmd")
"""The shells Settings can pick (``auto`` is handled apart); a call's ``shell`` takes ``posix``/``power_shell`` as well."""

_BINARIES = {"bash": ("bash",), "zsh": ("zsh",), "sh": ("sh",), "pwsh": ("pwsh",), "powershell": ("powershell",), "cmd": ("cmd",)}
"""What each is called on the ``PATH``, in the order looked for: PowerShell 7 before Windows PowerShell."""
_FALLBACKS = {
    "bash": ("/bin/bash", "/usr/bin/bash"),
    "zsh": ("/bin/zsh", "/usr/bin/zsh"),
    "sh": ("/bin/sh",),
    "pwsh": (r"C:\Program Files\PowerShell\7\pwsh.exe",) if os.name == "nt" else ("/usr/local/bin/pwsh", "/usr/bin/pwsh"),
    "powershell": (r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",) if os.name == "nt" else (),
    "cmd": (),
}
"""Where each usually is, for a ``PATH`` that does not have it."""
TOOL_SHELLS = ("posix", "bash", "sh", "power_shell", "pwsh", "powershell", "cmd")
"""The values a call's ``shell`` argument accepts."""


@dataclass(frozen=True)
class Shell:
    kind: str
    """One of :data:`SHELL_KINDS`."""
    path: str

    def argv(self, command: str) -> list[str]:
        """What runs ``command`` in this shell: never as a login shell, never reading a profile."""
        if self.kind in ("powershell", "pwsh"):
            return [self.path, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
        if self.kind == "cmd":
            return [self.path, "/d", "/s", "/c", command]
        return [self.path, "-c", command]


def shell_kind(name: str) -> str | None:
    """The kind of shell a name or a path is (``/usr/bin/pwsh`` is ``pwsh``, ``powershell.exe`` is ``powershell``); None for another."""
    stem = re.split(r"[\\/]", name.strip())[-1].lower()
    stem = stem.removesuffix(".exe")
    return stem if stem in SHELL_KINDS else None


@functools.cache
def find_shell(kind: str) -> Shell | None:
    """Where ``kind`` is installed here; None when it is not (looked for once)."""
    for binary in _BINARIES.get(kind, ()):
        path = shutil.which(binary)
        if path:
            return Shell(kind, path)
    if kind == "cmd" and os.name == "nt":
        return Shell("cmd", os.environ.get("COMSPEC") or "cmd.exe")
    for path in _FALLBACKS.get(kind, ()):
        if os.path.isfile(path):
            return Shell(kind, path)
    return None


def available_shells() -> list[str]:
    """The shells installed here, in the order of :data:`SHELL_KINDS`."""
    return [kind for kind in SHELL_KINDS if find_shell(kind) is not None]


def default_shell(setting: str = "auto") -> Shell:
    """The shell a call that names none runs in: ``playground.shell`` when it is installed, otherwise bash (sh without it), PowerShell on Windows."""
    if setting and setting != "auto":
        chosen = find_shell(setting)
        if chosen is not None:
            return chosen
    for kind in ("pwsh", "powershell", "cmd") if os.name == "nt" else ("bash", "sh", "zsh"):
        found = find_shell(kind)
        if found is not None:
            return found
    return Shell("cmd", os.environ.get("COMSPEC") or "cmd.exe") if os.name == "nt" else Shell("sh", "/bin/sh")


def pick_shell(args: dict[str, Any], ctx: ToolContext) -> Shell:
    """The shell a call runs in: the one it names (by name or by path), or the default."""
    raw = string(args, "shell", required=False).strip()
    if not raw:
        return default_shell(ctx.shell)
    if raw == "posix":
        found = find_shell("bash") or find_shell("sh")
        if found is None:
            raise ToolError(f"Neither bash nor sh is installed here (posix); choose one of the shells installed: {', '.join(available_shells())}.")
        return found
    if raw == "power_shell":
        found = find_shell("pwsh") or find_shell("powershell")
        if found is None:
            raise ToolError(f"Neither pwsh nor powershell is installed here (power_shell); choose one of: {', '.join(available_shells())}.")
        return found
    if raw not in TOOL_SHELLS:
        # A path to an installed shell (old conversations, direct callers) is honoured when its name is one of them.
        path_name = shell_kind(raw) if "/" in raw or "\\" in raw else None
        if path_name is None:
            raise ToolError(f"Unknown shell {raw!r}; use one of: {', '.join(TOOL_SHELLS)}.")
        path = os.path.expanduser(raw)
        if not os.path.isfile(path):
            raise ToolError(f"There is no shell at {raw}; use one of: {', '.join(TOOL_SHELLS)}.")
        return Shell(path_name, path)
    found = find_shell(raw)
    if found is None:
        raise ToolError(f"{raw} is not installed here (choose one of the installed shells: {', '.join(available_shells())}, or posix / power_shell).")
    return found


def with_shells(tool: Tool, setting: str = "auto") -> Tool:
    """A command tool as a model is offered it: told which shells are here, and which one it gets when it names none."""
    properties = tool.parameters.get("properties", {})
    if "shell" not in properties:
        return tool
    default = default_shell(setting)
    default_name = {"bash": "posix", "pwsh": "power_shell", "powershell": "power_shell", "sh": "posix"}.get(default.kind, default.kind)
    description = properties["shell"]["description"].format(default=default_name, setting=setting or "auto")
    updated = {**properties, "shell": {**properties["shell"], "description": description}}
    return replace(tool, description=tool.description.format(default=default_name), parameters={**tool.parameters, "properties": updated})


def spawn(argv: list[str], cwd: str, *, stdin: bool) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env={**os.environ, **_ENV},
            start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    except OSError as exc:
        raise ToolError(f"Could not start the command: {exc.strerror or exc}") from None


def kill_tree(proc: subprocess.Popen[bytes], *, grace: float = 2.0) -> None:
    """Stop ``proc`` and everything it started: politely, then not."""
    if os.name == "nt":
        if proc.poll() is None:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(grace)
            if sig == signal.SIGTERM:
                # The shell is gone; what it left behind in its group goes too.
                os.killpg(proc.pid, signal.SIGKILL)
            return
        except subprocess.TimeoutExpired:
            continue
        except (ProcessLookupError, PermissionError):
            return


class Capture:
    """A command's output as it comes, read on a thread of its own; unread output past the limit loses its middle."""

    def __init__(self, stream: Any, limit: int = CAPTURE_LIMIT) -> None:
        self.limit = limit
        self.lock = threading.Lock()
        self.head = ""
        self.tail = ""
        self.dropped = 0
        self.thread = threading.Thread(target=self._pump, args=(stream,), daemon=True)
        self.thread.start()

    def _pump(self, stream: Any) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            while chunk := stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536):
                self._add(decoder.decode(chunk))
        except (OSError, ValueError):
            pass
        self._add(decoder.decode(b"", final=True))

    def _add(self, text: str) -> None:
        if not text:
            return
        with self.lock:
            if len(self.head) < self.limit // 2:
                room = self.limit // 2 - len(self.head)
                self.head += text[:room]
                text = text[room:]
            self.tail += text
            over = len(self.tail) - self.limit // 2
            if over > 0:
                self.dropped += over
                self.tail = self.tail[over:]

    def take(self) -> str:
        """The output not read yet."""
        with self.lock:
            text = self.head + (f"\n…{self.dropped} characters dropped…\n" if self.dropped else "") + self.tail
            self.head, self.tail, self.dropped = "", "", 0
        return _ANSI.sub("", text)

    def finish(self, timeout: float = DRAIN_TIMEOUT) -> None:
        self.thread.join(timeout)


def _seconds(start: float) -> str:
    return f"{time.monotonic() - start:.1f}"


def _wait(proc: subprocess.Popen[bytes], deadline: float, cancel: threading.Event) -> None:
    while proc.poll() is None and time.monotonic() < deadline:
        if cancel.wait(0.05):
            return


def workdir(args: dict[str, Any], ctx: ToolContext) -> str:
    raw = string(args, "workdir", required=False)
    path = ctx.resolve(raw) if raw.strip() else ctx.workspace
    if not raw.strip():
        path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise ToolError(f"The working directory {path} does not exist.")
    return str(path)


# -- command sessions ------------------------------------------------------------ #
@dataclass
class Session:
    id: int
    owner: str
    command: str
    cwd: str
    proc: subprocess.Popen[bytes]
    capture: Capture
    shell: str = "sh"
    started_at: float = field(default_factory=time.time)
    timeout_ms: int = 600_000
    deadline: float = 0.0
    timed_out: bool = False
    timer: threading.Timer | None = field(default=None, repr=False)

    @property
    def running(self) -> bool:
        return self.proc.poll() is None

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "command": self.command,
            "cwd": self.cwd,
            "shell": self.shell,
            "started_at": self.started_at,
            "running": self.running,
            "exit_code": (TIMEOUT_EXIT_CODE if self.timed_out else self.proc.returncode) if not self.running else None,
            "timed_out": self.timed_out and not self.running,
            "timeout_ms": self.timeout_ms,
        }


class TerminalManager:
    """The background commands of every conversation, by session id."""

    def __init__(self, limit: int = MAX_SESSIONS) -> None:
        self.limit = limit
        self.lock = threading.Lock()
        self.sessions: dict[int, Session] = {}
        self.next_id = 1

    def _get(self, owner: str, session_id: int) -> Session:
        with self.lock:
            session = self.sessions.get(session_id)
        if session is None or session.owner != owner:
            raise ToolError(f"Unknown session ID {session_id}; it may have exited and been read already.")
        return session

    @staticmethod
    def _cancel_timer(session: Session) -> None:
        if session.timer is not None:
            session.timer.cancel()
            session.timer = None

    def _expire(self, session: Session) -> None:
        """Stop a command that reached the timeout it started with, background or not."""
        with self.lock:
            if self.sessions.get(session.id) is not session or not session.running:
                return
            session.timed_out = True
        kill_tree(session.proc, grace=1.0)

    def _report(self, session: Session, start: float, max_output_bytes: int) -> ToolResult:
        """What happened since the last look: the new output, and whether it still runs."""
        running = session.running
        timed_out = session.timed_out and not running
        if not running:
            session.capture.finish()
        output = session.capture.take()
        if running:
            state = f"Process running with session ID {session.id}"
        else:
            self._cancel_timer(session)
            code = TIMEOUT_EXIT_CODE if timed_out else session.proc.returncode
            state = f"Process exited with code {code}"
            with self.lock:
                if self.sessions.get(session.id) is session:
                    self.sessions.pop(session.id, None)
        note = f"command timed out after {session.timeout_ms} milliseconds\n" if timed_out else ""
        text = f"Wall time: {_seconds(start)} seconds\n{state}\nOutput:\n{clip(note + output, max_output_bytes)}"
        meta = {
            "session_id": session.id,
            "running": running,
            "cwd": session.cwd,
            "shell": session.shell,
            "command": session.command,
            "timeout_ms": session.timeout_ms,
            "timed_out": timed_out,
        }
        exit_code = None if running else (TIMEOUT_EXIT_CODE if timed_out else session.proc.returncode)
        return ToolResult(text, ok=running or exit_code == 0, exit_code=exit_code, meta=meta)

    def start(
        self,
        owner: str,
        command: str,
        cwd: str,
        yield_ms: int,
        cancel: threading.Event,
        shell: Shell | None = None,
        timeout_ms: int = 600_000,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ) -> ToolResult:
        with self.lock:
            live = [s for s in self.sessions.values() if s.running]
            if len(live) >= self.limit:
                raise ToolError(f"{self.limit} background commands are running already; stop one from the page (or Ctrl+C it with write_stdin) first.")
            session_id = self.next_id
            self.next_id += 1
        shell = shell or default_shell()
        start = time.monotonic()
        proc = spawn(shell.argv(command), cwd, stdin=True)
        assert proc.stdout is not None
        session = Session(session_id, owner, command, cwd, proc, Capture(proc.stdout), shell.kind)
        session.timeout_ms = max(1, timeout_ms)
        session.deadline = start + session.timeout_ms / 1000
        session.timer = threading.Timer(session.timeout_ms / 1000, self._expire, args=(session,))
        session.timer.daemon = True
        session.timer.start()
        with self.lock:
            self.sessions[session_id] = session
        _wait(proc, start + yield_ms / 1000, cancel)
        return self._report(session, start, max_output_bytes)

    def write(self, owner: str, session_id: int, chars: str, yield_ms: int, cancel: threading.Event, max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES) -> ToolResult:
        session = self._get(owner, session_id)
        start = time.monotonic()
        if len(chars) > MAX_STDIN_CHARS:
            raise ToolError(f"stdin input exceeds {MAX_STDIN_CHARS} characters.")
        if chars:
            if not session.running:
                raise ToolError(f"Session {session_id} has exited; its input is closed. Read its last output with empty chars.")
            if chars == "\x03":
                self._interrupt(session)
            else:
                try:
                    assert session.proc.stdin is not None
                    session.proc.stdin.write(chars.encode("utf-8"))
                    session.proc.stdin.flush()
                except (BrokenPipeError, OSError, ValueError):
                    raise ToolError(f"Session {session_id} no longer reads its input.") from None
        _wait(session.proc, start + yield_ms / 1000, cancel)
        return self._report(session, start, max_output_bytes)

    @staticmethod
    def _interrupt(session: Session) -> None:
        """Ctrl+C: SIGINT to the process group on POSIX; on Windows pipe children have no console, so stop the tree."""
        if os.name == "nt":
            kill_tree(session.proc)
            return
        try:
            os.killpg(session.proc.pid, signal.SIGINT)
        except ProcessLookupError:
            return
        except (PermissionError, OSError):
            try:
                session.proc.send_signal(signal.SIGINT)
            except (ProcessLookupError, OSError):
                pass

    def kill(self, owner: str, session_id: int) -> ToolResult:
        session = self._get(owner, session_id)
        self._cancel_timer(session)
        kill_tree(session.proc)
        session.capture.finish()
        with self.lock:
            self.sessions.pop(session_id, None)
        output = session.capture.take()
        return ToolResult(f"Session {session_id} stopped (exit code {session.proc.returncode}).\nOutput:\n{clip(output)}", meta={"session_id": session_id})

    def of(self, owner: str) -> list[dict[str, Any]]:
        with self.lock:
            return [s.view() for s in self.sessions.values() if s.owner == owner]

    def stop(self, owner: str, session_id: int) -> bool:
        """Stop a session from the page; False for one that is not this conversation's."""
        try:
            self.kill(owner, session_id)
        except ToolError:
            return False
        return True

    def end(self, owner: str) -> None:
        """Stop every existing session of a conversation, leaving other conversations alone."""
        with self.lock:
            ids = [s.id for s in self.sessions.values() if s.owner == owner]
        for session_id in ids:
            self.stop(owner, session_id)

    def close(self) -> None:
        with self.lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for session in sessions:
            kill_tree(session.proc, grace=0.5)
            self._cancel_timer(session)


def _terminals(ctx: ToolContext) -> TerminalManager:
    if ctx.terminals is None:
        raise ToolError("Background commands are not available here.")
    return ctx.terminals


def _session_id(args: dict[str, Any]) -> int:
    value = args.get("session_id")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ToolError("'session_id' must be the positive whole number exec_command returned.")
    return value


def run_exec_command(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    command = string(args, "cmd")
    cwd = workdir(args, ctx)
    shell = pick_shell(args, ctx)
    yield_ms = integer(args, "yield_time_ms", YIELD_MS, low=YIELD_MIN_MS, high=YIELD_MAX_MS)
    max_output_bytes = integer(args, "max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES, low=1, high=MAX_OUTPUT_BYTES)
    result = _terminals(ctx).start(ctx.conversation_id, command, cwd, yield_ms, ctx.cancel, shell, ctx.command_timeout_ms, max_output_bytes)
    result.meta["command"] = command
    return result


def run_write_stdin(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    chars = string(args, "chars", required=False)
    default = WRITE_YIELD_MS if chars else POLL_YIELD_MS
    yield_ms = integer(args, "yield_time_ms", default, low=YIELD_MIN_MS, high=YIELD_MAX_MS)
    max_output_bytes = integer(args, "max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES, low=1, high=MAX_OUTPUT_BYTES)
    return _terminals(ctx).write(ctx.conversation_id, _session_id(args), chars, yield_ms, ctx.cancel, max_output_bytes)


_WORKDIR = {
    "type": ["string", "null"],
    "maxLength": 4096,
    "description": "Working directory for the command, absolute or relative to the workspace. Defaults to the workspace.",
}
_SHELL = {
    "type": ["string", "null"],
    "enum": [*TOOL_SHELLS, None],
    "description": (
        'Shell to run it in: "posix" (bash, then sh), "bash", "sh" (exactly that shell), "power_shell" (pwsh, then powershell), '
        '"pwsh" (only pwsh), "powershell" (Windows PowerShell) or "cmd". Omit or null for Settings (now {default}, from playground.shell={setting}).'
    ),
}
_MAX_OUTPUT = {
    "type": ["integer", "null"],
    "minimum": 1,
    "maximum": MAX_OUTPUT_BYTES,
    "description": f"Characters of unread output this call returns, keeping the head and the tail. Defaults to {DEFAULT_MAX_OUTPUT_BYTES}.",
}
_YIELD = {
    "type": ["integer", "null"],
    "minimum": YIELD_MIN_MS,
    "maximum": YIELD_MAX_MS,
    "description": f"How long to wait before returning (1 to {YIELD_MAX_MS} ms). Defaults to {{default}} ms.",
}

EXEC_COMMAND = Tool(
    name="exec_command",
    group="terminal",
    description=(
        "Run a shell command, in {default} unless `shell` says otherwise. If it finishes within yield_time_ms (default 10000 ms), "
        "return its exit code and output; otherwise it keeps running as a background session and returns a session_id. "
        'Read its new output or type into it with write_stdin (chars "\\u0003" sends Ctrl+C). Stopping a reply leaves a running command '
        "running in the background. Every command, background included, is stopped after the command timeout set in Settings "
        "(default 10 minutes from its start; no tool argument changes it)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "cmd": {"type": "string", "minLength": 1, "description": "The command line to run."},
            "shell": _SHELL,
            "yield_time_ms": {**_YIELD, "description": _YIELD["description"].format(default=YIELD_MS)},
            "max_output_bytes": _MAX_OUTPUT,
            "workdir": _WORKDIR,
        },
        "required": ["cmd"],
        "additionalProperties": False,
    },
    run=run_exec_command,
    permission=lambda args, ctx: Permission("command"),
)

WRITE_STDIN = Tool(
    name="write_stdin",
    group="terminal",
    description=(
        "Interact with a live exec_command session, then wait for output. Empty or null chars only waits and reads (default 5000 ms); "
        'non-empty chars types into stdin and waits (default 250 ms). Send exactly "\\u0003" (Ctrl+C) to interrupt the command '
        "(SIGINT to its process group on POSIX; on Windows pipe sessions it stops the command and its processes). "
        "Returns new output and either session_id (still running) or an exit code (finished, and the session is gone)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "session_id": {"type": "integer", "minimum": 1, "description": "The session ID exec_command returned."},
            "chars": {
                "type": ["string", "null"],
                "maxLength": MAX_STDIN_CHARS,
                "description": 'What to type, with \\n for Enter, or "\\u0003" for Ctrl+C. Empty or null to only read new output.',
            },
            "yield_time_ms": {
                "type": ["integer", "null"],
                "minimum": YIELD_MIN_MS,
                "maximum": YIELD_MAX_MS,
                "description": f"How long to wait for output, 1 to {YIELD_MAX_MS} ms. Default {WRITE_YIELD_MS} ms after writing, {POLL_YIELD_MS} ms when only reading.",
            },
            "max_output_bytes": _MAX_OUTPUT,
        },
        "required": ["session_id", "chars", "yield_time_ms", "max_output_bytes"],
        "additionalProperties": False,
    },
    run=run_write_stdin,
    permission=lambda args, ctx: Permission("command") if isinstance(args.get("chars"), str) and args["chars"] else None,
)
