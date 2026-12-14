"""One search: the chain of engines, what each answered, and what to say about the ones that did not.

Ported from hanafubuki-agent ``service/routing.rs`` (``execute``/``merge_engine``) and ``service/mod.rs`` (the cache).
The chain is walked until one engine answers with results; every engine that refused or came back empty is
remembered in ``failures``, so the pool's answer can say "these two were tried and refused" rather than pretend
the search had one option. A search where no engine answered returns no results and the failures, not an error:
"everyone is cooling down just now" is an answer a model can act on.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from hoshimi.core.net.policy import NetworkPolicy
from hoshimi.core.web.backoff import FailureClass
from hoshimi.core.web.engines import Engine
from hoshimi.core.web.normalize import SearchResult
from hoshimi.core.web.options import SearchOptions
from hoshimi.core.web.providers import EngineRefused, search_one
from hoshimi.core.web.runtime import Cooldown, EngineRuntime


@dataclass(frozen=True)
class Failure:
    """One engine that did not answer with results: which it was, and what went wrong."""

    engine: Engine
    reason: str
    kind: FailureClass


@dataclass
class SearchOutcome:
    """What one search found, which engines were tried, and which were left out or refused."""

    query: str
    results: list[SearchResult] = field(default_factory=list)
    providers: list[Engine] = field(default_factory=list)
    failures: list[Failure] = field(default_factory=list)
    cache_hit: bool = False


@dataclass
class SearchCache:
    """Answers kept for a few minutes by (query, count, engines in the pool)."""

    ttl_seconds: float = 0.0
    _entries: dict[tuple[str, int, tuple[Engine, ...]], tuple[float, SearchOutcome]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _clock: Any = time.monotonic

    def get(self, key: tuple[str, int, tuple[Engine, ...]]) -> SearchOutcome | None:
        if self.ttl_seconds <= 0:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            saved_at, outcome = entry
            if self._clock() - saved_at > self.ttl_seconds:
                del self._entries[key]
                return None
            return outcome

    def put(self, key: tuple[str, int, tuple[Engine, ...]], outcome: SearchOutcome) -> None:
        if self.ttl_seconds <= 0:
            return
        with self._lock:
            # Keep the cache small: an entry per query is a few kilobytes, and this is a single-operator gateway.
            if len(self._entries) >= 128:
                oldest = min(self._entries, key=lambda k: self._entries[k][0])
                self._entries.pop(oldest, None)
            self._entries[key] = (self._clock(), outcome)


class WebSearchService:
    """The engine pool: options, what it remembers of each engine, and the last few answers."""

    def __init__(self, runtime: EngineRuntime | None = None, cache: SearchCache | None = None) -> None:
        self.runtime = runtime or EngineRuntime()
        self.cache = cache or SearchCache()

    def search(self, query: str, count: int, options: SearchOptions, *, transport: Any = None, network: NetworkPolicy | None = None) -> SearchOutcome:
        """Search ``query`` for up to ``count`` results with the engines ``options`` allows, in its order."""
        network = network or NetworkPolicy()
        self.runtime.sync(options)
        self.cache.ttl_seconds = options.cache_minutes * 60.0
        chain = options.pool(query)
        key = (query, count, chain)
        cached = self.cache.get(key)
        if cached is not None:
            return SearchOutcome(query=query, results=list(cached.results), providers=list(cached.providers), failures=list(cached.failures), cache_hit=True)
        outcome = SearchOutcome(query=query, providers=list(chain))
        for engine in chain:
            tried = self._try_engine(engine, query, count, options, outcome, transport=transport, network=network)
            if tried:
                break
        self.cache.put(key, outcome)
        return outcome

    def _try_engine(self, engine: Engine, query: str, count: int, options: SearchOptions, outcome: SearchOutcome, *, transport: Any, network: NetworkPolicy) -> bool:
        """Ask ``engine`` (rotating keys when it has several); record what happened; whether it answered with results."""
        try:
            attempts = self.runtime.attempts(engine, options)
        except Cooldown as exc:
            outcome.failures.append(Failure(engine=engine, reason=str(exc), kind=FailureClass.UNKNOWN))
            return False
        last: EngineRefused | None = None
        for index, key in attempts:
            started = time.monotonic()
            try:
                found = search_one(engine, query, count, options, key, transport=transport, network=network)
            except EngineRefused as exc:
                self.runtime.record(engine, index, time.monotonic() - started, False, failure=exc.kind)
                outcome.failures.append(Failure(engine=engine, reason=str(exc), kind=exc.kind))
                last = exc
                # A bad key is the key's problem, not the engine's: try the next key. Anything else, move on.
                if exc.kind is FailureClass.AUTH:
                    continue
                return False
            self.runtime.record(engine, index, time.monotonic() - started, True, empty=not found)
            if found:
                outcome.results = found
                return True
            outcome.failures.append(Failure(engine=engine, reason="no results", kind=FailureClass.UNKNOWN))
            return False
        if last is not None and len(attempts) > 1:
            outcome.failures.append(Failure(engine=engine, reason=f"all {len(attempts)} keys refused: {last}", kind=last.kind))
        return False


_SERVICE = WebSearchService()


def search_service() -> WebSearchService:
    """The gateway's one pool: its cooldowns and cache live as long as the process."""
    return _SERVICE


def reset_search_service() -> None:
    """Forget every cooldown and cached answer (tests start from a clean pool)."""
    _SERVICE.__init__()
