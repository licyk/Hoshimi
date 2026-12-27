"""Tool-authenticated Playground routes: chat on the shared inference path, and kept conversations.

A conversation is a tree of messages (see :mod:`hoshimi.core.conversations`).
Sending, editing and retrying all add messages and stream the reply as
Server-Sent Events, one JSON object per event (see
:func:`hoshimi.api.playground.event`); everything a model is sent is put
together on the server (:class:`hoshimi.api.playground.PlaygroundRunner`).

A reply (and a compaction) works in the background (see
:mod:`hoshimi.core.agent.runs`): the stream only follows it, so a page that
leaves, or opens another conversation, does not stop it. ``/events`` follows
the reply under way from its start, ``/stop`` stops it, and a conversation
says whether a reply runs in it (``running``) and whether one of its tool
calls waits for an answer (``waiting``).
"""

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Generator, Iterator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from hoshimi.api.deps import ServicesDep
from hoshimi.api.errors import ERROR_RESPONSES
from hoshimi.api.playground import PlaygroundRunner, encode, event
from hoshimi.api.routers.chat import chat_completion
from hoshimi.api.routers.models import ModelList, list_models
from hoshimi.core.agent.approval import approval_mode
from hoshimi.core.agent.runs import Run
from hoshimi.core.context import Services
from hoshimi.core.conversations import AttachmentInfo, ChatMessage, Conversation
from hoshimi.core.errors import ConflictError, NotFoundError, ValidationError
from hoshimi.core.record import Record

router = APIRouter(prefix="/v1/playground", tags=["playground"])
router.add_api_route("/models", list_models, methods=["GET"], response_model=ModelList, operation_id="list_playground_models")

SSE_RESPONSES: dict[int | str, dict[str, Any]] = {200: {"description": "The reply's events, as Server-Sent Events", "content": {"text/event-stream": {}}}, **ERROR_RESPONSES}

IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
TEXT_TYPES = {"application/json", "application/xml", "application/yaml", "application/x-yaml", "application/javascript", "application/x-sh", "application/sql", "application/toml"}


@router.post("/chat/completions", operation_id="create_playground_chat_completion")
def create_playground_chat_completion(
    services: ServicesDep,
    body: Annotated[dict[str, Any], Body(description="OpenAI Chat Completions request")],
) -> Any:
    """The Chat Completions route, filed under its own origin so a test from the web UI is not a client's call.

    The system prompt from Settings (``playground.system_prompt``) goes first,
    unless the request brings a system message of its own.
    """
    prompt = services.settings.playground_system_prompt
    messages = body.get("messages")
    if prompt and isinstance(messages, list) and not any(isinstance(m, dict) and m.get("role") in ("system", "developer") for m in messages):
        body = {**body, "messages": [{"role": "system", "content": prompt}, *messages]}
    return chat_completion(services, body, origin="playground")


# -- views ---------------------------------------------------------------------- #
class Notice(Record):
    """Something about how a reply was made: ``image-described`` (by ``model``), ``image-omitted``, ``image-refused`` (by ``model``),
    ``tools-unsupported`` (``model`` makes no tool calls), ``review-stopped`` (the reviewer denied ``name`` of its calls, and it was
    stopped), ``model-changed`` (a model or effort picked while the reply was running applies from its next model request:
    ``model`` is that model and ``name`` the effort level, empty for auto), or ``step-limit`` (kept on replies from before
    rounds of tool calls were unlimited: the reply spent its ``name`` rounds)."""

    kind: str
    name: str = ""
    model: str = ""


class AttachmentView(Record):
    id: str
    kind: Literal["image", "file"]
    name: str
    mime: str
    """The file's own type; a file is kept, and served, as its text."""
    size: int
    width: int | None = None
    height: int | None = None


class MessageView(Record):
    id: str
    parent_id: str | None
    """The message this one follows; None for the first. Siblings are the versions of one turn."""
    role: Literal["user", "assistant", "checkpoint"]
    """A ``checkpoint`` is the conversation compacted on the user's word: its ``content`` is the summary, its one step the compaction."""
    content: str
    model: str = ""
    effort: str = ""
    status: Literal["complete", "streaming", "stopped", "error"] = "complete"
    error: str = ""
    notices: list[Notice] = Field(default_factory=list)
    created_at: float
    attachments: list[AttachmentView] = Field(default_factory=list)
    reasoning: str = ""
    """What the model reasoned before it answered, for a model that shows it; empty otherwise."""
    reasoning_ms: int = 0
    """How long it reasoned, in milliseconds."""
    steps: list[dict[str, Any]] = Field(default_factory=list)
    """A reply that used tools, step by step: reasoning, text and tool calls in order (see :mod:`hoshimi.api.playground`); empty otherwise."""
    usage: dict[str, Any] = Field(default_factory=dict)
    """A reply's tokens: ``last`` (its last round's) and ``total`` (``input``, ``cached``, ``output``, ``reasoning``), ``rounds`` the station
    counted, and the ``context`` it ended with, by ``source`` (``usage`` as the station counted, or ``estimate``); empty when unknown."""
    duration_ms: int = 0
    """How long a reply worked, less the time it waited for approvals; 0 for one kept before this was counted."""
    waited_ms: int = 0
    """How long it waited for the user to approve calls."""
    finished_at: float = 0
    """Unix seconds it ended at; 0 while it streams, or for one kept before this was counted."""


class ConversationSummary(Record):
    id: str
    title: str
    """The first question until a model names it; then the generated or the user's own title."""
    title_state: Literal["", "provisional", "auto", "user"]
    model: str
    effort: str
    archived: bool
    temporary: bool
    branched_from: str
    """The conversation this one was branched from, if any."""
    approval: Literal["", "ask", "workspace", "review", "full"] = ""
    """When its tools ask first, and whom, as ``playground.approval``; empty: as Settings say."""
    created_at: float
    updated_at: float
    """Unix seconds of the last message, which orders the list."""
    running: bool = False
    """A reply (or a compaction) is working in it now, whether or not a page follows it (``/events``)."""
    waiting: bool = False
    """A tool call of the reply under way waits for the user's answer."""


class ConversationView(ConversationSummary):
    current_leaf: str
    """The last message of the path on screen."""
    messages: list[MessageView]
    """Every message of the tree, oldest first."""


class ConversationList(Record):
    conversations: list[ConversationSummary]


class ConversationCreate(Record):
    model: str = ""
    effort: str = ""
    title: str = ""
    temporary: bool = False
    approval: Literal["", "ask", "workspace", "review", "full", "auto"] = ""
    """As ``playground.approval``; ``auto`` is the old name of ``workspace``."""


class ConversationPatch(Record):
    """What to change; a field left out stays as it is. A title set here is the user's own, never replaced."""

    title: str | None = None
    model: str | None = None
    effort: str | None = None
    archived: bool | None = None
    current_leaf: str | None = None
    approval: Literal["", "ask", "workspace", "review", "full", "auto"] | None = None
    """When its tools ask first, and whom (from the next call on, even in a reply under way); empty: as Settings say. ``auto`` is the old name of ``workspace``."""


class MessageSend(Record):
    """A question after ``parent_id`` (None: the first). An edit is a question after the edited one's parent."""

    parent_id: str | None = None
    content: str = ""
    attachment_ids: list[str] = Field(default_factory=list)
    model: str = ""
    effort: str = ""


class Retry(Record):
    """Another reply to the same question; ``model`` and ``effort`` default to the ones it was answered with."""

    model: str = ""
    effort: str | None = None


class Branch(Record):
    message_id: str


class Approval(Record):
    """The user's answer to a call that waits: ``allow`` it, ``always`` allow this tool in this conversation, or ``deny`` it."""

    decision: Literal["allow", "always", "deny"]


class SteerSend(Record):
    content: str


class SteerView(Record):
    """A message queued for the reply under way; the reply's ``steer`` event with this ``id`` says the model read it."""

    id: str


class TerminalView(Record):
    """A background command a tool started for this conversation."""

    id: int
    command: str
    cwd: str
    shell: str = ""
    """The shell it runs in (``bash``, ``powershell``…)."""
    started_at: float
    running: bool
    exit_code: int | None = None
    timed_out: bool = False
    """True once a finished command was stopped for reaching its command timeout (its exit_code is 124)."""
    timeout_ms: int = 600_000
    """How long the command may run from its start before it is stopped."""


class TerminalList(Record):
    terminals: list[TerminalView]


class Compact(Record):
    instructions: str = ""
    """What the summary should pay particular attention to."""


class TokenCounts(Record):
    input: int = 0
    """Prompt tokens, cached ones among them."""
    cached: int = 0
    output: int = 0
    """Completion tokens, reasoning among them."""
    reasoning: int = 0


class CompactionSummary(Record):
    tokens_before: int = 0
    tokens_after: int = 0
    at: float = 0
    trigger: str = ""


class ContextView(Record):
    """How full the conversation on screen is, against its model's window, and what its replies took."""

    model: str
    provider: str = ""
    effort: str = ""
    window: int
    """The model's context window, in tokens."""
    window_source: Literal["catalog", "default", "learned"]
    """``catalog``: the model's listing; ``default``: none known, the gateway's guess; ``learned``: what a station said in refusing a longer request."""
    limit: int
    """Where the conversation is compacted."""
    headroom: int
    """The room kept for a reply."""
    used: int
    """What the next request takes, near enough."""
    used_source: Literal["usage", "estimate"]
    auto_compact: bool
    last: TokenCounts
    """The last round a station counted."""
    totals: TokenCounts
    """Every round of every reply on the path."""
    rounds: int
    replies: int
    compactions: int
    """Compactions on the path."""
    last_compaction: CompactionSummary | None = None
    last_duration_ms: int = 0
    total_duration_ms: int = 0
    running_since: float | None = None
    """Unix seconds a reply (or a compaction) has been working since; None when none is."""
    tools: list[str] = Field(default_factory=list)
    approval: str = ""


class Session(Record):
    """The conversation open last, so the Playground can return to it; None for a new one."""

    conversation_id: str | None = None


def _attachment(a: AttachmentInfo) -> AttachmentView:
    return AttachmentView(id=a.id, kind=a.kind, name=a.name, mime=a.mime, size=a.size, width=a.width, height=a.height)


def _message(m: ChatMessage) -> MessageView:
    return MessageView(
        id=m.id,
        parent_id=m.parent_id,
        role=m.role,
        content=m.content,
        model=m.model,
        effort=m.effort,
        status=m.status,
        error=m.error,
        notices=[Notice(**{k: v for k, v in n.items() if k in ("kind", "name", "model")}) for n in m.notices if isinstance(n, dict) and n.get("kind")],
        created_at=m.created_at,
        attachments=[_attachment(a) for a in m.attachments],
        reasoning=m.reasoning,
        reasoning_ms=m.reasoning_ms,
        steps=m.steps,
        usage=m.usage,
        duration_ms=m.duration_ms,
        waited_ms=m.waited_ms,
        finished_at=m.finished_at,
    )


def _summary(services: Services, c: Conversation) -> ConversationSummary:
    return ConversationSummary(
        id=c.id,
        title=c.title,
        title_state=c.title_state,
        model=c.model,
        effort=c.effort,
        archived=c.archived,
        temporary=c.temporary,
        branched_from=c.branched_from,
        approval=approval_mode(c.approval),
        created_at=c.created_at,
        updated_at=c.updated_at,
        running=services.agent.runs.running(c.id),
        waiting=services.agent.approvals.waiting(c.id),
    )


def _view(services: Services, c: Conversation) -> ConversationView:
    return ConversationView(**_summary(services, c).model_dump(), current_leaf=c.current_leaf, messages=[_message(m) for m in c.messages])


def _conversation(services: Services, conversation_id: str) -> Conversation:
    conversation = services.conversations.get(conversation_id)
    if conversation is None:
        raise NotFoundError(f"No conversation '{conversation_id}'.")
    return conversation


def _model(services: Services, *candidates: str) -> str:
    model = next((c for c in candidates if c), "") or services.settings.default_model or services.registry.default_model or ""
    if not model:
        raise ValidationError("Choose a model first.")
    return model


PING = ": ping\n\n"
PING_SECONDS = 2.0
"""How long a reply may go without a line before it sends a comment: a page that went away is
found only by writing to it, and a tool that runs (or waits for approval) writes nothing."""


def _stream(events: Iterator[str], on_close: Callable[[], None] | None = None) -> StreamingResponse:
    """Events (encoded) as an SSE response that no proxy buffers.

    The events are read on a worker thread, one at a time, and the reader is
    closed as soon as the response ends (the page went away, or stopped
    reading). ``on_close`` is called first, so a read that waits gives up and
    lets it close. While no event comes, a comment goes out every
    :data:`PING_SECONDS`, so the server learns soon that the page is gone.
    """
    lines = _sse(events)
    lock = threading.Lock()
    done = object()

    def pull() -> Any:
        with lock:
            return next(lines, done)

    def close() -> None:
        with lock:
            lines.close()

    async def body() -> AsyncIterator[str]:
        pending: asyncio.Future[Any] | None = None
        try:
            while True:
                if pending is None:
                    pending = asyncio.ensure_future(run_in_threadpool(pull))
                finished, _ = await asyncio.wait({pending}, timeout=PING_SECONDS)
                if not finished:
                    yield PING
                    continue
                line, pending = pending.result(), None
                if line is done:
                    return
                yield line
        finally:
            if on_close is not None:
                on_close()
            if pending is not None:
                # The read under way ends soon: it was let go.
                await asyncio.gather(pending, return_exceptions=True)
            await run_in_threadpool(close)

    return StreamingResponse(body(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _sse(events: Iterator[str]) -> Generator[str, None, None]:
    """Encoded events as Server-Sent Events, one to a ``data:`` line; closing this closes ``events``."""
    try:
        for payload in events:
            yield f"data: {payload}\n\n"
    finally:
        close = getattr(events, "close", None)
        if close is not None:
            close()


def _follow(run: Run, after: int = 0) -> StreamingResponse:
    """A run's events from the ``after``-th on, until it ends; a page that goes away stops reading, not the run."""
    follower = run.follow(after)
    return _stream(follower, follower.release)


def _closing(services: Services) -> Callable[[dict[str, Any] | None], dict[str, Any] | None]:
    """The last event of a run that ended without its own ``done``: its message as kept, or as last seen and stopped (a checkpoint taken back)."""

    def closing(last: dict[str, Any] | None) -> dict[str, Any] | None:
        if last is None:
            return None
        kept = services.conversations.message(str(last.get("id") or ""))
        return {"type": "done", "message": _message(kept).model_dump() if kept is not None else {**last, "status": "stopped"}}

    return closing


def _start(services: Services, conversation_id: str, kind: str, events: Iterator[dict[str, Any]], cancel: threading.Event) -> Run:
    """Run ``events`` in the background. A reply that ends with no page following it names its conversation, as the page would have asked."""

    def after(run: Run, followed: bool) -> None:
        if kind == "reply" and not followed and run.done is not None and run.done.get("status") == "complete":
            PlaygroundRunner(services).title(conversation_id)

    return services.agent.runs.start(conversation_id, kind, _wired(events), cancel, closing=_closing(services), after=after, encode=encode)


def _free(services: Services, conversation_id: str) -> None:
    if services.agent.runs.running(conversation_id):
        raise ConflictError("A reply is running in this conversation; wait for it to end, or stop it.")


def _wired(events: Iterator[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Events with their messages in the shape the REST routes use; closing this closes the reply."""
    try:
        for item in events:
            yield _wire(item)
    finally:
        close = getattr(events, "close", None)
        if close is not None:
            close()


def _wire(item: dict[str, Any]) -> dict[str, Any]:
    """An event with its message in the shape the REST routes use."""
    message = item.get("message")
    if isinstance(message, ChatMessage):
        return {**item, "message": _message(message).model_dump()}
    return item


# -- conversations ---------------------------------------------------------------- #
@router.get("/conversations", operation_id="list_conversations")
def list_conversations(services: ServicesDep, archived: Annotated[bool, Query(description="The archive instead of the recent ones")] = False) -> ConversationList:
    """The kept conversations, the most recently used first; temporary ones are never listed."""
    return ConversationList(conversations=[_summary(services, c) for c in services.conversations.conversations(archived=archived)])


@router.post("/conversations", operation_id="create_conversation", status_code=201)
def create_conversation(services: ServicesDep, body: ConversationCreate) -> ConversationView:
    return _view(services, services.conversations.create(model=body.model, effort=body.effort, title=body.title, temporary=body.temporary, approval=body.approval))


@router.get("/conversations/{conversation_id}", operation_id="get_conversation", responses=ERROR_RESPONSES)
def get_conversation(services: ServicesDep, conversation_id: str) -> ConversationView:
    return _view(services, _conversation(services, conversation_id))


@router.patch("/conversations/{conversation_id}", operation_id="update_conversation", responses=ERROR_RESPONSES)
def update_conversation(services: ServicesDep, conversation_id: str, body: ConversationPatch) -> ConversationSummary:
    _conversation(services, conversation_id)
    try:
        conversation = services.conversations.update(
            conversation_id,
            title=body.title,
            model=body.model,
            effort=body.effort,
            archived=body.archived,
            current_leaf=body.current_leaf,
            approval=body.approval,
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    assert conversation is not None
    return _summary(services, conversation)


@router.delete("/conversations/{conversation_id}", operation_id="delete_conversation", status_code=204, responses=ERROR_RESPONSES)
def delete_conversation(services: ServicesDep, conversation_id: str) -> Response:
    _conversation(services, conversation_id)
    # Its reply stops (and settles) before its messages go.
    services.agent.end(conversation_id)
    if not services.conversations.delete(conversation_id):
        raise NotFoundError(f"No conversation '{conversation_id}'.")
    return Response(status_code=204)


@router.post("/conversations/{conversation_id}/messages", operation_id="send_conversation_message", responses=SSE_RESPONSES)
def send_message(services: ServicesDep, conversation_id: str, body: MessageSend) -> StreamingResponse:
    """Add a question after ``parent_id`` and stream the reply.

    Events, in order: ``user`` (the question as kept), ``assistant`` (the
    reply as filed), then any of ``stage``, ``notice``, ``reasoning`` and
    ``delta``, and last ``done`` (the reply as kept, with how it ended).
    """
    conversation = _conversation(services, conversation_id)
    if not body.content.strip() and not body.attachment_ids:
        raise ValidationError("Write a message or attach a file.")
    _free(services, conversation_id)
    model = _model(services, body.model, conversation.model)
    try:
        question = services.conversations.add_message(conversation_id, body.parent_id, "user", body.content, attachment_ids=body.attachment_ids)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    assert question is not None
    services.conversations.update(conversation_id, model=model, effort=body.effort)
    runner = PlaygroundRunner(services)
    cancel = threading.Event()

    def events() -> Any:
        yield event("user", message=question)
        yield from runner.reply(conversation_id, question.id, model=model, effort=body.effort, cancel=cancel)

    return _follow(_start(services, conversation_id, "reply", events(), cancel))


@router.post("/conversations/{conversation_id}/messages/{message_id}/retry", operation_id="retry_conversation_message", responses=SSE_RESPONSES)
def retry_message(services: ServicesDep, conversation_id: str, message_id: str, body: Retry) -> StreamingResponse:
    """Another reply beside ``message_id`` (a reply), or a first one to it (a question left unanswered); events as for a send."""
    conversation = _conversation(services, conversation_id)
    message = services.conversations.message(message_id)
    if message is None or message.conversation_id != conversation_id:
        raise NotFoundError(f"No message '{message_id}' in this conversation.")
    question = message.id if message.role == "user" else message.parent_id
    if question is None:
        raise ValidationError("This reply answers nothing to retry.")
    _free(services, conversation_id)
    replied = message.role == "assistant"
    model = _model(services, body.model, message.model if replied else "", conversation.model)
    effort = body.effort if body.effort is not None else (message.effort if replied else conversation.effort)
    runner = PlaygroundRunner(services)
    cancel = threading.Event()
    return _follow(_start(services, conversation_id, "reply", runner.reply(conversation_id, question, model=model, effort=effort, cancel=cancel), cancel))


@router.post("/conversations/{conversation_id}/approvals/{call_id}", operation_id="answer_tool_approval", status_code=204, responses=ERROR_RESPONSES)
def answer_approval(services: ServicesDep, conversation_id: str, call_id: str, body: Approval) -> Response:
    """Answer a tool call that waits for approval in a streaming reply."""
    _conversation(services, conversation_id)
    if not services.agent.approvals.answer(conversation_id, call_id, body.decision):
        raise NotFoundError(f"No call '{call_id}' waits for approval.")
    return Response(status_code=204)


@router.post("/conversations/{conversation_id}/steer", operation_id="steer_conversation_reply", status_code=202, responses=ERROR_RESPONSES)
def steer_reply(services: ServicesDep, conversation_id: str, body: SteerSend) -> SteerView:
    """Send a message to the reply under way (one with tools), for the model to read at its next round.

    409 when no reply takes one: none runs, it has no tools, or it has just
    ended; send the message as a message of its own then.
    """
    _conversation(services, conversation_id)
    if not body.content.strip():
        raise ValidationError("Write a message.")
    steer = services.agent.steering.push(conversation_id, body.content)
    if steer is None:
        raise ConflictError("No reply is running that can take a message now; send it as a new message.")
    return SteerView(id=steer.id)


@router.post("/conversations/{conversation_id}/compact", operation_id="compact_conversation", responses=SSE_RESPONSES)
def compact_conversation(services: ServicesDep, conversation_id: str, body: Compact) -> StreamingResponse:
    """Compact the conversation on screen now: a model summarises it, and from then on is sent the summary in its place.

    Events: ``checkpoint`` (filed, while the summary is written) and ``done``
    (kept; with ``status`` ``error`` it was not, and the conversation is as it
    was). 409 while a reply is running; 400 when there is nothing to compact.
    """
    _conversation(services, conversation_id)
    _free(services, conversation_id)
    cancel = threading.Event()
    events = PlaygroundRunner(services).compact(conversation_id, instructions=body.instructions, cancel=cancel)
    return _follow(_start(services, conversation_id, "compaction", events, cancel))


@router.get("/conversations/{conversation_id}/events", operation_id="follow_conversation_reply", responses=SSE_RESPONSES)
def follow_reply(services: ServicesDep, conversation_id: str, after: Annotated[int, Query(ge=0, description="Skip this many events from the start")] = 0) -> StreamingResponse:
    """Follow the reply (or compaction) working in the conversation, from its first event (or the ``after``-th), as its send did.

    404 when none runs: it has ended, and the conversation holds it as kept.
    """
    _conversation(services, conversation_id)
    run = services.agent.runs.get(conversation_id)
    if run is None:
        raise NotFoundError("No reply is running in this conversation.")
    return _follow(run, after)


@router.post("/conversations/{conversation_id}/stop", operation_id="stop_conversation_reply", status_code=204, responses=ERROR_RESPONSES)
def stop_reply(services: ServicesDep, conversation_id: str) -> Response:
    """Stop the reply (or compaction) working in the conversation; it settles as stopped, and its followers get its ``done``. Nothing running is no error."""
    _conversation(services, conversation_id)
    services.agent.runs.stop(conversation_id)
    return Response(status_code=204)


@router.get("/conversations/{conversation_id}/context", operation_id="get_conversation_context", responses=ERROR_RESPONSES)
def get_conversation_context(services: ServicesDep, conversation_id: str) -> ContextView:
    """How full the conversation on screen is against its model's context window, what it has taken, and how long its replies worked."""
    _conversation(services, conversation_id)
    return ContextView(**PlaygroundRunner(services).context_view(conversation_id))


@router.get("/conversations/{conversation_id}/terminals", operation_id="list_conversation_terminals", responses=ERROR_RESPONSES)
def list_terminals(services: ServicesDep, conversation_id: str) -> TerminalList:
    """The background commands this conversation's tools started, running or exited and not yet read."""
    _conversation(services, conversation_id)
    return TerminalList(terminals=[TerminalView(**t) for t in services.agent.terminals.of(conversation_id)])


@router.delete("/conversations/{conversation_id}/terminals", operation_id="stop_conversation_terminals", status_code=204, responses=ERROR_RESPONSES)
def stop_terminals(services: ServicesDep, conversation_id: str) -> Response:
    """Stop all existing background commands of this conversation, including their child processes."""
    _conversation(services, conversation_id)
    services.agent.terminals.end(conversation_id)
    return Response(status_code=204)


@router.delete("/conversations/{conversation_id}/terminals/{session_id}", operation_id="stop_conversation_terminal", status_code=204, responses=ERROR_RESPONSES)
def stop_terminal(services: ServicesDep, conversation_id: str, session_id: int) -> Response:
    """Stop a background command, and everything it started."""
    _conversation(services, conversation_id)
    if not services.agent.terminals.stop(conversation_id, session_id):
        raise NotFoundError(f"No background command {session_id} in this conversation.")
    return Response(status_code=204)


@router.get("/conversations/{conversation_id}/messages/{message_id}/request", operation_id="get_conversation_message_request", responses=ERROR_RESPONSES)
def get_message_request(services: ServicesDep, conversation_id: str, message_id: str) -> dict[str, Any]:
    """The Chat Completions request behind a reply, as the gateway sent it (for "Copy as API request")."""
    _conversation(services, conversation_id)
    return PlaygroundRunner(services).request(conversation_id, message_id)


@router.post("/conversations/{conversation_id}/branch", operation_id="branch_conversation", status_code=201, responses=ERROR_RESPONSES)
def branch_conversation(services: ServicesDep, conversation_id: str, body: Branch) -> ConversationView:
    """A new conversation holding this one's path up to ``message_id``."""
    _conversation(services, conversation_id)
    try:
        branch = services.conversations.branch(conversation_id, body.message_id)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    assert branch is not None
    return _view(services, branch)


@router.post("/conversations/{conversation_id}/title", operation_id="title_conversation", responses=ERROR_RESPONSES)
def title_conversation(services: ServicesDep, conversation_id: str) -> ConversationSummary:
    """Have a model name the conversation after its first exchange; a user's own title is kept. Waits for the model."""
    _conversation(services, conversation_id)
    conversation = PlaygroundRunner(services).title(conversation_id)
    assert conversation is not None
    return _summary(services, conversation)


# -- attachments -------------------------------------------------------------------- #
@router.post("/attachments", operation_id="upload_attachment", status_code=201, responses=ERROR_RESPONSES)
async def upload_attachment(
    services: ServicesDep,
    request: Request,
    name: Annotated[str, Query(description="The file's name")],
    type: Annotated[str, Query(description="The file's own type, when the body is its extracted text (a PDF)")] = "",
    width: int | None = None,
    height: int | None = None,
) -> AttachmentView:
    """The request body is the file: an image (PNG, JPEG, WebP or GIF) as itself, any other file as its UTF-8 text."""
    data = await request.body()
    if not data:
        raise ValidationError("The file is empty.")
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type in IMAGE_TYPES:
        info = services.conversations.add_attachment(kind="image", name=name, mime=content_type, data=data, width=width, height=height)
    elif content_type.startswith("text/") or content_type in TEXT_TYPES:
        text = data.decode("utf-8", errors="replace")
        info = services.conversations.add_attachment(kind="file", name=name, mime=type or content_type, data=data, text=text)
    else:
        raise ValidationError(f"Files of type '{content_type or 'unknown'}' cannot be read; send an image, or a file as text.")
    return _attachment(info)


@router.get("/attachments/{attachment_id}", operation_id="get_attachment", responses=ERROR_RESPONSES)
def get_attachment(services: ServicesDep, attachment_id: str) -> Response:
    """An image as itself, a file as its text."""
    attachment = services.conversations.attachment(attachment_id)
    if attachment is None:
        raise NotFoundError(f"No attachment '{attachment_id}'.")
    media_type = attachment.mime if attachment.kind == "image" else "text/plain; charset=utf-8"
    return Response(content=attachment.data, media_type=media_type, headers={"Cache-Control": "private, max-age=86400"})


@router.delete("/attachments/{attachment_id}", operation_id="delete_attachment", status_code=204, responses=ERROR_RESPONSES)
def delete_attachment(services: ServicesDep, attachment_id: str) -> Response:
    """Take back an attachment before it is sent; one a message carries stays."""
    if services.conversations.attachment(attachment_id) is None:
        raise NotFoundError(f"No attachment '{attachment_id}'.")
    if not services.conversations.delete_attachment(attachment_id):
        raise ValidationError("This attachment belongs to a sent message.")
    return Response(status_code=204)


# -- session ------------------------------------------------------------------------ #
@router.get("/session", operation_id="get_playground_session")
def get_session(services: ServicesDep) -> Session:
    return Session(conversation_id=services.conversations.session())


@router.put("/session", operation_id="set_playground_session", responses=ERROR_RESPONSES)
def set_session(services: ServicesDep, body: Session) -> Session:
    if body.conversation_id is not None and services.conversations.get(body.conversation_id) is None:
        raise ValidationError(f"No conversation '{body.conversation_id}' to open.")
    services.conversations.set_session(body.conversation_id)
    return Session(conversation_id=services.conversations.session())
