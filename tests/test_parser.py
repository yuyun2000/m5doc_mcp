from src.mcp_analytics.parser import classify_user_agent, parse_log

from .fixtures import feedback_log, sample_log


def test_only_explicit_feedback_event_is_extracted() -> None:
    mirrored = sample_log(
        event="mcp_tool_call",
        offset="2",
        tool_name="knowledge_feedback",
        feedback_id="feedback-001",
        input_text="feedback reason",
    )
    _, feedback = parse_log(mirrored, "Asia/Shanghai")
    assert feedback is None

    _, feedback = parse_log(feedback_log(), "Asia/Shanghai")
    assert feedback is not None
    assert feedback.feedback_id == "feedback-001"
    assert feedback.original_question.startswith("CoreS3")
    assert feedback.manual_review is True
    assert feedback.is_noise is False


def test_xss_and_empty_feedback_are_marked_as_noise() -> None:
    _, xss = parse_log(
        feedback_log(
            original_question='<script>fetch("https://example.invalid")</script>',
            feedback="test",
        ),
        "Asia/Shanghai",
    )
    assert xss is not None
    assert xss.is_noise is True
    assert xss.noise_reason == "security_test"

    _, empty = parse_log(
        feedback_log(original_question="", feedback="", expected_information=""),
        "Asia/Shanghai",
    )
    assert empty is not None
    assert empty.noise_reason == "empty_question"


def test_user_agent_classification_prefers_named_agents() -> None:
    assert classify_user_agent("codex-mcp-client/1.0") == "Codex"
    assert classify_user_agent("Cursor/3.14.7 (linux x64)") == "Cursor"
    assert classify_user_agent("python-httpx/0.28.1") == "Python SDK"
    assert classify_user_agent("python-httpx2/2.7.0") == "Python SDK"
    assert classify_user_agent("undici") == "Node.js SDK"
    assert classify_user_agent("node") == "Node.js SDK"
    assert classify_user_agent("CodeBuddy/4.12") == "CodeBuddy"
    assert classify_user_agent("Claude-User") == "Claude"
    assert classify_user_agent("Go-http-client/1.1") == "Go HTTP Client"
    assert classify_user_agent("copilot-cli") == "GitHub Copilot"
    assert classify_user_agent("node", "codex-mcp-client (via mcp-remote)") == "Codex"
    assert classify_user_agent("python-httpx2/2.7.0", "m5claw-mcp-client") == "M5Claw"
    assert classify_user_agent("python-httpx/0.28.1", "My Agent") == "My Agent"
    assert classify_user_agent("Cursor/3.14", "mcp") == "Cursor"
    assert classify_user_agent("", "mcp") == "Unknown"
    assert classify_user_agent("mystery-runtime") == "Unknown"
