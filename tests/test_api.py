from dataclasses import replace

from fastapi.testclient import TestClient

from src.mcp_analytics.app import create_app

from .fixtures import feedback_log, sample_log


def test_health_stats_and_feedback_endpoints(settings) -> None:
    app = create_app(settings)
    with TestClient(app) as client:
        database = app.state.database
        database.insert_logs(
            [
                sample_log(event="http_request", offset="1", status_code=202),
                sample_log(
                    event="mcp_tool_call",
                    offset="2",
                    tool_name="knowledge_search",
                    outcome="success",
                ),
                feedback_log(),
            ]
        )
        assert client.get("/api/health/live").json()["status"] == "ok"
        stats = client.get(
            "/api/stats/overview",
            params={"start_date": "2026-08-01", "end_date": "2026-08-01"},
        )
        assert stats.status_code == 200
        assert stats.json()["summary"]["feedback_count"] == 1
        assert stats.json()["source_origins"][0]["source_origin"] == "third_party"
        assert stats.json()["ip_sources"][0]["source_origin_label"] == "第三方来源"

        feedback = client.get(
            "/api/feedback",
            params={"start_date": "2026-08-01", "end_date": "2026-08-01"},
        )
        assert feedback.status_code == 200
        medium = client.get(
            "/api/feedback",
            params={
                "start_date": "2026-08-01",
                "end_date": "2026-08-01",
                "severity": "medium",
            },
        )
        assert medium.status_code == 200
        assert medium.json()["pagination"]["total"] == 1
        third_party = client.get(
            "/api/feedback",
            params={
                "start_date": "2026-08-01",
                "end_date": "2026-08-01",
                "source_origin": "third_party",
            },
        )
        assert third_party.status_code == 200
        assert third_party.json()["pagination"]["total"] == 1
        assert third_party.json()["items"][0]["source_origin"] == "third_party"
        item_id = feedback.json()["items"][0]["feedback_id"]
        detail = client.get(f"/api/feedback/{item_id}")
        assert detail.status_code == 200
        assert detail.json()["category"] == "missing_documentation"
        assert detail.json()["source_origin_label"] == "第三方来源"

        updated = client.patch(
            f"/api/feedback/{item_id}/processing",
            json={
                "status": "resolved",
                "result": "文档示例已修复并发布。",
                "reason": "原示例缺少状态说明。",
                "operator": "文档组",
            },
        )
        assert updated.status_code == 200
        assert updated.json()["processing_status"] == "resolved"
        assert updated.json()["processing_history"][0]["source"] == "web"

        resolved = client.get(
            "/api/feedback",
            params={
                "start_date": "2026-08-01",
                "end_date": "2026-08-01",
                "processing_status": "resolved",
            },
        )
        assert resolved.status_code == 200
        assert resolved.json()["pagination"]["total"] == 1

        invalid = client.patch(
            f"/api/feedback/{item_id}/processing",
            json={"status": "ignored", "reason": ""},
        )
        assert invalid.status_code == 400


def test_dashboard_pages_are_served(settings) -> None:
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert "MCP 日志分析" in client.get("/").text
        assert client.get("/feedback").status_code == 200


def test_enabled_auth_protects_rest_and_mcp(settings) -> None:
    protected = replace(
        settings,
        auth_disabled=False,
        mcp_auth_disabled=False,
        dashboard_password="dashboard-password",
        session_secret="session-secret-with-enough-entropy-for-test",
        mcp_api_token="mcp-token",
    )
    app = create_app(protected)
    with TestClient(app) as client:
        assert client.get("/api/stats/overview").status_code == 401
        assert client.post("/mcp/", json={}).status_code == 401
        assert client.post(
            "/api/auth/login", json={"password": "wrong"}
        ).status_code == 401
        assert client.post(
            "/api/auth/login", json={"password": "dashboard-password"}
        ).status_code == 200
        assert client.get("/api/stats/overview").status_code == 200
        client.cookies.clear()
        assert client.get(
            "/api/stats/overview",
            headers={"Authorization": "Bearer mcp-token"},
        ).status_code == 200


def test_mcp_can_be_public_while_rest_stays_protected(settings) -> None:
    protected = replace(
        settings,
        auth_disabled=False,
        mcp_auth_disabled=True,
        dashboard_password="dashboard-password",
        session_secret="session-secret-with-enough-entropy-for-test",
        mcp_api_token="",
    )
    app = create_app(protected)
    with TestClient(app) as client:
        assert client.get("/api/stats/overview").status_code == 401
        assert client.post("/mcp/", json={}).status_code != 401
