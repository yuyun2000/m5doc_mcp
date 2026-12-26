from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from .parser import ParsedFeedback, ParsedLog, classify_user_agent, parse_log

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    name TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS raw_logs (
    id TEXT PRIMARY KEY,
    timestamp_ms INTEGER NOT NULL,
    event_date TEXT NOT NULL,
    event TEXT NOT NULL,
    client_ip TEXT NOT NULL,
    masked_ip TEXT NOT NULL,
    ip_scope TEXT NOT NULL,
    user_agent TEXT NOT NULL,
    client_type TEXT NOT NULL,
    http_method TEXT NOT NULL,
    http_path TEXT NOT NULL,
    status_code INTEGER,
    mcp_method TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    outcome TEXT NOT NULL,
    duration_ms REAL,
    client_fingerprint TEXT NOT NULL,
    mcp_session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    raw_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_raw_logs_date_event
    ON raw_logs(event_date, event);
CREATE INDEX IF NOT EXISTS idx_raw_logs_timestamp
    ON raw_logs(timestamp_ms DESC);
CREATE INDEX IF NOT EXISTS idx_raw_logs_tool
    ON raw_logs(tool_name, event_date);
CREATE INDEX IF NOT EXISTS idx_raw_logs_client
    ON raw_logs(client_type, event_date);

CREATE TABLE IF NOT EXISTS feedback (
    feedback_id TEXT PRIMARY KEY,
    log_id TEXT NOT NULL UNIQUE,
    timestamp_ms INTEGER NOT NULL,
    event_date TEXT NOT NULL,
    original_question TEXT NOT NULL,
    feedback_reason TEXT NOT NULL,
    expected_information TEXT NOT NULL,
    product TEXT NOT NULL,
    category TEXT NOT NULL,
    priority TEXT NOT NULL,
    severity TEXT NOT NULL,
    source_tool TEXT NOT NULL,
    review_status TEXT NOT NULL,
    manual_review INTEGER NOT NULL,
    is_noise INTEGER NOT NULL,
    noise_reason TEXT NOT NULL,
    client_type TEXT NOT NULL,
    user_agent TEXT NOT NULL,
    client_fingerprint TEXT NOT NULL,
    request_id TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    processing_status TEXT NOT NULL DEFAULT 'pending',
    processing_result TEXT NOT NULL DEFAULT '',
    processing_reason TEXT NOT NULL DEFAULT '',
    processing_updated_at TEXT NOT NULL DEFAULT '',
    processing_updated_by TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(log_id) REFERENCES raw_logs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_feedback_date
    ON feedback(event_date, timestamp_ms DESC);
CREATE INDEX IF NOT EXISTS idx_feedback_category
    ON feedback(category, event_date);
CREATE INDEX IF NOT EXISTS idx_feedback_priority
    ON feedback(priority, event_date);

CREATE TABLE IF NOT EXISTS feedback_processing_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    feedback_id TEXT NOT NULL,
    processing_status TEXT NOT NULL,
    processing_result TEXT NOT NULL,
    processing_reason TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    source TEXT NOT NULL,
    FOREIGN KEY(feedback_id) REFERENCES feedback(feedback_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_feedback_processing_history
    ON feedback_processing_history(feedback_id, id DESC);

CREATE TABLE IF NOT EXISTS sync_days (
    event_date TEXT PRIMARY KEY,
    completed_at TEXT NOT NULL,
    fetched_count INTEGER NOT NULL,
    inserted_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    status TEXT NOT NULL,
    fetched_count INTEGER NOT NULL DEFAULT 0,
    inserted_count INTEGER NOT NULL DEFAULT 0,
    feedback_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS ip_geo_cache (
    ip TEXT PRIMARY KEY,
    country TEXT NOT NULL,
    region TEXT NOT NULL,
    city TEXT NOT NULL,
    latitude REAL,
    longitude REAL,
    resolved_at TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: Path, timezone_name: str) -> None:
        self.path = path
        self.timezone_name = timezone_name
        self._write_lock = threading.RLock()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.executescript(SCHEMA)
            self._migrate_feedback_processing(connection)
            self._migrate_client_types(connection)

    @staticmethod
    def _migrate_client_types(connection: sqlite3.Connection) -> None:
        """Reclassify historical metadata once; preserve raw logs and workflow."""
        migration = "client_attribution_v2"
        if connection.execute("SELECT 1 FROM schema_migrations WHERE name=?", (migration,)).fetchone():
            return
        # A large history repeats only a small set of UA/clientInfo pairs.
        # This cache lives only for the migration connection, not user queries.
        connection.create_function("classify_client", 2, lru_cache(maxsize=4096)(classify_user_agent), deterministic=True)
        connection.execute(
            """
            UPDATE raw_logs SET client_type=classify_client(
                user_agent, COALESCE(json_extract(raw_json, '$.mcp_client_name'), '')
            )
            WHERE client_type<>classify_client(
                user_agent, COALESCE(json_extract(raw_json, '$.mcp_client_name'), '')
            )
            """
        )
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(feedback)")}
        if "log_id" in columns:
            connection.execute(
                """
                UPDATE feedback SET client_type=(
                    SELECT client_type FROM raw_logs WHERE id=feedback.log_id
                ) WHERE EXISTS (SELECT 1 FROM raw_logs WHERE id=feedback.log_id)
                """
            )
        connection.execute("INSERT INTO schema_migrations(name) VALUES (?)", (migration,))

    @staticmethod
    def _migrate_feedback_processing(connection: sqlite3.Connection) -> None:
        existing = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(feedback)").fetchall()
        }
        columns = {
            "processing_status": "TEXT NOT NULL DEFAULT 'pending'",
            "processing_result": "TEXT NOT NULL DEFAULT ''",
            "processing_reason": "TEXT NOT NULL DEFAULT ''",
            "processing_updated_at": "TEXT NOT NULL DEFAULT ''",
            "processing_updated_by": "TEXT NOT NULL DEFAULT ''",
        }
        for name, definition in columns.items():
            if name not in existing:
                connection.execute(
                    f"ALTER TABLE feedback ADD COLUMN {name} {definition}"
                )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_feedback_processing
            ON feedback(processing_status, event_date)
            """
        )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def ping(self) -> bool:
        try:
            with self.connect() as connection:
                connection.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def insert_logs(self, logs: Iterable[dict[str, Any]]) -> dict[str, int]:
        parsed_rows: list[ParsedLog] = []
        feedback_rows: list[ParsedFeedback] = []
        for log in logs:
            parsed, feedback = parse_log(log, self.timezone_name)
            parsed_rows.append(parsed)
            if feedback:
                feedback_rows.append(feedback)

        if not parsed_rows:
            return {"fetched": 0, "inserted": 0, "feedback": 0}

        with self._write_lock, self.connect() as connection:
            before = connection.total_changes
            connection.executemany(
                """
                INSERT OR IGNORE INTO raw_logs (
                    id, timestamp_ms, event_date, event, client_ip, masked_ip,
                    ip_scope, user_agent, client_type, http_method, http_path,
                    status_code, mcp_method, tool_name, outcome, duration_ms,
                    client_fingerprint, mcp_session_id, request_id, raw_json
                ) VALUES (
                    :id, :timestamp_ms, :event_date, :event, :client_ip, :masked_ip,
                    :ip_scope, :user_agent, :client_type, :http_method, :http_path,
                    :status_code, :mcp_method, :tool_name, :outcome, :duration_ms,
                    :client_fingerprint, :mcp_session_id, :request_id, :raw_json
                )
                """,
                [self._asdict(row) for row in parsed_rows],
            )
            inserted = connection.total_changes - before
            feedback_before = connection.total_changes
            connection.executemany(
                """
                INSERT INTO feedback (
                    feedback_id, log_id, timestamp_ms, event_date,
                    original_question, feedback_reason, expected_information,
                    product, category, priority, severity, source_tool,
                    review_status, manual_review, is_noise, noise_reason,
                    client_type, user_agent, client_fingerprint, request_id, raw_json
                ) VALUES (
                    :feedback_id, :log_id, :timestamp_ms, :event_date,
                    :original_question, :feedback_reason, :expected_information,
                    :product, :category, :priority, :severity, :source_tool,
                    :review_status, :manual_review, :is_noise, :noise_reason,
                    :client_type, :user_agent, :client_fingerprint, :request_id, :raw_json
                )
                ON CONFLICT(feedback_id) DO UPDATE SET
                    original_question=excluded.original_question,
                    feedback_reason=excluded.feedback_reason,
                    expected_information=excluded.expected_information,
                    product=excluded.product,
                    category=excluded.category,
                    priority=excluded.priority,
                    severity=excluded.severity,
                    source_tool=excluded.source_tool,
                    review_status=excluded.review_status,
                    manual_review=excluded.manual_review,
                    is_noise=excluded.is_noise,
                    noise_reason=excluded.noise_reason,
                    raw_json=excluded.raw_json
                """,
                [self._feedback_dict(row) for row in feedback_rows],
            )
            feedback_changes = connection.total_changes - feedback_before
        return {
            "fetched": len(parsed_rows),
            "inserted": inserted,
            "feedback": feedback_changes,
        }

    @staticmethod
    def _asdict(row: ParsedLog) -> dict[str, Any]:
        return {name: getattr(row, name) for name in row.__dataclass_fields__}

    @staticmethod
    def _feedback_dict(row: ParsedFeedback) -> dict[str, Any]:
        result = {name: getattr(row, name) for name in row.__dataclass_fields__}
        result["manual_review"] = int(row.manual_review)
        result["is_noise"] = int(row.is_noise)
        return result

    def day_is_synced(self, event_date: str) -> bool:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM sync_days WHERE event_date = ?", (event_date,)
            ).fetchone()
        return row is not None

    def mark_day_synced(self, event_date: str, fetched: int, inserted: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock, self.connect() as connection:
            connection.execute(
                """
                INSERT INTO sync_days(event_date, completed_at, fetched_count, inserted_count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(event_date) DO UPDATE SET
                    completed_at=excluded.completed_at,
                    fetched_count=excluded.fetched_count,
                    inserted_count=excluded.inserted_count
                """,
                (event_date, now, fetched, inserted),
            )

    def start_sync_run(self, start_date: str, end_date: str) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock, self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO sync_runs(started_at, start_date, end_date, status)
                VALUES (?, ?, ?, 'running')
                """,
                (now, start_date, end_date),
            )
            return int(cursor.lastrowid)

    def finish_sync_run(
        self,
        run_id: int,
        *,
        status: str,
        fetched: int,
        inserted: int,
        feedback: int,
        error: str = "",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock, self.connect() as connection:
            connection.execute(
                """
                UPDATE sync_runs
                SET finished_at=?, status=?, fetched_count=?, inserted_count=?,
                    feedback_count=?, error=?
                WHERE id=?
                """,
                (now, status, fetched, inserted, feedback, error[:2_000], run_id),
            )

    def sync_status(self) -> dict[str, Any]:
        with self.connect() as connection:
            latest = connection.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            coverage = connection.execute(
                """
                SELECT MIN(event_date) AS start_date, MAX(event_date) AS end_date,
                       COUNT(*) AS days
                FROM sync_days
                """
            ).fetchone()
            counts = connection.execute(
                """
                SELECT COUNT(*) AS logs,
                       SUM(CASE WHEN event='knowledge_feedback' THEN 1 ELSE 0 END) AS feedback
                FROM raw_logs
                """
            ).fetchone()
        return {
            "latest_run": dict(latest) if latest else None,
            "coverage": dict(coverage) if coverage else None,
            "stored_logs": counts["logs"] if counts else 0,
            "stored_feedback": (counts["feedback"] or 0) if counts else 0,
        }

    def query(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(sql, parameters).fetchall()
        return [dict(row) for row in rows]

    def query_one(
        self, sql: str, parameters: tuple[Any, ...] = ()
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(sql, parameters).fetchone()
        return dict(row) if row else None

    def get_geo(self, ip: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM ip_geo_cache WHERE ip=?", (ip,))

    def set_geo(self, ip: str, data: dict[str, Any]) -> None:
        with self._write_lock, self.connect() as connection:
            connection.execute(
                """
                INSERT INTO ip_geo_cache(
                    ip, country, region, city, latitude, longitude, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ip) DO UPDATE SET
                    country=excluded.country, region=excluded.region,
                    city=excluded.city, latitude=excluded.latitude,
                    longitude=excluded.longitude, resolved_at=excluded.resolved_at
                """,
                (
                    ip,
                    data.get("country", ""),
                    data.get("region", ""),
                    data.get("city", ""),
                    data.get("latitude"),
                    data.get("longitude"),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def update_feedback_processing(
        self,
        feedback_id: str,
        *,
        status: str,
        result: str,
        reason: str,
        updated_at: str,
        updated_by: str,
        source: str,
    ) -> bool:
        with self._write_lock, self.connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM feedback WHERE feedback_id=?", (feedback_id,)
            ).fetchone()
            if not exists:
                return False
            connection.execute(
                """
                UPDATE feedback
                SET processing_status=?, processing_result=?, processing_reason=?,
                    processing_updated_at=?, processing_updated_by=?
                WHERE feedback_id=?
                """,
                (status, result, reason, updated_at, updated_by, feedback_id),
            )
            connection.execute(
                """
                INSERT INTO feedback_processing_history(
                    feedback_id, processing_status, processing_result,
                    processing_reason, updated_at, updated_by, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    feedback_id,
                    status,
                    result,
                    reason,
                    updated_at,
                    updated_by,
                    source,
                ),
            )
        return True

    def dump_feedback_raw(self, feedback_id: str) -> dict[str, Any] | None:
        row = self.query_one(
            "SELECT raw_json FROM feedback WHERE feedback_id=?", (feedback_id,)
        )
        return json.loads(row["raw_json"]) if row else None
