"""App version, health and what the interface needs to know about this server."""

from fastapi import APIRouter, Request
from pydantic import Field

from hoshimi.api.deps import ServicesDep
from hoshimi.core.net.ports import is_loopback
from hoshimi.core.providers import real_account_count
from hoshimi.core.record import Record
from hoshimi.core.updates import UpdateStatus
from hoshimi.version import VERSION

router = APIRouter(prefix="/v1/app", tags=["app"])


class AppVersion(Record):
    version: str


class Health(Record):
    status: str
    auth_required: bool


class AppMeta(Record):
    version: str
    auth_required: bool
    model_api_key_configured: bool
    local: bool
    """True when this request comes from the server's own machine."""
    api_prefix: str
    data_dir: str
    config_path: str
    default_model: str | None
    providers: int
    accounts: int


class UpdateInfo(Record):
    """Whether PyPI lists a newer release than this server runs.

    ``checking`` until the first background check lands; ``failed`` when no
    check has succeeded yet (a later failure keeps the last good answer);
    ``disabled`` when ``server.check_updates`` is off. ``latest`` is the newest
    final release on PyPI, once known.
    """

    status: UpdateStatus
    current: str
    latest: str | None = None
    checked_at: float | None = None
    """Unix seconds of the last check that answered."""


@router.get("/version", operation_id="get_app_version")
def get_version() -> AppVersion:
    return AppVersion(version=VERSION)


@router.get("/health", operation_id="get_health")
def get_health(services: ServicesDep) -> Health:
    return Health(status="ok", auth_required=bool(services.settings.access_token))


class StartupTaskView(Record):
    """One step of the start, as the page draws it."""

    id: str
    label: str
    state: str
    done: float = 0.0
    total: float = 0.0
    fraction: float | None = None
    """How far along, or ``None`` for a step whose length is not known up front."""
    detail: str = ""
    message: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0


class StartupReport(Record):
    """What the gateway is preparing, and what is usable while it does."""

    ready: bool = False
    """Every step is done or has failed; nothing left to wait for."""
    database_ready: bool = False
    """The history store is open: recorded history, conversations and stats answer."""
    waiting_for: str = ""
    started_at: float = 0.0
    tasks: list[StartupTaskView] = Field(default_factory=list)


@router.get("/startup", operation_id="get_startup")
def get_startup_report(services: ServicesDep) -> StartupReport:
    """How the start is going — readable before the database is.

    This endpoint deliberately depends on nothing that waits: it is how a page
    learns that an upgrade is rebuilding the file, and it has to answer while
    that is true.
    """
    snapshot = services.startup.snapshot()
    return StartupReport(
        ready=snapshot["ready"],
        database_ready=services.readiness.database,
        waiting_for=snapshot["waiting_for"] or services.readiness.waiting_for,
        started_at=snapshot["started_at"],
        tasks=[StartupTaskView(**task) for task in snapshot["tasks"]],
    )


@router.get("/update", operation_id="get_app_update")
def get_update(services: ServicesDep) -> UpdateInfo:
    checker = services.updates
    if checker is None or not services.settings.check_updates:
        return UpdateInfo(status="disabled", current=VERSION)
    state = checker.state
    return UpdateInfo(status=state.status, current=state.current, latest=state.latest, checked_at=state.checked_at)


@router.get("/meta", operation_id="get_app_meta")
def get_meta(request: Request, services: ServicesDep) -> AppMeta:
    client = request.client.host if request.client else ""
    accounts = sum(
        real_account_count(provider) for provider in services.registry.providers.values()
    )
    return AppMeta(
        version=VERSION,
        auth_required=bool(services.settings.access_token),
        model_api_key_configured=bool(services.settings.model_api_key),
        local=bool(client) and (is_loopback(client) or client == "testclient"),
        api_prefix=getattr(request.app.state, "api_prefix", "") or "",
        data_dir=str(services.data_dir),
        config_path=str(services.config_path),
        default_model=services.settings.default_model,
        providers=len(services.registry.providers),
        accounts=accounts,
    )
