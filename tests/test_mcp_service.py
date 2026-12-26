import asyncio

from src.mcp_analytics.analytics import AnalyticsService
from src.mcp_analytics.database import Database
from src.mcp_analytics.mcp_service import create_mcp_server
from src.mcp_analytics.sync import SyncService
from src.mcp_analytics.tls_client import TLSLogClient

from .fixtures import feedback_log


def test_mcp_feedback_can_retrieve_page_two_and_filter_severity(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    database.insert_logs(
        [
            feedback_log(
                offset=str(index + 10),
                feedback_id=f"feedback-{index}",
                severity="medium" if index < 2 else "high",
            )
            for index in range(3)
        ]
    )
    database.insert_logs(
        [
            feedback_log(
                offset="99",
                feedback_id="official-feedback",
                client_ip="47.113.125.164",
                severity="high",
            )
        ]
    )
    analytics = AnalyticsService(settings, database)
    sync_service = SyncService(settings, database, TLSLogClient(settings))
    server = create_mcp_server(analytics, sync_service)

    _, page_two = asyncio.run(
        server.call_tool(
            "list_feedback",
            {
                "start_date": "2026-08-01",
                "end_date": "2026-08-01",
                "severity": "medium",
                "source_origin": "third_party",
                "page": 2,
                "page_size": 1,
            },
        )
    )

    assert page_two["pagination"] == {
        "page": 2,
        "page_size": 1,
        "total": 2,
        "pages": 2,
        "has_previous": True,
        "has_next": False,
        "previous_page": 1,
        "next_page": None,
    }
    assert len(page_two["items"]) == 1
    assert page_two["items"][0]["priority"] == "high"
    assert page_two["items"][0]["severity"] == "medium"
    assert page_two["items"][0]["source_origin"] == "third_party"

    _, official = asyncio.run(
        server.call_tool(
            "list_feedback",
            {
                "start_date": "2026-08-01",
                "end_date": "2026-08-01",
                "source_origin": "m5_official_chatbot",
            },
        )
    )
    assert official["pagination"]["total"] == 1
    assert official["items"][0]["source_origin_label"] == (
        "M5 官方智能客服 Chatbot"
    )


def test_mcp_can_update_and_filter_feedback_processing_status(settings) -> None:
    database = Database(settings.database_path, settings.timezone)
    database.initialize()
    database.insert_logs([feedback_log()])
    analytics = AnalyticsService(settings, database)
    sync_service = SyncService(settings, database, TLSLogClient(settings))
    server = create_mcp_server(analytics, sync_service)

    _, invalid = asyncio.run(
        server.call_tool(
            "update_feedback_status",
            {"feedback_id": "feedback-001", "status": "resolved"},
        )
    )
    assert invalid["updated"] is False
    assert "必须填写处理结果" in invalid["error"]

    _, updated = asyncio.run(
        server.call_tool(
            "update_feedback_status",
            {
                "feedback_id": "feedback-001",
                "status": "resolved",
                "result": "已经补充缺失章节。",
                "reason": "文档覆盖不完整。",
                "operator": "Codex",
            },
        )
    )
    assert updated["updated"] is True
    assert updated["item"]["processing_status"] == "resolved"
    assert updated["item"]["processing_updated_by"] == "Codex"
    assert updated["item"]["processing_history"][0]["source"] == "mcp"

    _, resolved = asyncio.run(
        server.call_tool(
            "list_feedback",
            {
                "start_date": "2026-08-01",
                "end_date": "2026-08-01",
                "processing_status": "resolved",
            },
        )
    )
    assert resolved["pagination"]["total"] == 1
