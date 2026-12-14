"""FastAPI dependencies. Services come from ``app.state`` rather than a global locator."""

from typing import Annotated

from fastapi import Depends, HTTPException, Request

from hoshimi.core.context import Services
from hoshimi.core.startup import StartupProgress


def get_services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(get_services)]

# How long a request that needs recorded history waits for it before telling the
# caller to try again. Short on purpose: the page retries, and a request that
# sits here is a connection doing nothing. A rebuild of a large file can take
# minutes, so the answer is "not yet", not "wait".
HISTORY_WAIT_SECONDS = 2.0


def get_ready_services(services: ServicesDep) -> Services:
    """Services whose history store is open, or 503 saying what it is waiting for.

    The parts of the gateway that only need ``config.json`` and the network — the
    catalogue, the channels, the settings — never come through here, so they
    stay usable while an upgrade rebuilds the database. The parts that would
    answer with a lie before it is ready (an empty history, a conversation that
    is not there yet) wait here instead.
    """
    if not services.readiness.database and not services.wait_for_history(timeout=HISTORY_WAIT_SECONDS):
        raise HTTPException(
            status_code=503,
            detail={"code": "history_not_ready", "waiting_for": services.readiness.waiting_for or "the history store"},
        )
    return services


ReadyServicesDep = Annotated[Services, Depends(get_ready_services)]


def get_startup(services: ServicesDep) -> StartupProgress:
    return services.startup


StartupDep = Annotated[StartupProgress, Depends(get_startup)]
