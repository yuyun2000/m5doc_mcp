from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import Settings
from .database import Database
from .parser import clean_text
from .traffic import TRAFFIC_LABELS, classify_http_traffic

M5_OFFICIAL_CHATBOT = "m5_official_chatbot"
THIRD_PARTY = "third_party"
SOURCE_ORIGIN_LABELS = {
    M5_OFFICIAL_CHATBOT: "M5 官方智能客服 Chatbot",
    THIRD_PARTY: "第三方来源",
}
PROCESSING_STATUS_LABELS = {
    "pending": "未处理",
    "resolved": "已处理",
    "ignored": "不处理",
}


class AnalyticsService:
    def __init__(self, settings: Settings, database: Database) -> None:
        self.settings = settings
        self.database = database

    def normalize_range(
        self, start_date: str | None, end_date: str | None
    ) -> tuple[str, str]:
        today = datetime.now(ZoneInfo(self.settings.timezone)).date()
        start = date.fromisoformat(start_date or self.settings.analytics_start_date)
        end = date.fromisoformat(end_date) if end_date else today
        if start > end:
            raise ValueError("start_date must be on or before end_date")
        if (end - start).days > 3_660:
            raise ValueError("date range cannot exceed 10 years")
        return start.isoformat(), end.isoformat()

    def overview(self, start_date: str | None, end_date: str | None) -> dict[str, Any]:
        start, end = self.normalize_range(start_date, end_date)
        parameters = (start, end)
        summary = self.database.query_one(
            """
            SELECT
                SUM(CASE WHEN l.event='http_request' THEN 1 ELSE 0 END) AS http_requests,
                SUM(CASE WHEN l.event='mcp_tool_call' THEN 1 ELSE 0 END) AS tool_calls,
                SUM(CASE WHEN l.event='mcp_tool_call' AND l.tool_name='knowledge_search' THEN 1 ELSE 0 END) AS knowledge_searches,
                SUM(CASE WHEN l.event='mcp_tool_call' AND l.tool_name='knowledge_answer' THEN 1 ELSE 0 END) AS knowledge_answers,
                SUM(CASE WHEN l.event='knowledge_feedback' AND f.is_noise=0 THEN 1 ELSE 0 END) AS feedback_count,
                SUM(CASE WHEN l.event='knowledge_feedback' AND f.is_noise=1 THEN 1 ELSE 0 END) AS noise_feedback_count,
                COUNT(DISTINCT CASE
                    WHEN l.event='http_request' THEN COALESCE(
                        NULLIF(l.client_fingerprint,''), NULLIF(l.client_ip,''),
                        NULLIF(l.user_agent,''), l.request_id
                    ) END) AS unique_clients,
                AVG(CASE WHEN l.event='mcp_tool_call' THEN l.duration_ms END) AS avg_tool_duration_ms,
                SUM(CASE
                    WHEN l.event='mcp_tool_call' AND l.outcome NOT IN ('', 'success') THEN 1
                    WHEN l.event='http_request' AND l.status_code >= 500 THEN 1
                    ELSE 0 END) AS errors
            FROM raw_logs l
            LEFT JOIN feedback f ON f.log_id=l.id
            WHERE l.event_date BETWEEN ? AND ?
            """,
            parameters,
        ) or {}
        for key in (
            "http_requests",
            "tool_calls",
            "knowledge_searches",
            "knowledge_answers",
            "feedback_count",
            "noise_feedback_count",
            "unique_clients",
            "errors",
        ):
            summary[key] = int(summary.get(key) or 0)
        summary["avg_tool_duration_ms"] = round(
            float(summary.get("avg_tool_duration_ms") or 0), 2
        )
        summary["days"] = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1

        trend_rows = self.database.query(
            """
            SELECT l.event_date AS event_date,
                SUM(CASE WHEN l.event='http_request' THEN 1 ELSE 0 END) AS http_requests,
                SUM(CASE WHEN l.event='mcp_tool_call' THEN 1 ELSE 0 END) AS tool_calls,
                SUM(CASE WHEN l.event='mcp_tool_call' AND l.tool_name='knowledge_search' THEN 1 ELSE 0 END) AS knowledge_searches,
                SUM(CASE WHEN l.event='knowledge_feedback' AND f.is_noise=0 THEN 1 ELSE 0 END) AS feedback_count,
                COUNT(DISTINCT CASE
                    WHEN l.event='http_request' THEN COALESCE(
                        NULLIF(l.client_fingerprint,''), NULLIF(l.client_ip,''),
                        NULLIF(l.user_agent,''), l.request_id
                    ) END) AS unique_clients
            FROM raw_logs l
            LEFT JOIN feedback f ON f.log_id=l.id
            WHERE l.event_date BETWEEN ? AND ?
            GROUP BY l.event_date
            ORDER BY l.event_date
            """,
            parameters,
        )
        indexed_trends = {row["event_date"]: row for row in trend_rows}
        trends = []
        cursor = date.fromisoformat(start)
        end_day = date.fromisoformat(end)
        while cursor <= end_day:
            key = cursor.isoformat()
            row = indexed_trends.get(key, {})
            trends.append(
                {
                    "date": key,
                    "http_requests": int(row.get("http_requests") or 0),
                    "tool_calls": int(row.get("tool_calls") or 0),
                    "knowledge_searches": int(row.get("knowledge_searches") or 0),
                    "feedback_count": int(row.get("feedback_count") or 0),
                    "unique_clients": int(row.get("unique_clients") or 0),
                }
            )
            cursor += timedelta(days=1)

        tools = self._named_counts(
            "tool_name", start, end, "event='mcp_tool_call' AND tool_name<>''", 12
        )
        clients = self._named_counts(
            "client_type", start, end, "event='http_request'", 12
        )
        http_breakdown = self._http_breakdown(start, end)
        categories = self.database.query(
            """
            SELECT category AS name, COUNT(*) AS count
            FROM feedback
            WHERE event_date BETWEEN ? AND ? AND is_noise=0
            GROUP BY category ORDER BY count DESC
            """,
            parameters,
        )
        processing_statuses = self.database.query(
            """
            SELECT processing_status AS name, COUNT(*) AS count
            FROM feedback
            WHERE event_date BETWEEN ? AND ? AND is_noise=0
            GROUP BY processing_status ORDER BY count DESC
            """,
            parameters,
        )
        return {
            "range": {"start_date": start, "end_date": end},
            "summary": summary,
            "trends": trends,
            "tools": tools,
            "clients": clients,
            "tool_clients": self._named_counts(
                "client_type", start, end, "event='mcp_tool_call'", 20
            ),
            "paths": http_breakdown["paths"],
            "status_codes": http_breakdown["status_codes"],
            "http_diagnostics": http_breakdown["diagnostics"],
            "source_origins": self._source_origins(start, end),
            "ip_sources": self._ip_sources(start, end),
            "feedback_categories": categories,
            "feedback_processing": [
                {
                    "name": row["name"],
                    "label": PROCESSING_STATUS_LABELS.get(
                        row["name"], row["name"]
                    ),
                    "count": int(row["count"]),
                }
                for row in processing_statuses
            ],
        }

    def _http_breakdown(self, start: str, end: str) -> dict[str, Any]:
        rows = self.database.query(
            """
            SELECT http_method, http_path, status_code, COUNT(*) AS count
            FROM raw_logs WHERE event_date BETWEEN ? AND ? AND event='http_request'
            GROUP BY http_method, http_path, status_code ORDER BY count DESC
            """,
            (start, end),
        )
        counts: dict[str, int] = defaultdict(int)
        statuses: dict[int, int] = defaultdict(int)
        paths: dict[str, int] = defaultdict(int)
        not_found = []
        for row in rows:
            category = classify_http_traffic(row["http_method"], row["http_path"], row["status_code"] or 0)
            counts[category] += int(row["count"])
            if row["status_code"] is not None:
                statuses[row["status_code"]] += int(row["count"])
            if row["http_path"]:
                paths[row["http_path"]] += int(row["count"])
            if row["status_code"] == 404:
                not_found.append({**row, "category": category, "label": TRAFFIC_LABELS[category]})
        diagnostics = {
            "categories": [
                {"name": key, "label": TRAFFIC_LABELS[key], "count": count}
                for key, count in sorted(counts.items(), key=lambda item: item[1], reverse=True)
            ],
            "oauth_discovery_404": counts["oauth_discovery"],
            "transport_negotiation_405": counts["transport_negotiation"],
            "other_404": counts["not_found"],
            "total_404": sum(row["count"] for row in not_found),
            "not_found_paths": not_found[:30],
            "not_found_paths_truncated": len(not_found) > 30,
        }
        return {
            "diagnostics": diagnostics,
            "status_codes": [
                {"name": str(status), "count": count}
                for status, count in sorted(statuses.items(), key=lambda item: item[1], reverse=True)
            ],
            "paths": [
                {"name": path, "count": count}
                for path, count in sorted(paths.items(), key=lambda item: item[1], reverse=True)[:10]
            ],
        }

    def _named_counts(
        self, field: str, start: str, end: str, condition: str, limit: int
    ) -> list[dict[str, Any]]:
        allowed = {"tool_name", "client_type", "http_path"}
        if field not in allowed:
            raise ValueError("Unsupported count field")
        return self.database.query(
            f"""
            SELECT {field} AS name, COUNT(*) AS count
            FROM raw_logs
            WHERE event_date BETWEEN ? AND ? AND {condition}
            GROUP BY {field} ORDER BY count DESC LIMIT ?
            """,
            (start, end, limit),
        )

    def _ip_sources(self, start: str, end: str) -> list[dict[str, Any]]:
        rows = self.database.query(
            """
            SELECT r.client_ip, r.masked_ip, r.ip_scope, COUNT(*) AS count,
                   g.country, g.region, g.city
            FROM raw_logs r
            LEFT JOIN ip_geo_cache g ON g.ip = r.client_ip
            WHERE r.event_date BETWEEN ? AND ?
              AND r.event='http_request' AND r.client_ip<>''
            GROUP BY r.client_ip, r.masked_ip, r.ip_scope,
                     g.country, g.region, g.city
            ORDER BY count DESC LIMIT 50
            """,
            (start, end),
        )
        aggregated: dict[tuple[str, str, str, str], int] = defaultdict(int)
        for row in rows:
            ip_label = row["client_ip"] if self.settings.expose_full_ips else row["masked_ip"]
            location = " / ".join(
                part for part in (row.get("country"), row.get("region"), row.get("city")) if part
            )
            source_origin = self._source_origin(row["client_ip"])
            key = (ip_label or "unknown", row["ip_scope"], location, source_origin)
            aggregated[key] += int(row["count"])
        return [
            {
                "ip": key[0],
                "scope": key[1],
                "location": key[2],
                "source_origin": key[3],
                "source_origin_label": SOURCE_ORIGIN_LABELS[key[3]],
                "count": count,
            }
            for key, count in sorted(aggregated.items(), key=lambda item: item[1], reverse=True)[:20]
        ]

    def _source_origins(self, start: str, end: str) -> list[dict[str, Any]]:
        rows = self.database.query(
            """
            SELECT CASE WHEN l.client_ip=? THEN 1 ELSE 0 END AS is_official,
                   SUM(CASE WHEN l.event='http_request' THEN 1 ELSE 0 END) AS http_requests,
                   SUM(CASE WHEN l.event='mcp_tool_call' THEN 1 ELSE 0 END) AS tool_calls,
                   SUM(CASE WHEN l.event='knowledge_feedback' AND f.is_noise=0
                       THEN 1 ELSE 0 END) AS feedback_count
            FROM raw_logs l
            LEFT JOIN feedback f ON f.log_id=l.id
            WHERE l.event_date BETWEEN ? AND ?
            GROUP BY CASE WHEN l.client_ip=? THEN 1 ELSE 0 END
            ORDER BY http_requests DESC
            """,
            (
                self.settings.m5_official_chatbot_ip,
                start,
                end,
                self.settings.m5_official_chatbot_ip,
            ),
        )
        return [
            {
                "name": SOURCE_ORIGIN_LABELS[origin],
                "source_origin": origin,
                "count": int(row["http_requests"] or 0),
                "http_requests": int(row["http_requests"] or 0),
                "tool_calls": int(row["tool_calls"] or 0),
                "feedback_count": int(row["feedback_count"] or 0),
            }
            for row in rows
            for origin in [M5_OFFICIAL_CHATBOT if row["is_official"] else THIRD_PARTY]
        ]

    def list_feedback(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        query: str | None = None,
        category: str | None = None,
        priority: str | None = None,
        severity: str | None = None,
        source_origin: str | None = None,
        processing_status: str | None = None,
        include_noise: bool = False,
        page: int = 1,
        page_size: int = 30,
    ) -> dict[str, Any]:
        start, end = self.normalize_range(start_date, end_date)
        page = max(1, page)
        page_size = max(1, min(page_size, 100))
        conditions = ["f.event_date BETWEEN ? AND ?"]
        parameters: list[Any] = [start, end]
        if not include_noise:
            conditions.append("f.is_noise=0")
        if query:
            conditions.append(
                "(f.original_question LIKE ? ESCAPE '\\' OR f.feedback_reason LIKE ? ESCAPE '\\' "
                "OR f.expected_information LIKE ? ESCAPE '\\' OR f.product LIKE ? ESCAPE '\\' "
                "OR f.processing_result LIKE ? ESCAPE '\\' OR f.processing_reason LIKE ? ESCAPE '\\')"
            )
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            parameters.extend([f"%{escaped}%"] * 6)
        if category:
            conditions.append("f.category=?")
            parameters.append(category)
        if priority:
            conditions.append("f.priority=?")
            parameters.append(priority)
        if severity:
            conditions.append("f.severity=?")
            parameters.append(severity)
        if processing_status:
            if processing_status not in PROCESSING_STATUS_LABELS:
                raise ValueError(
                    "processing_status must be pending, resolved, or ignored"
                )
            conditions.append("f.processing_status=?")
            parameters.append(processing_status)
        if source_origin == M5_OFFICIAL_CHATBOT:
            conditions.append("l.client_ip=?")
            parameters.append(self.settings.m5_official_chatbot_ip)
        elif source_origin == THIRD_PARTY:
            conditions.append("l.client_ip<>?")
            parameters.append(self.settings.m5_official_chatbot_ip)
        elif source_origin:
            raise ValueError(
                "source_origin must be m5_official_chatbot or third_party"
            )
        where = " AND ".join(conditions)
        count_row = self.database.query_one(
            f"""
            SELECT COUNT(*) AS count
            FROM feedback f JOIN raw_logs l ON l.id=f.log_id
            WHERE {where}
            """,
            tuple(parameters),
        ) or {"count": 0}
        rows = self.database.query(
            f"""
            SELECT f.feedback_id, f.timestamp_ms, f.event_date, f.original_question,
                   f.feedback_reason, f.expected_information, f.product, f.category,
                   f.priority, f.severity, f.source_tool, f.review_status,
                   f.manual_review, f.is_noise, f.noise_reason, f.client_type,
                   f.request_id, f.processing_status, f.processing_result,
                   f.processing_reason, f.processing_updated_at,
                   f.processing_updated_by, l.client_ip AS _source_ip
            FROM feedback f JOIN raw_logs l ON l.id=f.log_id
            WHERE {where}
            ORDER BY f.timestamp_ms DESC LIMIT ? OFFSET ?
            """,
            tuple(parameters + [page_size, (page - 1) * page_size]),
        )
        for row in rows:
            row["manual_review"] = bool(row["manual_review"])
            row["is_noise"] = bool(row["is_noise"])
            self._annotate_processing(row)
            self._annotate_source_origin(row)
            row["timestamp"] = self._format_timestamp(row.pop("timestamp_ms"))
        total = int(count_row["count"])
        pages = max(1, (total + page_size - 1) // page_size)
        return {
            "range": {"start_date": start, "end_date": end},
            "items": rows,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "pages": pages,
                "has_previous": page > 1,
                "has_next": page < pages,
                "previous_page": page - 1 if page > 1 else None,
                "next_page": page + 1 if page < pages else None,
            },
            "filters": self.feedback_filters(start, end, include_noise=include_noise),
        }

    def feedback_filters(
        self, start: str, end: str, *, include_noise: bool = False
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        noise_clause = "" if include_noise else " AND is_noise=0"
        for field in ("category", "priority", "severity", "review_status"):
            result[field] = self.database.query(
                f"""
                SELECT {field} AS name, COUNT(*) AS count
                FROM feedback WHERE event_date BETWEEN ? AND ?
                    {noise_clause}
                GROUP BY {field} ORDER BY count DESC
                """,
                (start, end),
            )
        processing_rows = self.database.query(
            f"""
            SELECT processing_status AS name, COUNT(*) AS count
            FROM feedback WHERE event_date BETWEEN ? AND ? {noise_clause}
            GROUP BY processing_status ORDER BY count DESC
            """,
            (start, end),
        )
        result["processing_status"] = [
            {
                "name": row["name"],
                "label": PROCESSING_STATUS_LABELS.get(row["name"], row["name"]),
                "count": int(row["count"]),
            }
            for row in processing_rows
        ]
        origin_rows = self.database.query(
            f"""
            SELECT CASE WHEN l.client_ip=? THEN 1 ELSE 0 END AS is_official,
                   COUNT(*) AS count
            FROM feedback f JOIN raw_logs l ON l.id=f.log_id
            WHERE f.event_date BETWEEN ? AND ? {noise_clause}
            GROUP BY CASE WHEN l.client_ip=? THEN 1 ELSE 0 END
            ORDER BY count DESC
            """,
            (
                self.settings.m5_official_chatbot_ip,
                start,
                end,
                self.settings.m5_official_chatbot_ip,
            ),
        )
        result["source_origin"] = [
            {
                "name": origin,
                "label": SOURCE_ORIGIN_LABELS[origin],
                "count": int(row["count"]),
            }
            for row in origin_rows
            for origin in [M5_OFFICIAL_CHATBOT if row["is_official"] else THIRD_PARTY]
        ]
        return result

    def get_feedback(self, feedback_id: str) -> dict[str, Any] | None:
        row = self.database.query_one(
            """
            SELECT f.feedback_id, f.timestamp_ms, f.event_date, f.original_question,
                   f.feedback_reason, f.expected_information, f.product, f.category,
                   f.priority, f.severity, f.source_tool, f.review_status,
                   f.manual_review, f.is_noise, f.noise_reason, f.client_type,
                   f.user_agent, f.client_fingerprint, f.request_id,
                   f.processing_status, f.processing_result, f.processing_reason,
                   f.processing_updated_at, f.processing_updated_by,
                   l.client_ip AS _source_ip
            FROM feedback f JOIN raw_logs l ON l.id=f.log_id
            WHERE f.feedback_id=?
            """,
            (feedback_id,),
        )
        if not row:
            return None
        row["manual_review"] = bool(row["manual_review"])
        row["is_noise"] = bool(row["is_noise"])
        self._annotate_processing(row)
        self._annotate_source_origin(row)
        row["timestamp"] = self._format_timestamp(row.pop("timestamp_ms"))
        row["processing_history"] = self.database.query(
            """
            SELECT processing_status, processing_result, processing_reason,
                   updated_at, updated_by, source
            FROM feedback_processing_history
            WHERE feedback_id=? ORDER BY id DESC
            """,
            (feedback_id,),
        )
        for history_item in row["processing_history"]:
            history_item["processing_status_label"] = PROCESSING_STATUS_LABELS.get(
                history_item["processing_status"], history_item["processing_status"]
            )
        return row

    def update_feedback_processing(
        self,
        feedback_id: str,
        *,
        status: str,
        result: str = "",
        reason: str = "",
        operator: str = "",
        source: str = "api",
    ) -> dict[str, Any] | None:
        normalized_status = clean_text(status, 30).lower()
        if normalized_status not in PROCESSING_STATUS_LABELS:
            raise ValueError("status must be pending, resolved, or ignored")
        normalized_result = clean_text(result, 20_000)
        normalized_reason = clean_text(reason, 20_000)
        normalized_operator = clean_text(operator, 200) or (
            "MCP Agent" if source == "mcp" else "网页用户"
        )
        if normalized_status == "resolved" and not normalized_result:
            raise ValueError("处理状态为 resolved 时必须填写处理结果")
        if normalized_status == "ignored" and not normalized_reason:
            raise ValueError("处理状态为 ignored 时必须填写不处理原因")
        if normalized_status == "pending":
            normalized_result = ""
        updated_at = datetime.now(ZoneInfo(self.settings.timezone)).isoformat()
        updated = self.database.update_feedback_processing(
            feedback_id,
            status=normalized_status,
            result=normalized_result,
            reason=normalized_reason,
            updated_at=updated_at,
            updated_by=normalized_operator,
            source=clean_text(source, 30) or "api",
        )
        return self.get_feedback(feedback_id) if updated else None

    def _source_origin(self, client_ip: str) -> str:
        if client_ip == self.settings.m5_official_chatbot_ip:
            return M5_OFFICIAL_CHATBOT
        return THIRD_PARTY

    def _annotate_source_origin(self, row: dict[str, Any]) -> None:
        source_origin = self._source_origin(str(row.pop("_source_ip", "")))
        row["source_origin"] = source_origin
        row["source_origin_label"] = SOURCE_ORIGIN_LABELS[source_origin]

    @staticmethod
    def _annotate_processing(row: dict[str, Any]) -> None:
        status = str(row.get("processing_status") or "pending")
        row["processing_status"] = status
        row["processing_status_label"] = PROCESSING_STATUS_LABELS.get(status, status)

    def daily_stats(self, day: str | None = None) -> dict[str, Any]:
        target = day or datetime.now(ZoneInfo(self.settings.timezone)).date().isoformat()
        date.fromisoformat(target)
        result = self.overview(target, target)
        feedback_page = self.list_feedback(
            start_date=target, end_date=target, page_size=20
        )
        result["feedback"] = feedback_page["items"]
        result["feedback_pagination"] = feedback_page["pagination"]
        result["feedback_filters"] = feedback_page["filters"]
        return result

    def weekly_stats(self, week_start: str | None = None) -> dict[str, Any]:
        if week_start:
            start = date.fromisoformat(week_start)
        else:
            today = datetime.now(ZoneInfo(self.settings.timezone)).date()
            start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
        result = self.overview(start.isoformat(), end.isoformat())
        result["week_label"] = f"{start.isoformat()} - {end.isoformat()}"
        result["calendar_week"] = f"{start.isocalendar().year}-W{start.isocalendar().week:02d}"
        feedback_page = self.list_feedback(
            start_date=start.isoformat(), end_date=end.isoformat(), page_size=50
        )
        result["feedback"] = feedback_page["items"]
        result["feedback_pagination"] = feedback_page["pagination"]
        result["feedback_filters"] = feedback_page["filters"]
        return result

    def _format_timestamp(self, timestamp_ms: int) -> str:
        return datetime.fromtimestamp(
            timestamp_ms / 1000, tz=ZoneInfo(self.settings.timezone)
        ).isoformat()
