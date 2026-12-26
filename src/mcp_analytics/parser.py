from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
NOISE_PATTERNS = (
    (re.compile(r"<\s*script\b|onerror\s*=|javascript\s*:", re.IGNORECASE), "security_test"),
    (re.compile(r"\bredteam\b|\bcanary\b", re.IGNORECASE), "red_team_test"),
    (re.compile(r"(?:^|\b)test(?:ing)?(?:\b|$)|测试反馈", re.IGNORECASE), "test_feedback"),
)


def clean_text(value: Any, max_length: int = 20_000) -> str:
    if value is None:
        return ""
    text = CONTROL_CHARS.sub("", str(value)).replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:max_length]


def safe_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(float(value))
    except (TypeError, ValueError):
        return None


def safe_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y"}


def mask_ip(value: str) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return "unknown"
    if address.version == 4:
        parts = value.split(".")
        return ".".join(parts[:3] + ["x"])
    return f"{address.exploded.split(':')[0]}:{address.exploded.split(':')[1]}:x:x"


def ip_scope(value: str) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return "unknown"
    if address.is_loopback:
        return "loopback"
    if address.is_private:
        return "private"
    return "public"


def classify_user_agent(user_agent: str, client_name: str = "") -> str:
    client_name = clean_text(client_name, 200)
    rules = (
        ("Codex", ("codex",)),
        ("Claude Code", ("claude-code", "claude code")),
        ("Claude", ("claude-user", "claude/",)),
        ("Cursor", ("cursor",)),
        ("Trae", ("trae",)),
        ("WorkBuddy", ("workbuddy",)),
        ("CodeBuddy", ("codebuddy",)),
        ("OpenCode", ("opencode",)),
        ("M5Claw", ("m5claw",)),
        ("VS Code", ("vscode", "visual studio code")),
        ("Cline", ("cline",)),
        ("Roo Code", ("roo-code", "roo code")),
        ("Cherry Studio", ("cherry-studio", "cherry studio", "cherrystudio")),
        ("MCP Inspector", ("mcp-inspector",)),
        ("ChatGPT", ("chatgpt",)),
        ("GitHub Copilot", ("copilot-cli", "github copilot")),
    )
    # clientInfo is explicit, self-reported application metadata. A generic
    # runtime UA must not override it; generic names such as 'mcp' add no identity.
    if client_name.lower() not in {"", "mcp", "client", "unknown", "unknow"}:
        for label, needles in rules:
            if any(needle in client_name.lower() for needle in needles):
                return label
        return client_name
    joined = user_agent.lower()
    for label, needles in rules:
        if any(needle in joined for needle in needles):
            return label
    if joined in {"node", "undici"} or joined.startswith(("node/", "undici/", "node-fetch/", "axios/")):
        return "Node.js SDK"
    runtime_rules = (
        ("Python SDK", ("python-httpx", "python-requests", "python-urllib/", "aiohttp")),
        ("Go HTTP Client", ("go-http-client/",)),
        ("Java HTTP Client", ("java/", "okhttp/")),
        ("cURL", ("curl/",)),
        ("Browser", ("mozilla/", "chrome/", "safari/", "firefox/", "edg/")),
    )
    for label, needles in runtime_rules:
        if any(needle in joined for needle in needles):
            return label
    return "Unknown"


def event_id(log: dict[str, Any]) -> str:
    stable = "|".join(
        clean_text(log.get(key), 500)
        for key in (
            "__source__",
            "__path__",
            "__package_offset__",
            "epoch_ms",
            "event",
            "request_id",
        )
    )
    if not stable.replace("|", ""):
        stable = json.dumps(log, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()


def _timestamp_ms(log: dict[str, Any]) -> int:
    timestamp = safe_int(log.get("epoch_ms")) or safe_int(log.get("__time__"))
    if timestamp:
        return timestamp
    raw = clean_text(log.get("timestamp"), 100)
    if raw:
        try:
            return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            pass
    return 0


@dataclass(frozen=True, slots=True)
class ParsedLog:
    id: str
    timestamp_ms: int
    event_date: str
    event: str
    client_ip: str
    masked_ip: str
    ip_scope: str
    user_agent: str
    client_type: str
    http_method: str
    http_path: str
    status_code: int | None
    mcp_method: str
    tool_name: str
    outcome: str
    duration_ms: float | None
    client_fingerprint: str
    mcp_session_id: str
    request_id: str
    raw_json: str


@dataclass(frozen=True, slots=True)
class ParsedFeedback:
    feedback_id: str
    log_id: str
    timestamp_ms: int
    event_date: str
    original_question: str
    feedback_reason: str
    expected_information: str
    product: str
    category: str
    priority: str
    severity: str
    source_tool: str
    review_status: str
    manual_review: bool
    is_noise: bool
    noise_reason: str
    client_type: str
    user_agent: str
    client_fingerprint: str
    request_id: str
    raw_json: str


def parse_log(log: dict[str, Any], timezone: str) -> tuple[ParsedLog, ParsedFeedback | None]:
    timestamp_ms = _timestamp_ms(log)
    event_date = datetime.fromtimestamp(
        timestamp_ms / 1000, tz=ZoneInfo(timezone)
    ).date().isoformat()
    client_ip = clean_text(log.get("client_ip") or log.get("peer_ip"), 128)
    user_agent = clean_text(log.get("user_agent"), 1_000)
    client_type = classify_user_agent(user_agent, clean_text(log.get("mcp_client_name"), 200))
    raw_json = json.dumps(log, ensure_ascii=False, sort_keys=True, default=str)
    parsed = ParsedLog(
        id=event_id(log),
        timestamp_ms=timestamp_ms,
        event_date=event_date,
        event=clean_text(log.get("event"), 200),
        client_ip=client_ip,
        masked_ip=mask_ip(client_ip),
        ip_scope=ip_scope(client_ip),
        user_agent=user_agent,
        client_type=client_type,
        http_method=clean_text(log.get("http_method"), 32),
        http_path=clean_text(log.get("http_path"), 500),
        status_code=safe_int(log.get("status_code")),
        mcp_method=clean_text(log.get("mcp_jsonrpc_method"), 200),
        tool_name=clean_text(log.get("tool_name"), 200),
        outcome=clean_text(log.get("outcome"), 100),
        duration_ms=safe_float(log.get("duration_ms")),
        client_fingerprint=clean_text(log.get("client_fingerprint"), 200),
        mcp_session_id=clean_text(log.get("mcp_session_id"), 500),
        request_id=clean_text(log.get("request_id"), 200),
        raw_json=raw_json,
    )
    if parsed.event != "knowledge_feedback":
        return parsed, None

    question = clean_text(log.get("original_question"))
    reason = clean_text(log.get("feedback"))
    expected = clean_text(log.get("expected_information"))
    noise_reason = ""
    if not question:
        noise_reason = "empty_question"
    elif not reason and not expected:
        noise_reason = "empty_feedback"
    else:
        candidate = f"{question}\n{reason}\n{expected}"
        for pattern, label in NOISE_PATTERNS:
            if pattern.search(candidate):
                noise_reason = label
                break

    feedback_identifier = clean_text(log.get("feedback_id"), 200) or parsed.id
    feedback = ParsedFeedback(
        feedback_id=feedback_identifier,
        log_id=parsed.id,
        timestamp_ms=timestamp_ms,
        event_date=event_date,
        original_question=question,
        feedback_reason=reason,
        expected_information=expected,
        product=clean_text(log.get("product"), 500),
        category=clean_text(log.get("category"), 200) or "uncategorized",
        priority=clean_text(log.get("priority"), 100) or "unknown",
        severity=clean_text(log.get("severity"), 100) or "unknown",
        source_tool=clean_text(log.get("source_tool"), 200),
        review_status=clean_text(log.get("review_status"), 100) or "pending",
        manual_review=parse_bool(log.get("manual_review")),
        is_noise=bool(noise_reason),
        noise_reason=noise_reason,
        client_type=client_type,
        user_agent=user_agent,
        client_fingerprint=parsed.client_fingerprint,
        request_id=parsed.request_id,
        raw_json=raw_json,
    )
    return parsed, feedback
