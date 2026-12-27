"""SQLite storage for what the gateway records: usage, check-in history, probe verdicts, conversations.

One file, ``hoshimi.db`` in the data directory, replaces the JSON stores that
used to be rewritten whole on every change (``stats.json``, ``checkin.json``,
``probe.json``). A JSON store costs a full rewrite per save and caps how much
history is affordable to keep; a table is appended to and pruned in place.

Configuration, credentials, ``eac-user.json``, ``server.json`` and the catalog
cache stay files on purpose: they are read or edited by hand and by other
programs, and none of them grows with traffic.

Standard library only. The schema moves forward through :data:`MIGRATIONS`,
numbered by ``PRAGMA user_version``; an entry is never edited once released.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from hoshimi.core.startup import StartupProgress

logger = logging.getLogger(__name__)

DB_FILE_NAME = "hoshimi.db"
"""The database file in the data directory."""

MEMORY = ":memory:"

RECLAIM_MIN_FILE_BYTES = 64 * 1024 * 1024
"""A file smaller than this is never rebuilt: the write lock is worth more than the pages."""
RECLAIM_MIN_FREE_BYTES = 32 * 1024 * 1024
"""And at least this much must be unused inside the file before a rebuild is worth its lock."""
RECLAIM_FREE_SHARE = 0.1
"""And the unused part must be at least this share of the live data, so a file that is mostly rows is left alone."""

_BUCKET_COLUMNS = """
        input          INTEGER NOT NULL DEFAULT 0,
        output         INTEGER NOT NULL DEFAULT 0,
        reasoning      INTEGER NOT NULL DEFAULT 0,
        cache_read     INTEGER NOT NULL DEFAULT 0,
        cache_write    INTEGER NOT NULL DEFAULT 0,
        calls          INTEGER NOT NULL DEFAULT 0,
        failed         INTEGER NOT NULL DEFAULT 0,
        no_usage       INTEGER NOT NULL DEFAULT 0,
        ttft_ms        INTEGER NOT NULL DEFAULT 0,
        ttft_count     INTEGER NOT NULL DEFAULT 0,
        decode_ms      INTEGER NOT NULL DEFAULT 0,
        decode_tokens  INTEGER NOT NULL DEFAULT 0,
        last_at        REAL    NOT NULL DEFAULT 0"""

# Each entry is one migration. Append only; never edit a released entry.
MIGRATIONS: list[str] = [
    # 1: usage (hoshimi.core.stats), check-in state and history (hoshimi.core.credits), probe verdicts (hoshimi.core.probe).
    f"""
    CREATE TABLE meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE calls (
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        id             TEXT    NOT NULL,
        ts             REAL    NOT NULL,
        at             TEXT    NOT NULL,
        model          TEXT    NOT NULL DEFAULT '',
        provider       TEXT    NOT NULL DEFAULT '',
        account        TEXT    NOT NULL DEFAULT '',
        origin         TEXT    NOT NULL DEFAULT 'chat',
        effort         TEXT    NOT NULL DEFAULT '',
        stream         INTEGER NOT NULL DEFAULT 0,
        ok             INTEGER NOT NULL DEFAULT 1,
        input          INTEGER NOT NULL DEFAULT 0,
        output         INTEGER NOT NULL DEFAULT 0,
        reasoning      INTEGER NOT NULL DEFAULT 0,
        cache_read     INTEGER NOT NULL DEFAULT 0,
        cache_write    INTEGER NOT NULL DEFAULT 0,
        ttft_ms        INTEGER,
        decode_ms      INTEGER NOT NULL DEFAULT 0,
        decode_tokens  INTEGER NOT NULL DEFAULT 0,
        tps            INTEGER,
        elapsed_ms     INTEGER,
        attempts       INTEGER NOT NULL DEFAULT 0,
        finish_reason  TEXT    NOT NULL DEFAULT '',
        error_code     TEXT    NOT NULL DEFAULT '',
        error_message  TEXT    NOT NULL DEFAULT '',
        no_usage       INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX calls_ts ON calls(ts);
    CREATE INDEX calls_model ON calls(model, seq);
    CREATE INDEX calls_provider ON calls(provider, account, seq);
    CREATE INDEX calls_origin ON calls(origin, seq);
    CREATE INDEX calls_failed ON calls(seq) WHERE ok = 0;
    CREATE TABLE usage_hourly (
        bucket_start   INTEGER NOT NULL,
        model          TEXT    NOT NULL,
        provider       TEXT    NOT NULL,
        account        TEXT    NOT NULL,
        origin         TEXT    NOT NULL,{_BUCKET_COLUMNS},
        PRIMARY KEY (bucket_start, model, provider, account, origin)
    ) WITHOUT ROWID;
    CREATE TABLE usage_daily (
        day            TEXT    NOT NULL,
        model          TEXT    NOT NULL,
        provider       TEXT    NOT NULL,
        account        TEXT    NOT NULL,
        origin         TEXT    NOT NULL,{_BUCKET_COLUMNS},
        PRIMARY KEY (day, model, provider, account, origin)
    ) WITHOUT ROWID;
    CREATE TABLE usage_hist_hourly (
        bucket_start   INTEGER NOT NULL,
        model          TEXT    NOT NULL,
        provider       TEXT    NOT NULL,
        account        TEXT    NOT NULL,
        origin         TEXT    NOT NULL,
        kind           TEXT    NOT NULL,
        bin            INTEGER NOT NULL,
        count          INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (bucket_start, model, provider, account, origin, kind, bin)
    ) WITHOUT ROWID;
    CREATE TABLE usage_hist_daily (
        day            TEXT    NOT NULL,
        model          TEXT    NOT NULL,
        provider       TEXT    NOT NULL,
        account        TEXT    NOT NULL,
        origin         TEXT    NOT NULL,
        kind           TEXT    NOT NULL,
        bin            INTEGER NOT NULL,
        count          INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, model, provider, account, origin, kind, bin)
    ) WITHOUT ROWID;
    CREATE TABLE lifetime (
        grp            TEXT    NOT NULL,
        name           TEXT    NOT NULL,
        input          INTEGER NOT NULL DEFAULT 0,
        output         INTEGER NOT NULL DEFAULT 0,
        reasoning      INTEGER NOT NULL DEFAULT 0,
        cache_read     INTEGER NOT NULL DEFAULT 0,
        cache_write    INTEGER NOT NULL DEFAULT 0,
        calls          INTEGER NOT NULL DEFAULT 0,
        failed         INTEGER NOT NULL DEFAULT 0,
        no_usage       INTEGER NOT NULL DEFAULT 0,
        last_at        REAL    NOT NULL DEFAULT 0,
        PRIMARY KEY (grp, name)
    ) WITHOUT ROWID;
    CREATE TABLE checkins (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        at             REAL    NOT NULL,
        date           TEXT    NOT NULL,
        provider       TEXT    NOT NULL,
        account        TEXT    NOT NULL,
        status         TEXT    NOT NULL,
        ok             INTEGER NOT NULL,
        credits        INTEGER NOT NULL DEFAULT 0,
        message        TEXT    NOT NULL DEFAULT ''
    );
    CREATE INDEX checkins_at ON checkins(at);
    CREATE INDEX checkins_provider ON checkins(provider, at);
    CREATE TABLE probe_results (
        model          TEXT PRIMARY KEY,
        result         TEXT NOT NULL
    );
    """,
    # 2: Playground conversations and their messages (hoshimi.core.conversations).
    """
    CREATE TABLE conversations (
        id             TEXT    PRIMARY KEY,
        title          TEXT    NOT NULL DEFAULT '',
        model          TEXT    NOT NULL DEFAULT '',
        effort         TEXT    NOT NULL DEFAULT '',
        archived       INTEGER NOT NULL DEFAULT 0,
        created_at     REAL    NOT NULL,
        updated_at     REAL    NOT NULL
    );
    CREATE INDEX conversations_recent ON conversations(archived, updated_at);
    CREATE TABLE conversation_messages (
        conversation_id TEXT    NOT NULL,
        position        INTEGER NOT NULL,
        role            TEXT    NOT NULL,
        content         TEXT    NOT NULL,
        model           TEXT    NOT NULL DEFAULT '',
        created_at      REAL    NOT NULL,
        PRIMARY KEY (conversation_id, position)
    ) WITHOUT ROWID;
    """,
    # 3: Playground conversations become trees (edits and retries are sibling messages), with
    # attachments, temporary conversations, generated titles and branches. Each message of a
    # version-2 conversation follows the one before it, so the list converts to a single path.
    """
    ALTER TABLE conversations ADD COLUMN current_leaf  TEXT    NOT NULL DEFAULT '';
    ALTER TABLE conversations ADD COLUMN temporary     INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE conversations ADD COLUMN title_state   TEXT    NOT NULL DEFAULT '';
    ALTER TABLE conversations ADD COLUMN branched_from TEXT    NOT NULL DEFAULT '';
    ALTER TABLE conversations ADD COLUMN branched_at   TEXT    NOT NULL DEFAULT '';
    CREATE TABLE chat_messages (
        id              TEXT    PRIMARY KEY,
        conversation_id TEXT    NOT NULL,
        parent_id       TEXT,
        role            TEXT    NOT NULL,
        content         TEXT    NOT NULL,
        model           TEXT    NOT NULL DEFAULT '',
        effort          TEXT    NOT NULL DEFAULT '',
        status          TEXT    NOT NULL DEFAULT 'complete',
        error           TEXT    NOT NULL DEFAULT '',
        notices         TEXT    NOT NULL DEFAULT '[]',
        created_at      REAL    NOT NULL
    );
    CREATE INDEX chat_messages_conversation ON chat_messages(conversation_id, created_at);
    CREATE INDEX chat_messages_parent ON chat_messages(parent_id);
    INSERT INTO chat_messages(id, conversation_id, parent_id, role, content, model, created_at)
        SELECT conversation_id || '-' || position, conversation_id,
               CASE WHEN position = 0 THEN NULL ELSE conversation_id || '-' || (position - 1) END,
               role, content, model, created_at
        FROM conversation_messages;
    UPDATE conversations SET
        current_leaf = COALESCE((SELECT conversation_id || '-' || MAX(position) FROM conversation_messages m WHERE m.conversation_id = conversations.id), ''),
        title_state = CASE WHEN title = '' THEN '' ELSE 'auto' END;
    DROP TABLE conversation_messages;
    CREATE TABLE attachments (
        id             TEXT    PRIMARY KEY,
        kind           TEXT    NOT NULL,
        name           TEXT    NOT NULL,
        mime           TEXT    NOT NULL,
        size           INTEGER NOT NULL,
        data           BLOB    NOT NULL,
        text           TEXT    NOT NULL DEFAULT '',
        description    TEXT    NOT NULL DEFAULT '',
        width          INTEGER,
        height         INTEGER,
        created_at     REAL    NOT NULL
    );
    CREATE TABLE message_attachments (
        message_id     TEXT    NOT NULL,
        attachment_id  TEXT    NOT NULL,
        position       INTEGER NOT NULL,
        PRIMARY KEY (message_id, position)
    ) WITHOUT ROWID;
    CREATE INDEX message_attachments_attachment ON message_attachments(attachment_id);
    """,
    # 4: what a reply reasoned before it answered, and for how long (a model that shows no reasoning keeps none).
    """
    ALTER TABLE chat_messages ADD COLUMN reasoning    TEXT    NOT NULL DEFAULT '';
    ALTER TABLE chat_messages ADD COLUMN reasoning_ms INTEGER NOT NULL DEFAULT 0;
    """,
    # 5: a reply's steps when it used tools (what it reasoned, said and called, in order), and the tools a conversation turned off
    # (tools_off and tools_on, 7, stay, unread: every conversation uses the tools Settings turns on).
    """
    ALTER TABLE chat_messages ADD COLUMN steps     TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE conversations ADD COLUMN tools_off TEXT NOT NULL DEFAULT '[]';
    """,
    # 6: a conversation whose tools run without asking, whatever the approval mode.
    """
    ALTER TABLE conversations ADD COLUMN full_access INTEGER NOT NULL DEFAULT 0;
    """,
    # 7: the tools a conversation turned on that Settings leaves off for new ones.
    """
    ALTER TABLE conversations ADD COLUMN tools_on TEXT NOT NULL DEFAULT '[]';
    """,
    # 8: a conversation's own approval mode (empty: Settings'), in place of full access alone; full_access stays, unread.
    """
    ALTER TABLE conversations ADD COLUMN approval TEXT NOT NULL DEFAULT '';
    UPDATE conversations SET approval = 'full' WHERE full_access = 1;
    """,
    # 9: a reply's token usage (its last round and all of them) and how long it worked; checkpoints (compacted context) as messages.
    """
    ALTER TABLE chat_messages ADD COLUMN usage       TEXT    NOT NULL DEFAULT '{}';
    ALTER TABLE chat_messages ADD COLUMN duration_ms INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE chat_messages ADD COLUMN waited_ms   INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE chat_messages ADD COLUMN finished_at REAL    NOT NULL DEFAULT 0;
    """,
    # 10: the approval mode "auto" (ask only outside the workspace) is called "workspace", now that "review" decides on its own.
    """
    UPDATE conversations SET approval = 'workspace' WHERE approval = 'auto';
    """,
    # 11: full call payloads, loaded separately from the usage list. Delete with their call.
    """
    CREATE TABLE call_traces (
        call_id TEXT PRIMARY KEY,
        payload BLOB NOT NULL
    );
    CREATE INDEX calls_id ON calls(id);
    CREATE TRIGGER calls_delete_trace AFTER DELETE ON calls
    BEGIN
        DELETE FROM call_traces WHERE call_id = OLD.id;
    END;
    """,
    # 12: large inline bodies (images inlined as data URLs, so far) are stored once by content hash and
    # referenced from every payload that carries them (hoshimi.core.call_trace.dedupe_trace).
    # A blob lives while any trace references it: call_trace_blobs rows go with their trace.
    """
    CREATE TABLE trace_blobs (
        id          TEXT PRIMARY KEY,
        mime        TEXT    NOT NULL,
        size        INTEGER NOT NULL,
        data        BLOB    NOT NULL,
        created_at  REAL    NOT NULL
    );
    CREATE TABLE call_trace_blobs (
        call_id     TEXT    NOT NULL,
        blob_id     TEXT    NOT NULL,
        PRIMARY KEY (call_id, blob_id)
    ) WITHOUT ROWID;
    CREATE INDEX call_trace_blobs_blob ON call_trace_blobs(blob_id);
    CREATE TRIGGER calls_delete_trace_blobs AFTER DELETE ON calls
    BEGIN
        DELETE FROM call_trace_blobs WHERE call_id = OLD.id;
    END;
    """,
    # 13: where a station's quota endpoint was found, so it is probed once and remembered
    # (hoshimi.core.quota_profiles). Keyed by origin and by the credential shape that
    # answered, so two accounts on one relay do not inherit each other's discovery.
    """
    CREATE TABLE quota_endpoints (
        origin     TEXT PRIMARY KEY,
        endpoint   TEXT    NOT NULL,
        found_at   REAL    NOT NULL
    );
    """,
    # 14: a counter bumped whenever a conversation's model or effort is set, so a reply
    # under way can tell a change made after it started from the values it started with.
    """
    ALTER TABLE conversations ADD COLUMN model_rev INTEGER NOT NULL DEFAULT 0;
    """,
]


class Database:
    """One shared connection guarded by a lock. Fine for a single local process.

    ``isolation_level=None`` leaves transactions to :meth:`transaction`: a
    statement outside one commits on its own, so nothing is left half-open by
    a caller that forgot to commit.
    """

    def __init__(self, path: Path | str = MEMORY, *, progress: StartupProgress | None = None) -> None:
        self.path: Path | str = Path(path) if str(path) != MEMORY else MEMORY
        # Where the opening steps report to: a rebuild of a large file and the
        # migrations that follow are the longest thing a start does, and the
        # console and the page both watch them.
        self._progress = progress
        if isinstance(self.path, Path):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._closed = False
        self._migrated = float(min(self.schema_version, len(MIGRATIONS)))
        with self._lock:
            # Freed pages go back to the file instead of waiting for a VACUUM that nothing
            # scheduled: a table that prunes in place must shrink in place, or the file
            # only ever grows. SQLite only honours the switch while the file is still empty —
            # and switching to WAL writes the header, so this must come *first*. An existing
            # file (every install before this one) is rebuilt once, here, at open: a VACUUM
            # on a 41 GB file is a long start, but it is the start the operator asked for by
            # upgrading, and it never has to happen again.
            self.created = self.schema_version == 0
            if not self.memory:
                self._begin("opening the history store")
                self._conn.execute("PRAGMA auto_vacuum = FULL")
                # 1 = FULL: freed pages are moved to the free list and the file is truncated.
                if not self.created and int(self._conn.execute("PRAGMA auto_vacuum").fetchone()[0]) != 1:
                    # The one long step of an upgrade: a copy of a large file,
                    # rewritten whole. The page is told before it starts.
                    self._say("rebuilding the file — this can take a while on a large one")
                    self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            # The command line may read the same file while a server writes it.
            self._conn.execute("PRAGMA busy_timeout=5000")
            self.migrate()
            self._finish("ready")

    TASK = "database"
    TASK_LABEL = "Preparing the history store"

    def _begin(self, detail: str) -> None:
        if self._progress is None:
            return
        self._progress.begin(self.TASK, total=float(len(MIGRATIONS)), detail=detail)

    def _say(self, detail: str) -> None:
        if self._progress is not None:
            self._progress.step(self.TASK, self._migrated, detail=detail)

    def _finish(self, detail: str) -> None:
        if self._progress is not None:
            self._progress.finish(self.TASK, detail=detail)

    @property
    def memory(self) -> bool:
        return self.path == MEMORY

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def schema_version(self) -> int:
        with self._lock:
            return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def migrate(self) -> None:
        with self._lock:
            current = self.schema_version
            if current > len(MIGRATIONS):
                logger.warning(
                    "%s was last used by a newer Hoshimi (database schema %d, this one knows %d); what it recorded may not show correctly", self.path, current, len(MIGRATIONS)
                )
            # A migration of a large history is not instant: each statement may
            # rewrite a table, so the count is reported as it goes rather than
            # after the whole set — which is what made the start look hung.
            self._migrated = float(min(current, len(MIGRATIONS)))
            if current < len(MIGRATIONS) and self._progress is not None:
                self._progress.begin(self.TASK, total=float(len(MIGRATIONS)), detail=f"applying {len(MIGRATIONS) - current} schema update(s)")
            for number, script in enumerate(MIGRATIONS, start=1):
                if number <= current:
                    continue
                self._conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
                self._migrated = float(number)
                self._say(f"schema {number} of {len(MIGRATIONS)}")

    @contextmanager
    def transaction(self, immediate: bool = False) -> Generator[sqlite3.Connection, None, None]:
        """One transaction on the shared connection; rolled back if the body raises.

        ``immediate`` takes the write lock at once: a transaction that reads
        before it writes, while another process may write the same rows, then
        waits for it instead of failing when it upgrades to a write.
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] | dict[str, Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def fetchone(self, sql: str, params: tuple[Any, ...] | list[Any] | dict[str, Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple[Any, ...] | list[Any] | dict[str, Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def close(self) -> None:
        """Close the connection; a second close is a no-op (shutdown paths overlap)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    def reclaim(self) -> bool:
        """Rebuild the file when it has grown past what its rows account for.

        ``auto_vacuum = FULL`` already truncates the file as rows are deleted,
        so this is not what keeps a pruned database small — it is for the
        pages that stay half-empty: a blob row rewritten in place, a page
        freed inside a b-tree page but not at its end. ``dbstat`` says how
        much of the file the rows really fill; a file more than
        :data:`RECLAIM_FREE_SHARE` larger than that is rebuilt. It takes a
        write lock for the duration and roughly doubles the disk footprint
        while it runs, so it is called on a timer, and only when it is worth
        it. False when nothing was done (in memory, or the file is compact).
        """
        with self._lock:
            if self._closed or self.memory:
                return False
            page_size = int(self._conn.execute("PRAGMA page_size").fetchone()[0])
            pages = int(self._conn.execute("PRAGMA page_count").fetchone()[0])
            file_bytes = pages * page_size
            if file_bytes < RECLAIM_MIN_FILE_BYTES:
                return False
            try:
                live = int(self._conn.execute("SELECT COALESCE(SUM(pgsize), 0) FROM dbstat").fetchone()[0])
            except sqlite3.Error:
                # dbstat is an optional compile-time module; without it, trust auto_vacuum alone.
                return False
            if file_bytes - live < RECLAIM_MIN_FREE_BYTES or file_bytes - live < live * RECLAIM_FREE_SHARE:
                return False
            try:
                self._conn.execute("VACUUM")
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as exc:
                logger.warning("could not reclaim space in %s: %s", self.path, exc)
                return False
            logger.info("Reclaimed %d bytes of unused space from %s", file_bytes - live, self.path)
            return True

    # -- meta ------------------------------------------------------------- #
    def get_meta(self, key: str) -> str | None:
        row = self.fetchone("SELECT value FROM meta WHERE key = ?", (key,))
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        self.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def get_json(self, key: str) -> Any:
        """A meta value stored as JSON; None when missing or unreadable."""
        raw = self.get_meta(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    def set_json(self, key: str, value: Any) -> None:
        self.set_meta(key, json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def open_store_database(path: Path | None, db: Database | None) -> tuple[Database, bool]:
    """The database a store should use, and whether the store owns (and must close) it.

    A shared ``db`` wins. Otherwise a store given the path of its old JSON
    file opens ``hoshimi.db`` beside it — so ``StatsStore(data_dir /
    "stats.json")`` still persists, and imports that file — and a store given
    nothing keeps its rows in memory, as the JSON stores did without a path.
    """
    if db is not None:
        return db, False
    if path is not None:
        return Database(path.with_name(DB_FILE_NAME)), True
    return Database(MEMORY), True


def retire_legacy_file(path: Path, suffix: str) -> Path | None:
    """Rename an imported (or unreadable) JSON store aside, so it is neither read again nor lost."""
    target = path.with_name(f"{path.name}.{suffix}")
    try:
        path.replace(target)
    except OSError as exc:
        logger.warning("could not rename %s to %s: %s", path, target, exc)
        return None
    return target
