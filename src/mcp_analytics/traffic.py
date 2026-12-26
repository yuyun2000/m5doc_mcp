"""Classify transport responses without hiding or rewriting HTTP status codes."""

import re

MCP_PATHS = {"/mcp", "/mcp/", "/sse", "/sse/", "/messages", "/messages/"}
OAUTH_DISCOVERY_RE = re.compile(
    r"^/(?:\.well-known/(?:oauth-protected-resource|oauth-authorization-server|openid-configuration)"
    r"(?:/(?:sse|mcp))?|(?:sse|mcp)/\.well-known/"
    r"(?:oauth-protected-resource|oauth-authorization-server|openid-configuration))/?$"
)
TRAFFIC_LABELS = {
    "oauth_discovery": "OAuth/OIDC 发现探测（预期 404）",
    "transport_negotiation": "旧 SSE 地址的 POST 协商（405）",
    "not_found": "其他 404（需排查）",
    "server_error": "HTTP 服务端错误",
    "rate_limited": "按来源 IP 限流",
    "client_error": "其他 HTTP 客户端错误",
    "mcp_transport": "MCP 传输",
    "health_check": "健康检查",
    "other": "其他访问",
}


def classify_http_traffic(method: str, path: str, status: int) -> str:
    if method in {"GET", "HEAD"} and status == 404 and OAUTH_DISCOVERY_RE.fullmatch(path):
        return "oauth_discovery"
    if method == "POST" and path in {"/sse", "/sse/"} and status == 405:
        return "transport_negotiation"
    if status == 404:
        return "not_found"
    if status >= 500:
        return "server_error"
    if status == 429:
        return "rate_limited"
    if status >= 400:
        return "client_error"
    if path in MCP_PATHS:
        return "mcp_transport"
    return "health_check" if path == "/health" else "other"
