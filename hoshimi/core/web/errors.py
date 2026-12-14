"""What an engine says when it will not answer with results."""

from __future__ import annotations

from hoshimi.core.web.backoff import FailureClass


class EngineRefused(Exception):
    """One engine refused, or answered something that is not results. Carries how to treat the refusal."""

    def __init__(self, kind: FailureClass, message: str, *, seconds: float | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.seconds = seconds
