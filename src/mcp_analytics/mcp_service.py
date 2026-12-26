from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from .analytics import AnalyticsService
from .sync import SyncService


def create_mcp_server(
    analytics: AnalyticsService, sync_service: SyncService
) -> FastMCP:
    server = FastMCP(
        name="mcp-log-analytics",
        instructions=(
            "查询 M5Stack 文档 MCP 的实时使用统计与知识反馈。"
            "所有日期使用 YYYY-MM-DD，时区由服务端配置。"
            "统计页面数据使用 get_stats，同步状态使用 get_sync_status。"
            "Feedback 列表使用 list_feedback，并在 pagination.has_next 为 true 时"
            "按 next_page 继续查询；完整详情使用 get_feedback。"
            "Feedback 人工处理状态使用 update_feedback_status 更新；resolved 必须"
            "填写 result，ignored 必须填写 reason。"
            "priority 与 severity 是上游日志中的两个独立字段，不要合并解释。"
            "source_origin=m5_official_chatbot 表示来源 IP 为配置的 M5 官方智能"
            "客服 Chatbot，其他 IP 统一标记为 third_party。"
        ),
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
    )

    @server.tool()
    def get_daily_stats(day: str | None = None) -> dict[str, Any]:
        """查询某日统计与首批反馈；反馈分页元数据会标明是否需继续查询。"""
        return analytics.daily_stats(day)

    @server.tool()
    def get_weekly_stats(week_start: str | None = None) -> dict[str, Any]:
        """查询从周一开始的周统计与首批反馈；分页元数据会标明是否截断。"""
        return analytics.weekly_stats(week_start)

    @server.tool()
    def get_stats(start_date: str, end_date: str) -> dict[str, Any]:
        """查询自定义日期范围内的趋势、IP 来源、客户端与工具使用统计。"""
        return analytics.overview(start_date, end_date)

    @server.tool()
    def list_feedback(
        start_date: str | None = None,
        end_date: str | None = None,
        query: str | None = None,
        category: str | None = None,
        priority: str | None = None,
        severity: str | None = None,
        source_origin: str | None = None,
        processing_status: Literal["pending", "resolved", "ignored"] | None = None,
        include_noise: bool = False,
        page: int = 1,
        page_size: int = 50,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """分页列出反馈，可按处理状态、分类、优先级、严重度和来源筛选。"""
        effective_page_size = limit if limit is not None else page_size
        return analytics.list_feedback(
            start_date=start_date,
            end_date=end_date,
            query=query,
            category=category,
            priority=priority,
            severity=severity,
            source_origin=source_origin,
            processing_status=processing_status,
            include_noise=include_noise,
            page=page,
            page_size=effective_page_size,
        )

    @server.tool()
    def get_feedback(feedback_id: str) -> dict[str, Any]:
        """获取反馈原文、当前处理结论和完整处理历史。"""
        item = analytics.get_feedback(feedback_id)
        if item is None:
            return {"found": False, "feedback_id": feedback_id}
        return {"found": True, "item": item}

    @server.tool()
    def update_feedback_status(
        feedback_id: str,
        status: Literal["pending", "resolved", "ignored"],
        result: str = "",
        reason: str = "",
        operator: str = "MCP Agent",
    ) -> dict[str, Any]:
        """更新处理状态；已处理需填写 result，不处理需填写 reason。"""
        try:
            item = analytics.update_feedback_processing(
                feedback_id,
                status=status,
                result=result,
                reason=reason,
                operator=operator,
                source="mcp",
            )
        except ValueError as exc:
            return {
                "updated": False,
                "feedback_id": feedback_id,
                "error": str(exc),
            }
        if item is None:
            return {
                "updated": False,
                "feedback_id": feedback_id,
                "error": "Feedback not found",
            }
        return {"updated": True, "item": item}

    @server.tool()
    def get_sync_status() -> dict[str, Any]:
        """查看火山日志同步覆盖范围、最近一次结果和当前同步进度。"""
        return sync_service.status()

    return server
