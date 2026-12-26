from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from ipaddress import ip_address
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw else default


def _resolve_path(value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (PROJECT_ROOT / path).resolve()


@dataclass(frozen=True, slots=True)
class Settings:
    host: str
    port: int
    timezone: str
    m5_official_chatbot_ip: str
    data_dir: Path
    log_level: str
    volcengine_region: str
    volcengine_endpoint: str
    volcengine_topic_name: str
    volcengine_topic_id: str
    volcengine_access_key: str
    volcengine_secret_key: str
    analytics_start_date: str
    sync_on_startup: bool
    sync_interval_seconds: int
    sync_overlap_minutes: int
    tls_page_size: int
    tls_max_pages: int
    dashboard_password: str
    session_secret: str
    mcp_api_token: str
    mcp_auth_disabled: bool
    session_ttl_hours: int
    auth_disabled: bool
    expose_full_ips: bool
    ip_geo_enabled: bool
    ip_geo_timeout_seconds: int

    @property
    def database_path(self) -> Path:
        return self.data_dir / "analytics.sqlite3"

    @property
    def tls_configured(self) -> bool:
        return bool(
            self.volcengine_topic_id
            and self.volcengine_access_key
            and self.volcengine_secret_key
        )

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Settings:
        load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)
        settings = cls(
            host=os.getenv("APP_HOST", "0.0.0.0"),
            port=_env_int("APP_PORT", 5088),
            timezone=os.getenv("APP_TIMEZONE", "Asia/Shanghai"),
            m5_official_chatbot_ip=os.getenv(
                "M5_OFFICIAL_CHATBOT_IP", "47.113.125.164"
            ),
            data_dir=_resolve_path(os.getenv("DATA_DIR", "./data")),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            volcengine_region=os.getenv("VOLCENGINE_REGION", "cn-beijing"),
            volcengine_endpoint=os.getenv(
                "VOLCENGINE_ENDPOINT", "tls-cn-beijing.volces.com"
            ),
            volcengine_topic_name=os.getenv("VOLCENGINE_TOPIC_NAME", "mcp"),
            volcengine_topic_id=os.getenv("VOLCENGINE_TOPIC_ID", "").strip(),
            volcengine_access_key=os.getenv("VOLCENGINE_ACCESS_KEY", ""),
            volcengine_secret_key=os.getenv("VOLCENGINE_SECRET_KEY", ""),
            analytics_start_date=os.getenv("ANALYTICS_START_DATE", "2026-08-01"),
            sync_on_startup=_env_bool("SYNC_ON_STARTUP", True),
            sync_interval_seconds=_env_int("SYNC_INTERVAL_SECONDS", 60),
            sync_overlap_minutes=_env_int("SYNC_OVERLAP_MINUTES", 15),
            tls_page_size=_env_int("TLS_PAGE_SIZE", 1000),
            tls_max_pages=_env_int("TLS_MAX_PAGES", 10000),
            dashboard_password=os.getenv("DASHBOARD_PASSWORD", ""),
            session_secret=os.getenv("SESSION_SECRET", ""),
            mcp_api_token=os.getenv("MCP_API_TOKEN", ""),
            mcp_auth_disabled=_env_bool("MCP_AUTH_DISABLED", True),
            session_ttl_hours=_env_int("SESSION_TTL_HOURS", 12),
            auth_disabled=_env_bool("AUTH_DISABLED", True),
            expose_full_ips=_env_bool("EXPOSE_FULL_IPS", False),
            ip_geo_enabled=_env_bool("IP_GEO_ENABLED", False),
            ip_geo_timeout_seconds=_env_int("IP_GEO_TIMEOUT_SECONDS", 4),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid APP_TIMEZONE: {self.timezone}") from exc
        try:
            ip_address(self.m5_official_chatbot_ip)
        except ValueError as exc:
            raise ValueError("M5_OFFICIAL_CHATBOT_IP must be a valid IP address") from exc
        try:
            date.fromisoformat(self.analytics_start_date)
        except ValueError as exc:
            raise ValueError("ANALYTICS_START_DATE must use YYYY-MM-DD") from exc
        if not (1 <= self.port <= 65535):
            raise ValueError("APP_PORT must be between 1 and 65535")
        if self.sync_interval_seconds < 10:
            raise ValueError("SYNC_INTERVAL_SECONDS must be at least 10")
        if not self.auth_disabled:
            required = [
                ("DASHBOARD_PASSWORD", self.dashboard_password),
                ("SESSION_SECRET", self.session_secret),
            ]
            if not self.mcp_auth_disabled:
                required.append(("MCP_API_TOKEN", self.mcp_api_token))
            missing = [name for name, value in required if not value]
            if missing:
                joined = ", ".join(missing)
                raise ValueError(f"Missing required authentication settings: {joined}")
