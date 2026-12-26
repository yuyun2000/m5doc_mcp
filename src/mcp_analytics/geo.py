from __future__ import annotations

import ipaddress
import logging
from typing import Any

import httpx

from .config import Settings
from .database import Database

LOGGER = logging.getLogger(__name__)


class GeoResolver:
    def __init__(self, settings: Settings, database: Database) -> None:
        self.settings = settings
        self.database = database

    def resolve_pending(self, limit: int = 20) -> int:
        if not self.settings.ip_geo_enabled:
            return 0
        rows = self.database.query(
            """
            SELECT client_ip, COUNT(*) AS count
            FROM raw_logs
            WHERE client_ip<>'' AND client_ip NOT IN (SELECT ip FROM ip_geo_cache)
            GROUP BY client_ip ORDER BY count DESC LIMIT ?
            """,
            (limit,),
        )
        resolved = 0
        with httpx.Client(timeout=self.settings.ip_geo_timeout_seconds) as client:
            for row in rows:
                ip = row["client_ip"]
                try:
                    address = ipaddress.ip_address(ip)
                    if not address.is_global:
                        continue
                    response = client.get(f"https://ipwho.is/{ip}")
                    response.raise_for_status()
                    payload: dict[str, Any] = response.json()
                    if not payload.get("success", True):
                        continue
                    self.database.set_geo(
                        ip,
                        {
                            "country": payload.get("country", ""),
                            "region": payload.get("region", ""),
                            "city": payload.get("city", ""),
                            "latitude": payload.get("latitude"),
                            "longitude": payload.get("longitude"),
                        },
                    )
                    resolved += 1
                except (ValueError, httpx.HTTPError, TypeError) as exc:
                    LOGGER.debug("IP geolocation failed for one address: %s", type(exc).__name__)
        return resolved
