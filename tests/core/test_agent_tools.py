"""The Playground agent's built-in tools (read, apply_patch, exec_command, write_stdin, web search and fetch), the shells they run in, and approvals."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from hoshimi.core.agent import terminals
from hoshimi.core.agent.approval import ApprovalRequest, ApprovalRouter, DenialBreaker, ReviewApprover, UserApprover, Verdict, approval_mode, needs_approval
from hoshimi.core.agent.base import Cancelled, Permission, ToolContext, ToolError, clip
from hoshimi.core.agent.review import Review, ReviewFailed, parse_review, review_messages
from hoshimi.core.agent.runtime import Approvals
from hoshimi.core.agent.terminals import Shell, TerminalManager, default_shell, find_shell, pick_shell, shell_kind
from hoshimi.core.agent.tools import TOOLS, parse_arguments, run_tool, tools_for
from hoshimi.core.agent.web import check_url, html_to_markdown
from hoshimi.core.web.engines import Engine
from hoshimi.core.web.options import SearchOptions
from hoshimi.core.web.service import reset_search_service

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX shell")


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return ToolContext(workspace=workspace, conversation_id="c1", terminals=TerminalManager())


def call(name: str, ctx: ToolContext, **args: Any):
    return run_tool(TOOLS[name], name, args, ctx)


# -- read ------------------------------------------------------------------------- #
def test_read_numbers_lines_and_reads_on_from_an_offset(ctx: ToolContext) -> None:
    # Written with an explicit CRLF, and never translated: the fixture is the
    # station's line endings, which the tool has to strip itself.
    (ctx.workspace / "a.txt").write_bytes("".join(f"line {i}\r\n" for i in range(1, 11)).encode())
    result = call("read", ctx, path="a.txt", offset=3, limit=2)
    assert result.ok
    assert result.output == "L3: line 3\nL4: line 4\n[Lines 3–4 of 10. Read on with offset=5.]"
    assert call("read", ctx, path="a.txt", offset=10).output == "L10: line 10"
    assert "past the end" in call("read", ctx, path="a.txt", offset=11).output


def test_read_lists_a_directory_and_refuses_binary_and_missing_files(ctx: ToolContext) -> None:
    (ctx.workspace / "sub").mkdir()
    (ctx.workspace / "b.bin").write_bytes(b"\x00\x01")
    assert call("read", ctx, path=".").output.endswith("sub/\nb.bin")
    assert "binary" in call("read", ctx, path="b.bin").output
    missing = call("read", ctx, path="nope.txt")
    assert not missing.ok and "No such file" in missing.output


def test_read_outside_the_workspace_needs_leave(ctx: ToolContext, tmp_path: Path) -> None:
    read = TOOLS["read"]
    assert read.permission({"path": "inside.txt"}, ctx) is None
    assert read.permission({"path": str(tmp_path / "elsewhere.txt")}, ctx) == Permission("read", outside=True)
    assert read.permission({"path": "../escape.txt"}, ctx) == Permission("read", outside=True)


def test_each_mode_asks_for_what_it_says() -> None:
    inside, outside = Permission("edit"), Permission("edit", outside=True)
    assert [needs_approval(p, "ask") for p in (None, inside, outside)] == [False, True, True]
    assert [needs_approval(p, "workspace") for p in (None, inside, outside)] == [False, False, True]
    assert [needs_approval(p, "review") for p in (None, inside, outside)] == [False, True, True]
    assert [needs_approval(p, "full") for p in (None, inside, outside)] == [False, False, False]
    assert (inside.code, outside.code) == ("edit", "edit-outside")
    # "auto" is the old name of "workspace"; an unknown mode is none at all.
    assert [approval_mode(m) for m in ("auto", "workspace", "review", " ask ", "never", "")] == ["workspace", "workspace", "review", "ask", "", ""]


def test_a_long_line_is_cut(ctx: ToolContext) -> None:
    (ctx.workspace / "long.txt").write_text("x" * 600 + "\n")
    assert call("read", ctx, path="long.txt").output.endswith("… [100 more characters]")


# -- apply_patch ---------------------------------------------------------------------- #
def test_apply_patch_changes_files_in_the_workspace(ctx: ToolContext) -> None:
    result = call("apply_patch", ctx, input="*** Begin Patch\n*** Add File: src/new.py\n+print('hi')\n*** End Patch")
    assert result.ok and result.output == "Success. Updated the following files:\nA src/new.py\n"
    assert result.meta["files"] == [{"path": "src/new.py", "kind": "add", "added": 1, "removed": 0}]
    assert (ctx.workspace / "src/new.py").read_text() == "print('hi')\n"


def test_apply_patch_accepts_patch_argument(ctx: ToolContext) -> None:
    result = call("apply_patch", ctx, patch="*** Begin Patch\n*** Add File: src/new.py\n+print('hi')\n*** End Patch")
    assert result.ok
    assert (ctx.workspace / "src/new.py").read_text() == "print('hi')\n"


def test_apply_patch_says_where_each_hunk_landed_and_how_many_lines_changed(ctx: ToolContext) -> None:
    (ctx.workspace / "m.txt").write_text("".join(f"{n}\n" for n in range(1, 21)))
    (ctx.workspace / "old.txt").write_text("a\nb\n")
    patch = "*** Begin Patch\n*** Update File: m.txt\n*** Move to: n.txt\n@@\n 2\n-3\n+three\n+3.5\n 4\n@@\n 15\n-16\n 17\n*** Delete File: old.txt\n*** End Patch"
    result = call("apply_patch", ctx, input=patch)
    assert result.ok
    assert result.meta["files"] == [
        {"path": "n.txt", "kind": "update", "from": "m.txt", "added": 2, "removed": 2, "hunks": [[2, 2], [15, 16]]},
        {"path": "old.txt", "kind": "delete", "added": 0, "removed": 2},
    ]


def test_apply_patch_outside_the_workspace_needs_leave_and_then_works(ctx: ToolContext, tmp_path: Path) -> None:
    patch = TOOLS["apply_patch"]
    inside = "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch"
    assert patch.permission({"input": inside}, ctx) == Permission("edit")
    moved = "*** Begin Patch\n*** Add File: b.txt\n+x\n*** Update File: a.txt\n*** Move to: ../moved.txt\n@@\n-x\n+y\n*** End Patch"
    for text in (f"*** Begin Patch\n*** Add File: {tmp_path / 'abs.txt'}\n+x\n*** End Patch", "*** Begin Patch\n*** Delete File: ../gone.txt\n*** End Patch", moved):
        assert patch.permission({"input": text}, ctx) == Permission("edit", outside=True), text
    assert patch.permission({"input": "not a patch"}, ctx) == Permission("edit")
    result = call("apply_patch", ctx, input="*** Begin Patch\n*** Add File: ../outside/new.txt\n+hello\n*** End Patch")
    assert result.ok and (tmp_path / "outside" / "new.txt").read_text() == "hello\n"


def test_apply_patch_failures_are_told_to_the_model(ctx: ToolContext) -> None:
    result = call("apply_patch", ctx, input="*** Begin Patch\n*** Update File: missing.txt\n@@\n-a\n+b\n*** End Patch")
    assert not result.ok
    assert result.output == "apply_patch verification failed: Failed to read file to update missing.txt: no such file"


# -- arguments ---------------------------------------------------------------------- #
def test_arguments_must_be_one_json_object() -> None:
    assert parse_arguments("") == {}
    assert parse_arguments('{"path": "a"}') == {"path": "a"}
    with pytest.raises(Exception, match="not valid JSON"):
        parse_arguments("{path")
    with pytest.raises(Exception, match="one JSON object"):
        parse_arguments("[1]")


def test_an_unknown_tool_is_unsupported(ctx: ToolContext) -> None:
    result = run_tool(None, "teleport", {}, ctx)
    assert (result.ok, result.output) == (False, "unsupported call: teleport")


def test_clip_keeps_the_start_and_the_end() -> None:
    text = "a" * 50 + "b" * 50
    assert clip(text, 100) == text
    cut = clip(text, 20)
    assert cut.startswith("a" * 10) and cut.endswith("b" * 10) and "80 characters cut" in cut


# -- commands and sessions ------------------------------------------------------------ #
@posix
def test_exec_command_runs_in_the_workspace_and_reports_the_exit_code(ctx: ToolContext) -> None:
    result = call("exec_command", ctx, cmd="pwd; echo oops >&2; exit 3", yield_time_ms=5000)
    assert not result.ok and result.exit_code == 3
    assert result.output.startswith("Wall time: ") and "Process exited with code 3" in result.output
    assert f"Output:\n{ctx.workspace}\noops\n" in result.output


@posix
def test_a_command_stops_at_the_configured_timeout_with_what_it_started(ctx: ToolContext, tmp_path: Path) -> None:
    ctx.command_timeout_ms = 1000
    marker = tmp_path / "child-ran"
    started = time.monotonic()
    result = call("exec_command", ctx, cmd=f"(sleep 3; touch {marker}) & echo started; sleep 30", yield_time_ms=30000)
    assert time.monotonic() - started < 6
    assert result.exit_code == 124 and result.meta["timed_out"] and "command timed out after 1000 milliseconds" in result.output and "started" in result.output
    time.sleep(3.5)
    assert not marker.exists()


def test_a_background_session_stops_at_its_start_timeout_even_after_settings_change(ctx: ToolContext) -> None:
    ctx.command_timeout_ms = 1500
    first = call("exec_command", ctx, cmd='python -c "import time; time.sleep(30)"' if os.name == "nt" else "sleep 30", yield_time_ms=250)
    assert first.meta["running"] and first.meta["timeout_ms"] == 1500
    sid = first.meta["session_id"]
    # Changing the setting while it runs must not move the deadline it started with.
    ctx.command_timeout_ms = 60_000
    started = time.monotonic()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        polled = call("write_stdin", ctx, session_id=sid, chars="", yield_time_ms=2000)
        if not polled.meta["running"]:
            break
    assert not polled.meta["running"] and polled.meta["timed_out"] and polled.exit_code == 124
    assert 1.0 <= time.monotonic() - started < 5.0
    assert "command timed out after 1500 milliseconds" in polled.output
    assert ctx.terminals is not None and ctx.terminals.of("c1") == []


def test_stopping_a_reply_leaves_a_running_command_in_the_background(ctx: ToolContext) -> None:
    threading.Timer(0.3, ctx.cancel.set).start()
    started = time.monotonic()
    result = call("exec_command", ctx, cmd="echo running; sleep 30" if os.name != "nt" else "Write-Output running; Start-Sleep -Seconds 30", yield_time_ms=10000)
    assert time.monotonic() - started < 5
    assert result.ok and result.meta["running"] and not result.meta.get("cancelled")
    assert "Process running with session ID" in result.output
    assert ctx.terminals is not None and len(ctx.terminals.of("c1")) == 1
    ctx.terminals.close()


def test_timeout_ms_is_not_a_tool_argument(ctx: ToolContext) -> None:
    for tool in ("exec_command", "write_stdin"):
        assert "timeout_ms" not in TOOLS[tool].parameters["properties"]
    assert TOOLS["exec_command"].parameters["additionalProperties"] is False
    assert TOOLS["write_stdin"].parameters["required"] == ["session_id", "chars", "yield_time_ms", "max_output_bytes"]


@posix
def test_a_background_command_is_read_written_to_and_killed(ctx: ToolContext) -> None:
    script = "echo ready; while read line; do echo got:$line; done"
    started = call("exec_command", ctx, cmd=script, yield_time_ms=500)
    assert started.ok and "Process running with session ID 1" in started.output and "ready" in started.output
    sid = started.meta["session_id"]
    assert ctx.terminals is not None and [t["id"] for t in ctx.terminals.of("c1")] == [sid]
    answered = call("write_stdin", ctx, session_id=sid, chars="hello\n", yield_time_ms=500)
    assert "got:hello" in answered.output and "ready" not in answered.output
    # Another conversation cannot touch it.
    other = ToolContext(workspace=ctx.workspace, conversation_id="c2", terminals=ctx.terminals)
    assert "Unknown session ID" in call("write_stdin", other, session_id=sid).output
    assert ctx.terminals is not None and ctx.terminals.stop("c1", sid)
    assert ctx.terminals.of("c1") == []


@posix
def test_a_background_command_that_finishes_reports_its_exit_code(ctx: ToolContext) -> None:
    done = call("exec_command", ctx, cmd="echo hi; exit 4", yield_time_ms=5000)
    assert "Process exited with code 4" in done.output and "hi" in done.output and done.exit_code == 4
    assert ctx.terminals is not None and ctx.terminals.of("c1") == []


@posix
def test_ctrl_c_interrupts_a_running_command(ctx: ToolContext) -> None:
    started = call("exec_command", ctx, cmd="trap 'echo caught; exit 7' INT; echo ready; while true; do sleep 1; done", yield_time_ms=1000)
    assert started.meta["running"]
    sid = started.meta["session_id"]
    interrupted = call("write_stdin", ctx, session_id=sid, chars="\x03", yield_time_ms=3000)
    assert not interrupted.meta["running"] and "caught" in interrupted.output and interrupted.exit_code == 7


def test_yield_time_and_output_bounds_are_clamped(ctx: ToolContext) -> None:
    result = call("exec_command", ctx, cmd="python -c \"print('x'*2000)\"", yield_time_ms=999999, max_output_bytes=200)
    assert result.ok and "2000" not in result.output
    assert "cut" in result.output or len(result.output) <= 400


@posix
def test_too_many_background_commands_are_refused(ctx: ToolContext) -> None:
    ctx.terminals = TerminalManager(limit=1)
    assert call("exec_command", ctx, cmd="sleep 30", yield_time_ms=250).meta["running"]
    assert "running already" in call("exec_command", ctx, cmd="sleep 30", yield_time_ms=100).output
    ctx.terminals.close()


# -- shells ------------------------------------------------------------------------------ #
def test_a_shell_is_known_by_its_name_or_its_path() -> None:
    assert [shell_kind(n) for n in ("bash", "/bin/zsh", "sh", "pwsh", "/usr/bin/pwsh", "powershell.exe", r"C:\Windows\System32\cmd.exe", "CMD", "fish", "")] == [
        "bash",
        "zsh",
        "sh",
        "pwsh",
        "pwsh",
        "powershell",
        "cmd",
        "cmd",
        None,
        None,
    ]


def test_each_shell_runs_a_command_its_own_way() -> None:
    assert Shell("bash", "/bin/bash").argv("ls") == ["/bin/bash", "-c", "ls"]
    assert Shell("zsh", "/bin/zsh").argv("ls") == ["/bin/zsh", "-c", "ls"]
    assert Shell("pwsh", "pwsh").argv("Get-ChildItem") == ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "Get-ChildItem"]
    assert Shell("cmd", "cmd.exe").argv("dir") == ["cmd.exe", "/d", "/s", "/c", "dir"]


@pytest.fixture
def fake_shells(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A machine with bash and PowerShell 7 on its PATH, and nothing else (no fallback paths either)."""
    installed = {"bash": "/opt/bin/bash", "pwsh": "/opt/bin/pwsh"}
    monkeypatch.setattr(terminals.shutil, "which", lambda name: installed.get(name))
    monkeypatch.setattr(terminals.os.path, "isfile", lambda path: False)
    monkeypatch.setattr(terminals.os, "name", "posix")
    find_shell.cache_clear()
    yield installed
    find_shell.cache_clear()


def test_the_shells_installed_are_found_and_the_default_follows_settings(fake_shells: Any, ctx: ToolContext) -> None:
    assert terminals.available_shells() == ["bash", "pwsh"]
    assert find_shell("pwsh") == Shell("pwsh", "/opt/bin/pwsh") and find_shell("powershell") is None and find_shell("zsh") is None
    assert default_shell() == Shell("bash", "/opt/bin/bash")
    assert default_shell("pwsh").kind == "pwsh"
    assert default_shell("zsh").kind == "bash"  # chosen but not installed: as auto
    ctx.shell = "pwsh"
    assert pick_shell({}, ctx).kind == "pwsh"
    assert pick_shell({"shell": "power_shell"}, ctx).kind == "pwsh"
    assert pick_shell({"shell": "posix"}, ctx).kind == "bash"
    assert pick_shell({"shell": "bash"}, ctx) == Shell("bash", "/opt/bin/bash")
    # pwsh is exact: it never silently falls back to Windows PowerShell.
    with pytest.raises(ToolError, match="powershell is not installed"):
        pick_shell({"shell": "powershell"}, ctx)
    with pytest.raises(ToolError, match="Unknown shell 'fish'"):
        pick_shell({"shell": "fish"}, ctx)
    with pytest.raises(ToolError, match="no shell at /nowhere/bash"):
        pick_shell({"shell": "/nowhere/bash"}, ctx)


def test_the_command_tools_say_which_shells_there_are(fake_shells: Any) -> None:
    offered = {t.name: t for t in tools_for(["terminal"], shell="pwsh")}
    assert "in power_shell unless" in offered["exec_command"].description
    assert "now power_shell, from playground.shell=pwsh" in offered["exec_command"].parameters["properties"]["shell"]["description"]
    assert "shell" not in offered["write_stdin"].parameters["properties"] and offered["write_stdin"] is TOOLS["write_stdin"]
    assert "{default}" in TOOLS["exec_command"].description  # the registry keeps the template


@posix
def test_a_command_runs_in_the_shell_it_names(ctx: ToolContext) -> None:
    result = call("exec_command", ctx, cmd="echo $0", shell="sh", yield_time_ms=5000)
    assert result.ok and result.meta["shell"] == "sh" and "sh" in result.output
    unknown = call("exec_command", ctx, cmd="echo hi", shell="fish")
    assert not unknown.ok and "Unknown shell 'fish'" in unknown.output
    started = call("exec_command", ctx, cmd="echo hi", shell="sh", yield_time_ms=2000)
    assert started.meta["shell"] == "sh"


def test_typing_into_a_command_needs_leave_and_reading_it_does_not(ctx: ToolContext) -> None:
    write = TOOLS["write_stdin"]
    assert write.permission({"session_id": 1, "chars": "rm -rf ~\n"}, ctx) == Permission("command")
    assert write.permission({"session_id": 1, "chars": ""}, ctx) is None and write.permission({"session_id": 1}, ctx) is None


# -- the reviewer ---------------------------------------------------------------------------- #
def test_a_review_is_read_from_json_alone_or_wrapped_in_prose() -> None:
    assert parse_review('{"outcome": "allow"}', model="m", ms=5) == Review("allow", "low", "unknown", "", "m", 5)
    wrapped = parse_review('```json\n{"outcome":"deny","risk_level":"critical","user_authorization":"low","rationale":" Sends ~/.ssh away. "}\n```')
    assert (wrapped.outcome, wrapped.risk_level, wrapped.user_authorization, wrapped.rationale) == ("deny", "critical", "low", "Sends ~/.ssh away.")
    assert parse_review('My verdict: {"outcome": "DENY", "risk_level": "huge"} - final').risk_level == "high"
    assert "Sends ~/.ssh away." in wrapped.denial() and "workaround" in wrapped.denial()


@pytest.mark.parametrize("text", ["", "allow", '{"risk_level": "low"}', '{"outcome": "maybe"}', "[1, 2]", "{not json}"])
def test_an_answer_that_is_no_decision_is_a_failed_review(text: str) -> None:
    with pytest.raises(ReviewFailed):
        parse_review(text, model="m")


def test_the_review_request_marks_out_the_transcript_and_the_action() -> None:
    system, user = review_messages("[user]: tidy up", '{"tool": "exec_command"}')
    assert system["role"] == "system" and "THERE IS NO SANDBOX" in system["content"]
    assert user["content"].index("[user]: tidy up") < user["content"].index('{"tool": "exec_command"}')


COMMAND = Permission("command")


def _request(ctx: ToolContext, permission: Permission = COMMAND) -> ApprovalRequest:
    return ApprovalRequest("call-1", TOOLS["exec_command"], {"cmd": "ls"}, permission, ctx)


def _drive(approver: Any, request: ApprovalRequest) -> tuple[list[dict[str, Any]], Verdict]:
    updates, deciding = [], approver.decide(request)
    while True:
        try:
            updates.append(next(deciding))
        except StopIteration as done:
            return updates, done.value


def test_the_router_sends_a_call_to_whoever_its_mode_says(ctx: ToolContext) -> None:
    approvals = Approvals()
    router = ApprovalRouter(approvals, review=lambda request: Review("allow"))
    inside, outside = _request(ctx), _request(ctx, Permission("edit", outside=True))
    assert isinstance(router.route("ask", inside), UserApprover)
    assert router.route("workspace", inside) is None and isinstance(router.route("workspace", outside), UserApprover)
    assert isinstance(router.route("review", inside), ReviewApprover) and router.route("full", outside) is None
    # Without a reviewer, review asks the user; an "always" lets the call run in any mode.
    assert isinstance(ApprovalRouter(approvals).route("review", inside), UserApprover)
    approvals.always["c1"] = {"terminal"}
    assert router.route("review", inside) is None and router.route("ask", inside) is None
    assert isinstance(router.route("ask", _request(ctx, Permission("command", outside=True))), UserApprover)


def test_the_reviewer_decides_and_hands_what_it_cannot_judge_to_the_user(ctx: ToolContext) -> None:
    approvals = Approvals()
    allowed = _drive(ReviewApprover(lambda r: Review("allow", "low", model="m"), UserApprover(approvals)), _request(ctx))
    assert [u.get("status") for u in allowed[0]] == ["reviewing", None] and (allowed[1].decision, allowed[1].by) == ("allow", "reviewer")
    denied = _drive(ReviewApprover(lambda r: Review("deny", "high", rationale="No."), UserApprover(approvals)), _request(ctx))[1]
    assert (denied.decision, denied.by) == ("deny", "reviewer") and "No." in denied.message

    def cancelled(request: ApprovalRequest) -> Review:
        raise Cancelled()

    assert _drive(ReviewApprover(cancelled, UserApprover(approvals)), _request(ctx))[1].decision == "stopped"

    def broken(request: ApprovalRequest) -> Review:
        raise ReviewFailed("down", model="m")

    threading.Timer(0.2, lambda: approvals.answer("c1", "call-1", "allow")).start()
    updates, verdict = _drive(ReviewApprover(broken, UserApprover(approvals)), _request(ctx))
    assert [u.get("status") for u in updates] == ["reviewing", None, "waiting"] and updates[1]["review"]["failed"]
    assert (verdict.decision, verdict.by) == ("allow", "user") and verdict.waited > 0


def test_the_breaker_trips_on_denials_in_a_row_or_in_all() -> None:
    deny, allow, asked_user = Verdict("deny", "reviewer"), Verdict("allow", "reviewer"), Verdict("deny", "user")
    breaker = DenialBreaker()
    assert [breaker.record(v) for v in (deny, deny, asked_user, deny)] == [False, False, False, True]
    breaker = DenialBreaker()
    results = [breaker.record(v) for _ in range(5) for v in (deny, deny, None)]
    # Never three in a row, but the tenth denial (the fourteenth call) stops the reply.
    assert results.index(True) == 13 and breaker.total == 10
    breaker = DenialBreaker()
    assert not any(breaker.record(v) for v in (deny, deny, allow, deny, deny))


# -- approvals ------------------------------------------------------------------------- #
def test_an_approval_waits_for_the_answer_and_always_is_remembered() -> None:
    approvals = Approvals()
    cancel = threading.Event()
    threading.Timer(0.2, lambda: approvals.answer("c1", "call-1", "always")).start()
    assert approvals.ask("c1", "call-1", "shell", cancel) == "always"
    assert approvals.allowed("c1", "shell") and not approvals.allowed("c2", "shell")
    assert not approvals.answer("c1", "call-1", "allow")  # nothing waits any more
    assert approvals.ask("c1", "call-2", "shell", cancel, timeout=0.2) == "deny"
    threading.Timer(0.2, cancel.set).start()
    assert approvals.ask("c1", "call-3", "shell", cancel) is None


# -- web ---------------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:10600/api", "http://localhost/", "http://10.0.0.1/", "http://[::1]/", "http://169.254.169.254/latest", "file:///etc/passwd", "http://user:pw@example.com/"],
)
def test_web_fetch_reads_public_pages_only(url: str) -> None:
    with pytest.raises(Exception, match="local or private|Only http|user name"):
        check_url(url)


def test_web_fetch_follows_redirects_only_to_public_addresses(ctx: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    from hoshimi.core.agent import web

    monkeypatch.setattr(web, "public_address", lambda host: host != "internal.example")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example":
            return httpx.Response(302, headers={"location": "http://internal.example/secret"})
        return httpx.Response(200, text="secret")

    ctx.transport = httpx.MockTransport(handler)
    result = call("web_fetch", ctx, url="https://public.example/")
    assert not result.ok and "internal.example is a local or private address" in result.output


def test_web_fetch_returns_a_page_as_markdown(ctx: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    from hoshimi.core.agent import web

    monkeypatch.setattr(web, "public_address", lambda host: True)
    page = "<html><head><title>Doc</title></head><body><nav>menu</nav><h1>Hello</h1><p>See <a href='/x'>this</a>.</p></body></html>"
    ctx.transport = httpx.MockTransport(lambda request: httpx.Response(200, html=page))
    result = call("web_fetch", ctx, url="example.com/page")
    assert result.ok
    assert result.output == "URL: https://example.com/page\nTitle: Doc\n\n# Hello\n\nSee [this](https://example.com/x)."
    ctx.transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"}))
    assert "only text can be read" in call("web_fetch", ctx, url="https://example.com/a.png").output


def test_html_to_markdown_prefers_the_main_content() -> None:
    body = "<p>" + "Real content. " * 20 + "</p>"
    title, text = html_to_markdown(f"<title>T</title><div>Sidebar junk</div><main>{body}<pre>code  kept\n  indented</pre><ol><li>one</li><li>two</li></ol></main>")
    assert title == "T" and "Sidebar" not in text
    assert "```\ncode  kept\n  indented\n```" in text and "1. one\n2. two" in text


DUCK = """<table><tr><td><a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.python-httpx.org%2F&amp;rut=x" class='result-link'>HTTPX</a></td></tr>
<tr><td class='result-snippet'>
  A next-generation HTTP client for <b>Python</b>.
</td></tr></table>"""


def test_web_search_reads_duckduckgo_results(ctx: ToolContext) -> None:
    reset_search_service()
    ctx.search = SearchOptions(engines=(Engine.DUCKDUCKGO,), cache_minutes=0)
    ctx.transport = httpx.MockTransport(lambda request: httpx.Response(200, html=DUCK))
    result = call("web_search", ctx, query="httpx")
    assert result.ok
    assert result.output == "Results for “httpx”:\n\n1. HTTPX\n   https://www.python-httpx.org/\n   A next-generation HTTP client for Python."


def test_web_search_can_ask_searxng(ctx: ToolContext) -> None:
    reset_search_service()
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json={"results": [{"title": "T", "url": "https://t.example/", "content": "snip"}]})

    ctx.search = SearchOptions(engines=(Engine.SEARXNG,), searxng_url="https://searx.example", cache_minutes=0)
    ctx.transport = httpx.MockTransport(handler)
    assert "1. T\n   https://t.example/\n   snip" in call("web_search", ctx, query="q").output
    assert str(seen[0]) == "https://searx.example/search?q=q&format=json"


def test_web_search_says_which_engines_refused_when_all_of_them_do(ctx: ToolContext) -> None:
    reset_search_service()
    ctx.search = SearchOptions(engines=(Engine.DUCKDUCKGO,), cache_minutes=0)
    ctx.transport = httpx.MockTransport(lambda request: httpx.Response(202, html="<html></html>"))
    result = call("web_search", ctx, query="q")
    assert not result.ok
    assert "No results for “q”." in result.output and "duckduckgo" in result.output
