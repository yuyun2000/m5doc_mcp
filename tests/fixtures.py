from __future__ import annotations

from typing import Any


def sample_log(
    *,
    event: str,
    offset: str,
    epoch_ms: int = 1_785_595_585_685,
    **overrides: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "__source__": "m5doc-mcp",
        "__path__": "mcp",
        "__package_offset__": offset,
        "__time__": epoch_ms,
        "epoch_ms": epoch_ms,
        "event": event,
        "client_ip": "203.0.113.19",
        "client_fingerprint": "fingerprint-1",
        "user_agent": "codex-mcp-client/0.146.0",
        "mcp_client_name": "mcp",
        "request_id": f"request-{offset}",
        "http_method": "POST",
        "http_path": "/messages/",
    }
    payload.update(overrides)
    return payload


def feedback_log(offset: str = "3", **overrides: Any) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "feedback_id": "feedback-001",
        "original_question": 'CoreS3 显示"准备配置"后如何操作？',
        "feedback": "检索了三次，没有找到对应屏幕状态说明。",
        "expected_information": "补充配网模式、等待时间和失败重试步骤。",
        "product": "CoreS3",
        "category": "missing_documentation",
        "priority": "high",
        "severity": "medium",
        "source_tool": "knowledge_search",
        "review_status": "pending",
        "manual_review": "true",
    }
    defaults.update(overrides)
    return sample_log(event="knowledge_feedback", offset=offset, **defaults)
