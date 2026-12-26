from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any

from volcengine.tls.tls_requests import SearchLogsRequest
from volcengine.tls.TLSService import TLSService

from .config import Settings

LOGGER = logging.getLogger(__name__)


class TLSLogClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client: TLSService | None = None

    @property
    def configured(self) -> bool:
        return self.settings.tls_configured

    def _get_client(self) -> TLSService:
        if not self.configured:
            raise RuntimeError("Volcengine TLS credentials are not configured")
        if self._client is None:
            self._client = TLSService(
                self.settings.volcengine_endpoint,
                self.settings.volcengine_access_key,
                self.settings.volcengine_secret_key,
                self.settings.volcengine_region,
            )
        return self._client

    def search(self, start_ms: int, end_ms: int, query: str = "*") -> list[dict[str, Any]]:
        if start_ms > end_ms:
            return []
        client = self._get_client()
        context = ""
        seen_contexts: set[str] = set()
        seen_ids: set[tuple[str, str, str]] = set()
        logs: list[dict[str, Any]] = []

        for page in range(1, self.settings.tls_max_pages + 1):
            request = SearchLogsRequest(
                topic_id=self.settings.volcengine_topic_id,
                query=query,
                limit=self.settings.tls_page_size,
                start_time=start_ms,
                end_time=end_ms,
                sort="desc",
                context=context,
            )
            try:
                response = client.search_logs_v2(request)
            except Exception as exc:
                raise RuntimeError(f"Volcengine TLS search failed: {type(exc).__name__}") from exc

            result = getattr(response, "search_result", None)
            page_logs = list(getattr(result, "logs", None) or [])
            for log in page_logs:
                identity = (
                    str(log.get("__source__", "")),
                    str(log.get("__package_offset__", "")),
                    str(log.get("epoch_ms") or log.get("__time__") or ""),
                )
                if not any(identity):
                    digest = hashlib.sha256(
                        json.dumps(log, ensure_ascii=False, sort_keys=True, default=str).encode()
                    ).hexdigest()
                    identity = (digest, "", "")
                if identity in seen_ids:
                    continue
                seen_ids.add(identity)
                logs.append(log)

            next_context = str(getattr(result, "context", None) or "")
            list_over = bool(getattr(result, "list_over", False))
            LOGGER.debug(
                "TLS page %s returned %s logs (total=%s, complete=%s)",
                page,
                len(page_logs),
                len(logs),
                list_over,
            )
            if list_over or not page_logs or not next_context:
                break
            if next_context in seen_contexts:
                raise RuntimeError("TLS pagination context repeated before completion")
            seen_contexts.add(next_context)
            context = next_context
        else:
            raise RuntimeError(
                f"TLS pagination exceeded TLS_MAX_PAGES={self.settings.tls_max_pages}"
            )

        return logs


def milliseconds(value: datetime) -> int:
    return int(value.timestamp() * 1000)
