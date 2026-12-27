"""Build every service once. The API and the command line both start here."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hoshimi.core.agent.runtime import AgentRuntime
from hoshimi.core.config import Settings, load_settings
from hoshimi.core.conversations import ConversationStore
from hoshimi.core.credentials import collect_provider_accounts
from hoshimi.core.credits import CHECKIN_FILE_NAME, CheckinStore, CreditsService
from hoshimi.core.db import DB_FILE_NAME, Database
from hoshimi.core.login import LoginManager
from hoshimi.core.modelsdev import MODELSDEV
from hoshimi.core.net.client import NetworkClient
from hoshimi.core.paths import config_file_path, default_data_dir
from hoshimi.core.probe import PROBE_FILE_NAME, ProbeStore
from hoshimi.core.refresh import Refresher
from hoshimi.core.registry import Registry, build_registry
from hoshimi.core.startup import Readiness, StartupProgress
from hoshimi.core.stats import STATS_FILE_NAME, StatsStore
from hoshimi.core.updates import UpdateChecker

logger = logging.getLogger(__name__)


@dataclass
class Services:
    """Everything a command or a request handler needs.

    ``settings`` is the effective configuration (config file + CLI overrides), ``registry``
    owns provider HTTP clients and the enabled providers, ``db`` is the one
    ``hoshimi.db`` connection the stores below share, ``probe`` holds the last
    availability verdict per model, ``stats`` counts what the gateway served
    (and, through ``stats.live``, what it is serving right now),
    ``refresher`` renews credentials on a timer, ``updates`` asks PyPI
    whether a newer release exists, ``conversations`` keeps the
    Playground's conversations, and ``agent`` its tools' background commands
    and approvals.

    Built directly (tests, embedders), every store keeps its rows in memory.
    """

    settings: Settings
    registry: Registry
    # In-memory stand-ins until the history store is open: a start that has to
    # rebuild a large file replaces them from its own thread, so a request that
    # arrives meanwhile reads an empty store rather than failing — and an
    # endpoint whose answer would be a lie before then waits on ``readiness``.
    db: Database | None = field(default_factory=Database)
    probe: ProbeStore = field(default_factory=ProbeStore)
    stats: StatsStore = field(default_factory=StatsStore)
    refresher: Refresher | None = None
    credits: CreditsService | None = None
    login: LoginManager | None = None
    updates: UpdateChecker | None = None
    conversations: ConversationStore = field(default_factory=ConversationStore)
    agent: AgentRuntime = field(default_factory=AgentRuntime)
    # What the start-up is doing, and what is usable yet. A page reads both so it
    # can show a level for a long rebuild and work with what does not need it.
    startup: StartupProgress = field(default_factory=StartupProgress)
    readiness: Readiness = field(default_factory=Readiness)
    history_opened: threading.Event = field(default_factory=threading.Event)
    """Set once the history store is open or its opening has failed, so a waiting request wakes either way."""

    def __post_init__(self) -> None:
        MODELSDEV.network = self.settings.network
        if self.readiness.database:
            # A directly-built Services is already open; nothing should wait on it.
            self.history_opened.set()
        if self.stats is not None:
            self.stats.auto_clean = self.settings.stats_auto_clean
            self.stats.keep_days = self.settings.stats_keep_days
        if self.updates is not None:
            self.updates.network = self.settings.network
        self.registry.scope_models_by_provider = self.settings.scope_models_by_provider
        self.registry.balance_reader = (
            lambda pid: self.credits.balance_snapshot(pid)[0] if self.credits is not None and self.settings.scope_models_by_provider else []
        )

    @property
    def data_dir(self) -> Path:
        return default_data_dir()

    @property
    def config_path(self) -> Path:
        return config_file_path()

    def close(self) -> None:
        if self.refresher is not None:
            self.refresher.stop()
        if self.credits is not None:
            self.credits.stop()
            if hasattr(self.credits, "stop_balances"):
                self.credits.stop_balances()
        if self.login is not None:
            self.login.close()
        if self.updates is not None:
            self.updates.stop()
        self.agent.close()
        self.registry.close()
        # Writes are batched; whatever the last second counted lands now. Then
        # the database closes — a second close (the lifespan and the serve
        # command both close) is a no-op.
        if self.stats is not None:
            self.stats.close()
        if self.probe is not None:
            self.probe.close()
        if self.db is not None:
            self.db.close()

    def wait_for_history(self, timeout: float | None = None) -> bool:
        """Block until the history store is open; ``False`` when it failed or timed out.

        A request that reads recorded history calls this rather than reading a
        store that is still being built. The wait is bounded so a broken file
        cannot hang a caller forever.
        """
        # An event, not a poll: a waiting request wakes the moment the store is
        # ready instead of spending its turn sleeping, and a failure wakes it
        # just as promptly so it can answer "not ready" rather than hang.
        if self.readiness.database:
            return True
        signalled = self.history_opened.wait(None if timeout is None else timeout)
        return bool(signalled and self.readiness.database)

    def apply_settings(self, settings: Settings) -> bool:
        """Adopt a new configuration: rebuild the lanes it actually moved.

        Returns whether the pool was rebuilt. A settings save must land in the
        running gateway, not only in the file — otherwise adding an account
        means restarting the process, which is a strange thing to ask of an
        operator who is already talking to the web UI.

        Two details make this a rebuild rather than a save:

        - *what counts as moved* is the input the pool is built from, not the
          whole file. A port change rebuilds nothing: a rebuild makes fresh
          :class:`Account` objects, and a fresh account has forgotten that its
          refresh token was refused and that it is out of rotation until a
          human logs in again. That memory is worth more than uniformity.
        - *every service holding this settings object* is re-pointed. The
          renewal timer and the login manager each persist through their own
          reference, so leaving one behind would have it write the previous
          configuration over the file the operator just edited.
        """
        before = pool_inputs(self.settings)
        after = pool_inputs(settings)
        self.settings = settings
        self.stats.auto_clean = settings.stats_auto_clean
        self.stats.keep_days = settings.stats_keep_days
        self.registry.scope_models_by_provider = settings.scope_models_by_provider
        MODELSDEV.network = settings.network
        if isinstance(self.registry.client, NetworkClient):
            self.registry.client.network = settings.network
        if self.refresher is not None:
            self.refresher.settings = settings
        if self.credits is not None:
            self.credits.settings = settings
        if self.login is not None:
            self.login.settings = settings
        if self.updates is not None:
            self.updates.network = settings.network
            # Switched on or off in the file: the timer follows without a restart.
            if settings.check_updates:
                self.updates.start()
            else:
                self.updates.stop()
        if before == after:
            return False
        self.registry.rebuild(
            after.accounts,
            after.options,
            default_model=settings.default_model,
            disabled=after.disabled,
        )
        if self.login is not None:
            self.login.bind_openai_rotation(self.registry)
        if isinstance(self.registry.client, NetworkClient):
            self.registry.client.network = settings.network
        return True


@dataclass(frozen=True)
class PoolInputs:
    """The inputs `build_registry` reads, as one comparable value."""

    accounts: dict[str, list[dict[str, Any]]]
    options: dict[str, dict[str, Any]]
    disabled: set[str]


def pool_inputs(settings: Settings) -> PoolInputs:
    """The configuration the provider pool is built from, as one comparable value.

    This is deliberately *not* the whole settings object: it is exactly what
    :func:`build_registry` consumes, so a save that moves anything else leaves
    the running pool — and the memory only it carries — alone.
    """
    accounts, options = collect_provider_accounts(settings)
    disabled = {pid for pid, cfg in settings.providers.items() if not cfg.enabled}
    return PoolInputs(accounts=accounts, options=options, disabled=disabled)


def build_services(settings: Settings | None = None, *, background: bool = False) -> Services:
    """Load this gateway's configuration and build the provider registry.

    Supplied ``settings`` already carry any command-line overrides; otherwise
    ``config.json`` is read from Hoshimi's data directory.

    ``background`` opens the history store on its own thread instead of before
    returning: that is what the server does, so a long rebuild does not hold the
    socket. A command or a test that wants the stores ready to read leaves it
    off and gets the old, blocking behaviour.
    """
    if settings is None:
        settings = load_settings()
    pool = pool_inputs(settings)
    registry = build_registry(
        pool.accounts,
        pool.options,
        default_model=settings.default_model,
        disabled=pool.disabled,
    )
    if isinstance(registry.client, NetworkClient):
        registry.client.network = settings.network

    def rebuild_after_login(login: LoginManager) -> None:
        """Adopt an account the moment a browser login files it in settings."""
        current = login.settings
        pool = pool_inputs(current)
        registry.rebuild(
            pool.accounts,
            pool.options,
            default_model=current.default_model,
            disabled=pool.disabled,
        )

        login.bind_openai_rotation(registry)

    data_dir = default_data_dir()
    refresher = Refresher(settings=settings, registry=registry)
    login = LoginManager(settings=settings, on_persist=rebuild_after_login, on_account_persist=refresher.credentials_updated)
    login.bind_openai_rotation(registry)
    # Everything above reads ``config.json`` and the network: the catalogue, the
    # channels, the settings and a sign-in all work without the history store.
    # Opening it is the one long step (an upgrade rebuilds a large file once),
    # so it is the one step that runs on its own thread; the stores that read
    # recorded history are attached when it is ready.
    startup = StartupProgress()
    readiness = Readiness()
    services = Services(
        settings=settings,
        registry=registry,
        refresher=refresher,
        updates=UpdateChecker(network=settings.network),
        login=login,
        startup=startup,
        readiness=readiness,
    )
    open_history(services, data_dir, startup, readiness, wait=not background)
    return services


def open_history(services: Services, data_dir: Path, startup: StartupProgress, readiness: Readiness, *, wait: bool = False) -> threading.Thread | None:
    """Open the history store, on a thread of its own unless ``wait``.

    The connection, migration and first tidy of a large file is the only start-up
    step that can take minutes. Running it here — after the socket is bound —
    is what keeps the page answerable while it happens: the catalogue and the
    channels are already up, and the parts that need recorded history wait for
    ``readiness.database`` rather than failing.
    """
    # Only this path leaves the store unready: the in-memory stand-ins answer
    # what they can, and history endpoints wait for the real file. The event is
    # cleared first: ``__post_init__`` set it for a directly-built Services, and
    # a waiter must not read that as "already open" and give up.
    services.history_opened.clear()
    readiness.database = False
    readiness.waiting_for = "the history store"

    def build() -> None:
        try:
            db = Database(data_dir / DB_FILE_NAME, progress=startup)
            # The stand-ins served requests while this ran; close them once the
            # real stores are built, so no request keeps writing to an in-memory
            # store the page has already been told is live.
            placeholder = (services.db, services.stats, services.probe)
            services.probe = ProbeStore(data_dir / PROBE_FILE_NAME, db=db)
            services.stats = StatsStore(data_dir / STATS_FILE_NAME, db=db, keep_days=services.settings.stats_keep_days, auto_clean=services.settings.stats_auto_clean)
            services.credits = CreditsService(settings=services.settings, registry=services.registry, store=CheckinStore(data_dir / CHECKIN_FILE_NAME, db=db))
            services.conversations = ConversationStore(db)
            services.db = db
            for store in placeholder:
                if store is not None and store is not db:
                    store.close()
        except Exception as exc:
            logger.exception("could not open the history store")
            readiness.waiting_for = f"the history store could not be opened: {exc}"
            startup.fail(Database.TASK, str(exc))
            services.history_opened.set()
            return
        readiness.database = True
        readiness.waiting_for = ""
        services.history_opened.set()

    if wait:
        build()
        return None
    thread = threading.Thread(target=build, name="hoshimi-history", daemon=True)
    thread.start()
    return thread
