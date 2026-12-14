"""What the pool remembers between searches: which key was just refused, which engine is cooling down and until when.

Ported from hanafubuki-agent ``engines/runtime.rs``, minus the on-disk store: a gateway restarts rarely enough, and a
cooldown lost on restart costs one failed call at worst.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from hoshimi.core.web.backoff import COOLDOWN_SECONDS, SERP_BOT_WALL_SECONDS, FailureClass
from hoshimi.core.web.engines import ALL as ALL_ENGINES
from hoshimi.core.web.engines import Engine, facts
from hoshimi.core.web.options import SearchOptions


@dataclass
class EngineStats:
    calls: int = 0
    successes: int = 0
    empty: int = 0
    failures: int = 0
    last_failure: FailureClass | None = None
    total_milliseconds: int = 0


@dataclass
class _Cooldown:
    until: float
    kind: FailureClass

    def active(self, now: float) -> bool:
        return self.until > now


@dataclass
class _State:
    keys: tuple[str, ...] = ()
    next_key: int = 0
    engine_cooldown: _Cooldown | None = None
    key_cooldowns: dict[int, _Cooldown] = field(default_factory=dict)
    stats: EngineStats = field(default_factory=EngineStats)


@dataclass(frozen=True)
class EngineDiagnostic:
    """What is known of one engine right now: whether it can be asked, and why not."""

    engine: Engine
    enabled: bool
    credentials_available: bool
    cooling_down: bool
    cooling_keys: int
    cooldown_reason: FailureClass | None
    statistics: EngineStats


class Cooldown(Exception):
    """The engine (or every key it has) is cooling down; asking it now would only waste the call."""


class EngineRuntime:
    """The engines' keys, cooldowns and statistics, shared by every search the pool runs."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._state: dict[Engine, _State] = {}
        self._clock = clock

    def _get(self, engine: Engine) -> _State:
        state = self._state.get(engine)
        if state is None:
            state = self._state[engine] = _State()
        return state

    def sync(self, options: SearchOptions) -> None:
        """Take the keys Settings now names for each engine; a key no longer named is forgotten."""
        with self._lock:
            for engine in ALL_ENGINES:
                keys = options.keys_for(engine)
                if engine not in self._state and not keys:
                    continue
                state = self._get(engine)
                state.keys = keys
                if state.next_key >= max(len(state.keys), 1):
                    state.next_key = 0
                state.key_cooldowns = {index: cooldown for index, cooldown in state.key_cooldowns.items() if index < len(state.keys)}

    def attempts(self, engine: Engine, options: SearchOptions) -> list[tuple[int, str]]:
        """``[(key index, key)]`` to try, in order, for one call; an engine with no key has one empty attempt.

        Keyed engines rotate: the key after the last one used goes first, and a key that is cooling down is left out.
        Raises :class:`Cooldown` when the engine has nothing left to try, which is not a failure to report.
        """
        with self._lock:
            state = self._get(engine)
            state.keys = options.keys_for(engine)
            now = self._clock()
            if state.engine_cooldown is not None and state.engine_cooldown.active(now):
                raise Cooldown(f"{engine.value} is cooling down ({state.engine_cooldown.kind.value})")
            if not state.keys:
                if facts(engine).keyless:
                    return [(0, "")]
                raise Cooldown(f"{engine.value} has no key")
            count = len(state.keys)
            order: list[tuple[int, str]] = []
            for offset in range(count):
                index = (state.next_key + offset) % count
                cooldown = state.key_cooldowns.get(index)
                if cooldown is not None and cooldown.active(now):
                    continue
                order.append((index, state.keys[index]))
            if order:
                state.next_key = (order[0][0] + 1) % count
            if not order:
                raise Cooldown(f"{engine.value} has no key that is not cooling down")
            return order

    def record(self, engine: Engine, key_index: int, elapsed: float, succeeded: bool, *, empty: bool = False, failure: FailureClass | None = None) -> None:
        """Record one attempt: its time, whether it answered, and whether it refused, for how long.

        A refusal is remembered against the class (quota 45 minutes, bot wall 60 s, region a day), and a bot wall on
        a SERP engine takes every other SERP engine with it for ten minutes: they are scrapes behind the same wall.
        """
        with self._lock:
            state = self._get(engine)
            state.stats.calls += 1
            state.stats.total_milliseconds += max(0, int(elapsed * 1000))
            if succeeded:
                if empty:
                    state.stats.empty += 1
                else:
                    state.stats.successes += 1
                # A working key clears what was held against it, briefly: the engine answered.
                state.key_cooldowns.pop(key_index, None)
                return
            state.stats.failures += 1
            if failure is not None:
                state.stats.last_failure = failure
            if failure is None or failure is FailureClass.TRANSIENT or failure is FailureClass.UNKNOWN:
                return
            now = self._clock()
            seconds = _cooldown_for(failure, engine)
            if seconds is None:
                return
            cooldown = _Cooldown(until=now + seconds, kind=failure)
            if failure is FailureClass.BOT_WALL and facts(engine).serp:
                for other in self._state:
                    if facts(other).serp:
                        self._state[other].engine_cooldown = _Cooldown(until=now + SERP_BOT_WALL_SECONDS, kind=failure)
            if not state.keys or failure in (FailureClass.REGION, FailureClass.BOT_WALL):
                state.engine_cooldown = cooldown
            else:
                state.key_cooldowns[key_index] = cooldown

    def diagnostics(self, options: SearchOptions) -> list[EngineDiagnostic]:
        """What each engine's state is, for a caller that wants to show or test it."""
        with self._lock:
            now = self._clock()
            out: list[EngineDiagnostic] = []
            for engine in ALL_ENGINES:
                state = self._state.get(engine)
                if state is None:
                    continue
                engine_cooldown = state.engine_cooldown
                out.append(
                    EngineDiagnostic(
                        engine=engine,
                        enabled=options.enabled(engine),
                        credentials_available=facts(engine).keyless or bool(options.keys_for(engine)),
                        cooling_down=engine_cooldown is not None and engine_cooldown.active(now),
                        cooling_keys=sum(1 for cooldown in state.key_cooldowns.values() if cooldown.active(now)),
                        cooldown_reason=engine_cooldown.kind if engine_cooldown is not None and engine_cooldown.active(now) else None,
                        statistics=state.stats,
                    )
                )
            return out


def _cooldown_for(kind: FailureClass, engine: Engine) -> float | None:
    if kind is FailureClass.BOT_WALL and facts(engine).serp:
        return float(SERP_BOT_WALL_SECONDS)
    return COOLDOWN_SECONDS[kind]
