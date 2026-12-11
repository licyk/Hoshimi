"""Where a station's quota endpoint was found, so a relay is probed once and remembered.

Probing costs one request per candidate path, and a relay that answers none of
them would cost the whole list again on every balance round — half an hour
apart, for as long as the account is configured. The table keeps the URL that
answered so the next round goes straight to it, and forgets an endpoint that
has since stopped answering.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from hoshimi.core.db import Database, open_store_database

logger = logging.getLogger(__name__)


class QuotaEndpointStore:
    """Remembered quota endpoints, by origin."""

    def __init__(self, path: Path | None = None, *, db: Database | None = None):
        self._db, self._owns_db = open_store_database(path, db)

    def known(self, origin: str) -> dict[str, str]:
        """Every remembered endpoint, as ``{origin: endpoint}``."""
        if self._db.closed or not origin:
            return {}
        try:
            row = self._db.fetchone("SELECT endpoint FROM quota_endpoints WHERE origin = ?", (origin,))
        except Exception as exc:  # noqa: BLE001 - a store this old may not have the table yet
            logger.debug("quota endpoint lookup failed: %s", exc)
            return {}
        return {origin: str(row["endpoint"])} if row is not None else {}

    def remember(self, origin: str, endpoint: str) -> None:
        """Keep the endpoint that answered at ``origin``."""
        if self._db.closed or not origin or not endpoint:
            return
        try:
            self._db.execute(
                "INSERT INTO quota_endpoints(origin, endpoint, found_at) VALUES (?, ?, ?) "
                "ON CONFLICT(origin) DO UPDATE SET endpoint = excluded.endpoint, found_at = excluded.found_at",
                (origin, endpoint, time.time()),
            )
        except Exception as exc:  # noqa: BLE001 - remembering is an optimisation, never a requirement
            logger.debug("could not remember quota endpoint %s: %s", endpoint, exc)

    def forget(self, origin: str) -> None:
        """Drop what was remembered for ``origin``: it stopped answering."""
        if self._db.closed or not origin:
            return
        try:
            self._db.execute("DELETE FROM quota_endpoints WHERE origin = ?", (origin,))
        except Exception as exc:  # noqa: BLE001 - as above
            logger.debug("could not forget quota endpoint for %s: %s", origin, exc)

    def close(self) -> None:
        if self._owns_db:
            self._db.close()
