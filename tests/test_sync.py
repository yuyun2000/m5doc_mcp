from datetime import date

from src.mcp_analytics.database import Database
from src.mcp_analytics.sync import SyncService

from .fixtures import sample_log


class FakeTLSClient:
    configured = True

    def __init__(self) -> None:
        self.calls = 0

    def search(self, _start_ms: int, _end_ms: int, query: str = "*"):
        self.calls += 1
        return [sample_log(event="http_request", offset=str(self.calls), status_code=200)]


def test_historical_sync_is_idempotent(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    client = FakeTLSClient()
    service = SyncService(settings, database, client)  # type: ignore[arg-type]
    target = date(2026, 8, 1)

    first = service.sync_range(target, target)
    second = service.sync_range(target, target)

    assert first["days"] == 1
    assert second["days"] == 0
    assert client.calls == 1
    assert database.day_is_synced("2026-08-01")
