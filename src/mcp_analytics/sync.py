from __future__ import annotations

import logging
import threading
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import Settings
from .database import Database
from .tls_client import TLSLogClient, milliseconds

LOGGER = logging.getLogger(__name__)


class SyncService:
    def __init__(
        self, settings: Settings, database: Database, tls_client: TLSLogClient
    ) -> None:
        self.settings = settings
        self.database = database
        self.tls_client = tls_client
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._active: dict[str, Any] | None = None

    @property
    def timezone(self) -> ZoneInfo:
        return ZoneInfo(self.settings.timezone)

    def _day_bounds(self, day: date) -> tuple[int, int]:
        start = datetime.combine(day, time.min, tzinfo=self.timezone)
        end = start + timedelta(days=1) - timedelta(milliseconds=1)
        return milliseconds(start), milliseconds(end)

    def sync_range(
        self, start_date: date, end_date: date, *, force: bool = False
    ) -> dict[str, int]:
        if start_date > end_date:
            raise ValueError("start_date must be on or before end_date")
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("A log sync is already running")

        run_id = self.database.start_sync_run(
            start_date.isoformat(), end_date.isoformat()
        )
        totals = {"fetched": 0, "inserted": 0, "feedback": 0, "days": 0}
        self._active = {
            "run_id": run_id,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "current_date": start_date.isoformat(),
        }
        try:
            today = datetime.now(self.timezone).date()
            current = start_date
            while current <= end_date:
                self._active["current_date"] = current.isoformat()
                is_complete_historical_day = (
                    current < today and self.database.day_is_synced(current.isoformat())
                )
                if is_complete_historical_day and not force:
                    current += timedelta(days=1)
                    continue

                start_ms, end_ms = self._day_bounds(current)
                logs = self.tls_client.search(start_ms, end_ms)
                result = self.database.insert_logs(logs)
                totals["fetched"] += result["fetched"]
                totals["inserted"] += result["inserted"]
                totals["feedback"] += result["feedback"]
                totals["days"] += 1
                if current < today:
                    self.database.mark_day_synced(
                        current.isoformat(), result["fetched"], result["inserted"]
                    )
                LOGGER.info(
                    "Synced %s: fetched=%s inserted=%s feedback=%s",
                    current,
                    result["fetched"],
                    result["inserted"],
                    result["feedback"],
                )
                current += timedelta(days=1)

            self.database.finish_sync_run(
                run_id,
                status="success",
                fetched=totals["fetched"],
                inserted=totals["inserted"],
                feedback=totals["feedback"],
            )
            return totals
        except Exception as exc:
            LOGGER.exception("Log sync failed")
            self.database.finish_sync_run(
                run_id,
                status="failed",
                fetched=totals["fetched"],
                inserted=totals["inserted"],
                feedback=totals["feedback"],
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        finally:
            self._active = None
            self._lock.release()

    def sync_recent(self) -> dict[str, int]:
        if not self.tls_client.configured:
            return {"fetched": 0, "inserted": 0, "feedback": 0}
        if not self._lock.acquire(blocking=False):
            return {"fetched": 0, "inserted": 0, "feedback": 0}
        now = datetime.now(self.timezone)
        start = now - timedelta(minutes=self.settings.sync_overlap_minutes)
        run_id = self.database.start_sync_run(start.date().isoformat(), now.date().isoformat())
        self._active = {
            "run_id": run_id,
            "start_date": start.date().isoformat(),
            "end_date": now.date().isoformat(),
            "current_date": now.date().isoformat(),
            "mode": "recent",
        }
        result = {"fetched": 0, "inserted": 0, "feedback": 0}
        try:
            logs = self.tls_client.search(milliseconds(start), milliseconds(now))
            result = self.database.insert_logs(logs)
            self.database.finish_sync_run(
                run_id,
                status="success",
                fetched=result["fetched"],
                inserted=result["inserted"],
                feedback=result["feedback"],
            )
            return result
        except Exception as exc:
            LOGGER.exception("Recent log sync failed")
            self.database.finish_sync_run(
                run_id,
                status="failed",
                fetched=result["fetched"],
                inserted=result["inserted"],
                feedback=result["feedback"],
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        finally:
            self._active = None
            self._lock.release()

    def start_initial_sync(self) -> bool:
        if not self.tls_client.configured:
            LOGGER.warning("Initial sync skipped: Volcengine TLS is not configured")
            return False
        if self._lock.locked():
            return False
        if self._thread and self._thread.is_alive():
            return False

        start = date.fromisoformat(self.settings.analytics_start_date)
        end = datetime.now(self.timezone).date()

        def target() -> None:
            try:
                self.sync_range(start, end)
            except RuntimeError as exc:
                LOGGER.warning("Initial sync did not start: %s", exc)
            except Exception:
                LOGGER.exception("Initial sync failed")

        self._thread = threading.Thread(
            target=target, name="initial-log-sync", daemon=True
        )
        self._thread.start()
        return True

    def start_range_sync(self, start: date, end: date, *, force: bool = False) -> bool:
        if not self.tls_client.configured:
            raise RuntimeError("Volcengine TLS credentials are not configured")
        if self._lock.locked():
            return False
        if self._thread and self._thread.is_alive():
            return False

        def target() -> None:
            try:
                self.sync_range(start, end, force=force)
            except RuntimeError as exc:
                LOGGER.warning("Manual sync did not start: %s", exc)
            except Exception:
                LOGGER.exception("Manual sync failed")

        self._thread = threading.Thread(
            target=target, name="manual-log-sync", daemon=True
        )
        self._thread.start()
        return True

    def status(self) -> dict[str, Any]:
        status = self.database.sync_status()
        status["active"] = dict(self._active) if self._active else None
        status["tls_configured"] = self.tls_client.configured
        status["topic_name"] = self.settings.volcengine_topic_name
        status["topic_id"] = self.settings.volcengine_topic_id
        status["default_start_date"] = self.settings.analytics_start_date
        return status
