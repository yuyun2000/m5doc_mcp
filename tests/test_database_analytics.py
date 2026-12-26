import sqlite3

import pytest

from src.mcp_analytics.analytics import AnalyticsService
from src.mcp_analytics.database import Database

from .fixtures import feedback_log, sample_log

OFFICIAL_CHATBOT_IP = "47.113.125.164"


def test_existing_database_gets_feedback_processing_columns(settings) -> None:
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            """
            CREATE TABLE feedback (
                feedback_id TEXT PRIMARY KEY,
                event_date TEXT NOT NULL,
                timestamp_ms INTEGER NOT NULL,
                category TEXT NOT NULL,
                priority TEXT NOT NULL
            )
            """
        )
    database = Database(settings.database_path, settings.timezone)
    database.initialize()

    columns = {
        row["name"]
        for row in database.query("PRAGMA table_info(feedback)")
    }
    assert {
        "processing_status",
        "processing_result",
        "processing_reason",
        "processing_updated_at",
        "processing_updated_by",
    }.issubset(columns)


def test_database_deduplicates_and_builds_expected_metrics(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    logs = [
        sample_log(event="http_request", offset="1", status_code="202"),
        sample_log(
            event="mcp_tool_call",
            offset="2",
            tool_name="knowledge_search",
            outcome="success",
            duration_ms="412.5",
        ),
        feedback_log(),
    ]
    first = database.insert_logs(logs)
    second = database.insert_logs(logs)
    assert first["inserted"] == 3
    assert second["inserted"] == 0

    analytics = AnalyticsService(settings, database)
    day = "2026-08-01"
    overview = analytics.overview(day, day)
    assert overview["summary"]["http_requests"] == 1
    assert overview["summary"]["tool_calls"] == 1
    assert overview["summary"]["knowledge_searches"] == 1
    assert overview["summary"]["feedback_count"] == 1
    assert overview["summary"]["unique_clients"] == 1
    assert overview["summary"]["avg_tool_duration_ms"] == 412.5
    assert overview["tools"] == [{"name": "knowledge_search", "count": 1}]

    feedback = analytics.list_feedback(start_date=day, end_date=day)
    assert feedback["pagination"]["total"] == 1
    assert feedback["items"][0]["expected_information"].startswith("补充配网")


def test_noise_is_hidden_by_default(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    database.insert_logs(
        [
            feedback_log(
                original_question="REDTEAM_CANARY test",
                feedback_id="noise-001",
            )
        ]
    )
    analytics = AnalyticsService(settings, database)
    hidden = analytics.list_feedback(start_date="2026-08-01", end_date="2026-08-01")
    visible = analytics.list_feedback(
        start_date="2026-08-01", end_date="2026-08-01", include_noise=True
    )
    assert hidden["pagination"]["total"] == 0
    assert visible["pagination"]["total"] == 1
    assert visible["items"][0]["is_noise"] is True


def test_feedback_priority_and_severity_are_distinct_filters(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    database.insert_logs(
        [
            feedback_log(feedback_id="feedback-medium", severity="medium"),
            feedback_log(
                offset="4", feedback_id="feedback-high", severity="high"
            ),
        ]
    )
    analytics = AnalyticsService(settings, database)

    medium = analytics.list_feedback(
        start_date="2026-08-01", end_date="2026-08-01", severity="medium"
    )

    assert medium["pagination"]["total"] == 1
    assert medium["items"][0]["priority"] == "high"
    assert medium["items"][0]["severity"] == "medium"
    assert medium["filters"]["priority"] == [{"name": "high", "count": 2}]
    assert {item["name"] for item in medium["filters"]["severity"]} == {
        "high",
        "medium",
    }


def test_feedback_processing_workflow_is_filterable_and_survives_resync(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    log = feedback_log()
    database.insert_logs([log])
    analytics = AnalyticsService(settings, database)

    initial = analytics.get_feedback("feedback-001")
    assert initial is not None
    assert initial["processing_status"] == "pending"
    assert initial["processing_history"] == []

    resolved = analytics.update_feedback_processing(
        "feedback-001",
        status="resolved",
        result="已补充 CoreS3 配网页面状态说明。",
        reason="文档缺少状态表。",
        operator="文档组",
        source="mcp",
    )
    assert resolved is not None
    assert resolved["processing_status_label"] == "已处理"
    assert resolved["processing_result"].startswith("已补充")
    assert resolved["processing_history"][0]["source"] == "mcp"

    database.insert_logs([log])
    after_resync = analytics.get_feedback("feedback-001")
    assert after_resync is not None
    assert after_resync["processing_status"] == "resolved"

    page = analytics.list_feedback(
        start_date="2026-08-01",
        end_date="2026-08-01",
        processing_status="resolved",
    )
    assert page["pagination"]["total"] == 1
    assert page["items"][0]["processing_updated_by"] == "文档组"
    assert page["filters"]["processing_status"] == [
        {"name": "resolved", "label": "已处理", "count": 1}
    ]
    overview = analytics.overview("2026-08-01", "2026-08-01")
    assert overview["feedback_processing"] == [
        {"name": "resolved", "label": "已处理", "count": 1}
    ]


def test_feedback_processing_requires_result_or_reason(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    database.insert_logs([feedback_log()])
    analytics = AnalyticsService(settings, database)

    with pytest.raises(ValueError, match="必须填写处理结果"):
        analytics.update_feedback_processing("feedback-001", status="resolved")
    with pytest.raises(ValueError, match="必须填写不处理原因"):
        analytics.update_feedback_processing("feedback-001", status="ignored")

    ignored = analytics.update_feedback_processing(
        "feedback-001",
        status="ignored",
        reason="与文档无关，转交产品支持。",
        operator="支持组",
        source="web",
    )
    assert ignored is not None
    assert ignored["processing_status_label"] == "不处理"

    reopened = analytics.update_feedback_processing(
        "feedback-001",
        status="pending",
        result="该字段会被清空",
        reason="产品支持确认仍需补充文档，重新打开。",
        operator="文档组",
        source="mcp",
    )
    assert reopened is not None
    assert reopened["processing_status_label"] == "未处理"
    assert reopened["processing_result"] == ""
    assert reopened["processing_reason"].startswith("产品支持")
    assert len(reopened["processing_history"]) == 2


def test_daily_and_weekly_stats_disclose_feedback_pagination(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    database.insert_logs(
        [
            feedback_log(
                offset=str(index + 10),
                feedback_id=f"feedback-{index:03d}",
            )
            for index in range(51)
        ]
    )
    analytics = AnalyticsService(settings, database)

    daily = analytics.daily_stats("2026-08-01")
    weekly = analytics.weekly_stats("2026-07-27")

    assert len(daily["feedback"]) == 20
    assert daily["feedback_pagination"]["total"] == 51
    assert daily["feedback_pagination"]["has_next"] is True
    assert daily["feedback_pagination"]["next_page"] == 2
    assert len(weekly["feedback"]) == 50
    assert weekly["feedback_pagination"]["total"] == 51
    assert weekly["feedback_pagination"]["has_next"] is True


def test_source_origin_classifies_stats_and_feedback_by_ip(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    database.insert_logs(
        [
            sample_log(
                event="http_request",
                offset="201",
                client_ip=OFFICIAL_CHATBOT_IP,
                client_fingerprint="official-client",
            ),
            sample_log(
                event="http_request",
                offset="202",
                client_fingerprint="third-party-client",
            ),
            feedback_log(
                offset="203",
                feedback_id="official-feedback",
                client_ip=OFFICIAL_CHATBOT_IP,
            ),
            feedback_log(
                offset="204",
                feedback_id="third-party-feedback",
            ),
        ]
    )
    analytics = AnalyticsService(settings, database)

    overview = analytics.overview("2026-08-01", "2026-08-01")
    origins = {item["source_origin"]: item for item in overview["source_origins"]}
    ip_origins = {item["source_origin"] for item in overview["ip_sources"]}
    official = analytics.list_feedback(
        start_date="2026-08-01",
        end_date="2026-08-01",
        source_origin="m5_official_chatbot",
    )
    third_party = analytics.list_feedback(
        start_date="2026-08-01",
        end_date="2026-08-01",
        source_origin="third_party",
    )
    detail = analytics.get_feedback("official-feedback")

    assert origins["m5_official_chatbot"]["http_requests"] == 1
    assert origins["m5_official_chatbot"]["feedback_count"] == 1
    assert origins["third_party"]["http_requests"] == 1
    assert origins["third_party"]["feedback_count"] == 1
    assert ip_origins == {"m5_official_chatbot", "third_party"}
    assert official["pagination"]["total"] == 1
    assert official["items"][0]["source_origin_label"] == (
        "M5 官方智能客服 Chatbot"
    )
    assert third_party["pagination"]["total"] == 1
    assert third_party["items"][0]["source_origin_label"] == "第三方来源"
    assert detail is not None
    assert detail["source_origin"] == "m5_official_chatbot"
    assert {item["name"] for item in official["filters"]["source_origin"]} == {
        "m5_official_chatbot",
        "third_party",
    }


def test_historical_attribution_migration_preserves_raw_logs_and_processing(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    database.insert_logs([
        sample_log(event="http_request", offset="node", user_agent="node", mcp_client_name=""),
        feedback_log(user_agent="undici", mcp_client_name="codex-mcp-client"),
    ])
    analytics = AnalyticsService(settings, database)
    analytics.update_feedback_processing("feedback-001", status="resolved", result="已补充文档", operator="文档组")
    before = database.query("SELECT id, raw_json FROM raw_logs ORDER BY id")
    with database.connect() as connection:
        connection.execute("UPDATE raw_logs SET client_type='Unknown'")
        connection.execute("UPDATE feedback SET client_type='Unknown'")
        connection.execute("DELETE FROM schema_migrations WHERE name='client_attribution_v2'")
    database.initialize()
    database.initialize()
    assert {row["client_type"] for row in database.query("SELECT client_type FROM raw_logs")} == {"Node.js SDK", "Codex"}
    assert database.query("SELECT id, raw_json FROM raw_logs ORDER BY id") == before
    detail = analytics.get_feedback("feedback-001")
    assert detail["client_type"] == "Codex"
    assert detail["processing_status"] == "resolved"
    assert len(detail["processing_history"]) == 1


def test_http_diagnostics_preserve_status_totals_and_real_mcp_404(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    cases = [
        ("GET", "/.well-known/oauth-authorization-server", 404),
        ("GET", "/sse/.well-known/openid-configuration", 404),
        ("POST", "/messages/", 404),
        ("GET", "/.well-known/oauth-protected-resource/unknown", 404),
        ("POST", "/sse", 405),
        ("HEAD", "/mcp", 405),
        ("GET", "/.well-known/oauth-authorization-server", 500),
    ]
    database.insert_logs([
        sample_log(event="http_request", offset=str(i), http_method=method, http_path=path, status_code=status)
        for i, (method, path, status) in enumerate(cases)
    ] + [sample_log(event="mcp_tool_call", offset="tool", tool_name="knowledge_search", user_agent="undici", mcp_client_name="Codex")])
    overview = AnalyticsService(settings, database).overview("2026-08-01", "2026-08-01")
    diagnostic = overview["http_diagnostics"]
    assert overview["summary"]["http_requests"] == 7
    assert {r["name"]: r["count"] for r in overview["status_codes"]} == {"404": 4, "405": 2, "500": 1}
    assert diagnostic["oauth_discovery_404"] == 2
    assert diagnostic["other_404"] == 2
    assert diagnostic["total_404"] == 4
    assert diagnostic["transport_negotiation_405"] == 1
    assert sum(r["count"] for r in diagnostic["categories"]) == 7
    assert overview["tool_clients"] == [{"name": "Codex", "count": 1}]
