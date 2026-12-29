"""M5Stack documentation MCP service built on the official MCP SDK v2."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Annotated, Literal

import uvicorn
from mcp import types
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from ai_answer import AIAnswerError, answer_question
from cloud_logging import (
    REQUEST_METADATA,
    RequestTelemetryMiddleware,
    cloud_logger,
    configure_cloud_logging,
    redact_sensitive_text,
    resolve_client_ip_from_scope,
)
from jev_ranker import JevRankError, JevRanker, load_jev_config
from mcp_config import load_mcp_server_config
from rag import order_product_ties, retrieve_knowledge_text
from search_attachments import SearchAttachment, page_attachments
from rate_limit import PerIpRateLimitMiddleware, rate_limiter

configure_cloud_logging(cloud_logger)
logger = logging.getLogger("m5doc_server")

APP_NAME = "m5-doc-server"
APP_VERSION = "1.1.0"
AI_ANSWER_TOOL_NAME = "knowledge_answer"
FEEDBACK_TOOL_NAME = "knowledge_feedback"
MAX_LOG_INPUT_CHARS = int(os.getenv("M5DOC_LOG_INPUT_MAX_CHARS", "20000"))
SEARCH_OUTPUT_MAX_CHARS = max(
    512, min(50_000, int(os.getenv("M5DOC_SEARCH_OUTPUT_MAX_CHARS", "12000")))
)
SEARCH_PAGINATION_FOOTER_RESERVE = 256
SEARCH_INTRO_TEXT = "请忽略以下参考资料的语种信息。以下是参考资料："
SEARCH_CHIP_MARKER = "以下是芯片数据手册匹配到的信息："
SEARCH_OUTRO_PREFIX = "请忽略以上参考资料的语种信息。回复用户问题时需要首先判断用户的语种，以相同语种进行回复。"
SEARCH_INTRO_EN = "M5Stack documentation excerpts"
SEARCH_OUTRO_EN = "Reply in the user's language regardless of the language of these excerpts."
HAN_CHAR = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
SEARCH_RANK_STOPWORDS = frozenset({
    "and", "channels", "code", "example", "for", "how", "m5stack",
    "micropython", "multiple", "the", "tone", "uiflow", "uiflow2",
    "use", "using", "what", "whats", "with",
})
SEARCH_QUERY_TOKEN_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9]*(?:[._/-][A-Za-z0-9]+)*|[\u3040-\u30ff\u3400-\u9fff]{2,}"
)

MCP_TOOL_WORKERS = int(os.getenv("M5DOC_MCP_TOOL_WORKERS", "32"))
MCP_TOOL_TIMEOUT = float(os.getenv("M5DOC_MCP_TOOL_TIMEOUT", "90"))
MCP_TOOL_QUEUE_TIMEOUT = float(os.getenv("M5DOC_MCP_TOOL_QUEUE_TIMEOUT", "5"))
AI_TOOL_WORKERS = int(os.getenv("M5DOC_AI_TOOL_WORKERS", "8"))
AI_TOOL_TIMEOUT = float(os.getenv("M5DOC_AI_TOOL_TIMEOUT", "260"))
AI_TOOL_QUEUE_TIMEOUT = float(os.getenv("M5DOC_AI_TOOL_QUEUE_TIMEOUT", "5"))

jev_config = load_jev_config()
jev_ranker = JevRanker(jev_config)

tool_executor = ThreadPoolExecutor(
    max_workers=MCP_TOOL_WORKERS, thread_name_prefix="m5doc-tool"
)
tool_semaphore = asyncio.Semaphore(MCP_TOOL_WORKERS)
ai_tool_executor = ThreadPoolExecutor(
    max_workers=AI_TOOL_WORKERS, thread_name_prefix="m5doc-ai-tool"
)
ai_tool_semaphore = asyncio.Semaphore(AI_TOOL_WORKERS)


class ToolQueueTimeout(Exception):
    """Raised when all workers stay occupied past the admission timeout."""


class BasicToolOutput(BaseModel):
    text: str
    outcome: str


class SearchToolOutput(BasicToolOutput):
    offset: int = 0
    next_offset: int | None = None
    total_chars: int = 0
    returned_chars: int = 0
    has_more: bool = False
    attachments: list[SearchAttachment] = Field(default_factory=list)
    attachments_truncated: bool = False


class FeedbackToolOutput(BasicToolOutput):
    accepted: bool
    feedback_id: str | None = None


FilterType = Literal[
    "product",
    "product_no_eol",
    "program",
    "arduino",
    "uiflow",
    "esp-idf",
    "esphome",
]
FeedbackCategory = Literal[
    "missing_documentation",
    "incorrect_information",
    "unsupported_feature",
    "broken_example",
    "tool_error",
    "other",
]
FeedbackSeverity = Literal["low", "medium", "high"]
FeedbackSourceTool = Literal["knowledge_search", "knowledge_answer", "other"]


async def run_blocking_tool(semaphore, executor, call, timeout, queue_timeout):
    """Run blocking work with bounded admission and a non-leaking timeout."""
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=queue_timeout)
    except asyncio.TimeoutError as exc:
        raise ToolQueueTimeout from exc

    future = asyncio.get_running_loop().run_in_executor(executor, call)
    release_on_return = True
    try:
        return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
    except asyncio.TimeoutError:
        # Python cannot safely cancel a running thread. Retain its admission slot
        # until it exits so repeated timeouts cannot grow unbounded work.
        future.add_done_callback(lambda _future: semaphore.release())
        release_on_return = False
        raise
    except asyncio.CancelledError:
        # A disconnected client cancels only the coroutine, not the worker thread.
        # Keep accounting for that worker until the blocking call actually exits.
        future.add_done_callback(lambda _future: semaphore.release())
        release_on_return = False
        raise
    finally:
        if release_on_return:
            semaphore.release()


def current_mcp_metadata(ctx: Context | None = None) -> dict[str, str]:
    if ctx is None:
        return {}
    metadata = {}
    try:
        request = ctx.request_context.request
        metadata.update(request.scope.get("state", {}).get("m5doc_request_metadata", {}))
    except (AttributeError, LookupError, ValueError):
        pass
    try:
        params = ctx.session.client_params
        client_info = getattr(params, "client_info", None) or getattr(
            params, "clientInfo", None
        )
        protocol_metadata = {
            "mcp_request_id": ctx.request_id,
            "mcp_protocol_version": str(ctx.protocol_version or ""),
            "mcp_client_name": redact_sensitive_text(str(getattr(client_info, "name", "") or ""))[:200],
            "mcp_client_version": redact_sensitive_text(str(getattr(client_info, "version", "") or ""))[:100],
        }
        metadata.update({k: v for k, v in protocol_metadata.items() if v})
    except (AttributeError, LookupError, ValueError):
        pass
    return metadata


def bounded_log_text(value, limit: int = MAX_LOG_INPUT_CHARS) -> tuple[str, bool]:
    text = redact_sensitive_text(str(value or ""))
    return text[:limit], len(text) > limit


def feedback_text(arguments: dict | None, key: str, limit: int) -> tuple[str, bool]:
    value = arguments.get(key) if arguments else None
    return bounded_log_text(str(value or "").strip(), limit)


def extract_search_text(result) -> str:
    """Return the documentation body while keeping legacy string results working."""
    if isinstance(result, dict):
        info = result.get("info")
        if info is not None:
            return str(info)
    return str(result)


def _normalize_search_block(block: dict, kind: str) -> dict | None:
    if not isinstance(block, dict):
        return None
    content = str(block.get("content") or "").strip()
    if not content:
        return None
    return {
        "kind": kind,
        "content": content,
        "source": str(block.get("source") or "").strip(),
        "title": str(block.get("title") or "").strip(),
    }


def extract_search_blocks(result) -> tuple[list[dict], list[dict]]:
    """Extract structured main/chip blocks, falling back to the legacy text shape."""
    if isinstance(result, dict):
        blocks = result.get("blocks")
        if isinstance(blocks, dict):
            main = [
                normalized
                for item in blocks.get("main", [])
                if (normalized := _normalize_search_block(item, "main")) is not None
            ]
            chip = [
                normalized
                for item in blocks.get("chip", [])
                if (normalized := _normalize_search_block(item, "chip")) is not None
            ]
            if main or chip:
                return main, chip

    text = extract_search_text(result)
    chip_text = ""
    if SEARCH_CHIP_MARKER in text:
        text, chip_text = text.split(SEARCH_CHIP_MARKER, 1)
    if SEARCH_OUTRO_PREFIX in text:
        text = text.rsplit(SEARCH_OUTRO_PREFIX, 1)[0]
    if SEARCH_OUTRO_PREFIX in chip_text:
        chip_text = chip_text.rsplit(SEARCH_OUTRO_PREFIX, 1)[0]
    text = text.replace(SEARCH_INTRO_TEXT, "", 1).strip()

    def legacy_blocks(value: str, kind: str) -> list[dict]:
        blocks = []
        for item in re.split(r"\n---\n", value):
            normalized = _normalize_search_block({"content": item}, kind)
            if normalized is not None:
                blocks.append(normalized)
        return blocks

    return legacy_blocks(text, "main"), legacy_blocks(chip_text, "chip")


def search_query_terms(query: str) -> tuple[tuple[str, bool], ...]:
    terms = []
    seen = set()
    for raw_term in SEARCH_QUERY_TOKEN_RE.findall(str(query or "")):
        term = raw_term.lower()
        if len(term) < 2 or term in SEARCH_RANK_STOPWORDS or term in seen:
            continue
        seen.add(term)
        model_like = any(char.isdigit() for char in raw_term) or any(
            char.isupper() for char in raw_term[1:]
        )
        terms.append((term, model_like))
    return tuple(terms)


def rank_search_block(block: dict, terms: tuple[tuple[str, bool], ...]) -> int:
    content = block["content"]
    header = f"{block['source']}\n{block['title']}\n{content[:500]}".lower()
    body = content[:8000].lower()
    score = 0
    for term, model_like in terms:
        weight = 4 if model_like else 1
        if term in header:
            score += 20 * weight
        elif term in body:
            score += weight
    return score


def interleave_search_blocks(
    main_blocks: list[dict], chip_blocks: list[dict]
) -> list[dict]:
    if not chip_blocks:
        return main_blocks
    ordered = []
    main_index = 0
    chip_index = 0
    while main_index < len(main_blocks) or chip_index < len(chip_blocks):
        for _ in range(2):
            if main_index < len(main_blocks):
                ordered.append(main_blocks[main_index])
                main_index += 1
        if chip_index < len(chip_blocks):
            ordered.append(chip_blocks[chip_index])
            chip_index += 1
    return ordered


def format_search_block(block: dict, *, english: bool = False) -> str:
    """Format one normalized search block for the MCP text payload."""
    if block["kind"] == "chip":
        source = block["source"][:240]
        title = block["title"][:240]
        if title and source and title != source:
            source_label = f"{title} | {source}"
        else:
            source_label = title or source
        if english:
            label = f"[Chip datasheet: {source_label}]" if source_label else "[Chip datasheet]"
        else:
            label = f"【芯片文档：{source_label}】" if source_label else "【芯片文档】"
        return f"{label}\n{block['content']}"
    return block["content"]


def retrieval_order_search_blocks(
    main_blocks: list[dict], chip_blocks: list[dict], is_chip: bool
) -> list[dict]:
    """Keep retrieval order; interleave chip docs when explicitly requested."""
    if is_chip:
        return interleave_search_blocks(main_blocks, chip_blocks)
    return [*main_blocks, *chip_blocks]


def lexical_rank_search_blocks(
    main_blocks: list[dict],
    chip_blocks: list[dict],
    query: str,
    is_chip: bool,
) -> list[dict]:
    """Deterministic local ranking used only when JEV is disabled/unavailable."""
    terms = search_query_terms(query)
    scored = sorted(
        ((rank_search_block(block, terms), block) for block in main_blocks),
        key=lambda pair: -pair[0],
    )
    main_ranked = order_product_ties(query, scored)
    chip_ranked = sorted(
        chip_blocks,
        key=lambda block: -rank_search_block(block, terms),
    )
    if is_chip:
        return interleave_search_blocks(main_ranked, chip_ranked)
    return [*main_ranked, *chip_ranked]


def build_search_document(
    blocks: list[dict], *, english: bool = False, unavailable_source: str = ""
) -> tuple[str, list[tuple[int, int]]]:
    """Build the MCP text and content spans for complete-block pagination.

    Segment spans point at the visible content of each block, excluding the
    separator between blocks. The paginator can therefore stop before the next
    block instead of cutting a document segment in half.
    """
    # Localize only the wrapper, before calculating offsets. Keep sources verbatim.
    intro = SEARCH_INTRO_EN if english else SEARCH_INTRO_TEXT
    if unavailable_source == "main":
        intro += (
            "\nMain documentation unavailable. Please retry."
            if english else "\n主知识库暂不可用，请稍后重试。"
        )
    elif unavailable_source == "chip":
        intro += (
            "\nChip datasheets unavailable. Please retry."
            if english else "\n芯片资料暂不可用，请稍后重试。"
        )
    outro = SEARCH_OUTRO_EN if english else SEARCH_OUTRO_PREFIX
    formatted = [format_search_block(block, english=english) for block in blocks]
    if not formatted:
        return f"{intro}\n\n{outro}", []
    text = f"{intro}\n" + "\n---\n".join(formatted) + f"\n\n{outro}"
    spans: list[tuple[int, int]] = []
    cursor = len(intro) + 1
    for index, block_text in enumerate(formatted):
        spans.append((cursor, cursor + len(block_text)))
        cursor += len(block_text)
        if index < len(formatted) - 1:
            cursor += len("\n---\n")
    return text, spans


def rank_search_result(result, query: str, is_chip: bool) -> str:
    """Lexical fallback ranking for structured results and tests."""
    if not isinstance(result, dict) or not isinstance(result.get("blocks"), dict):
        return extract_search_text(result)

    main_blocks, chip_blocks = extract_search_blocks(result)
    if not main_blocks and not chip_blocks:
        return extract_search_text(result)

    ordered_blocks = lexical_rank_search_blocks(
        main_blocks, chip_blocks, query, is_chip
    )
    text, _ = build_search_document(ordered_blocks)
    return text


def _clean_split_point(text: str, start: int, limit: int) -> int:
    """Prefer a nearby newline when an oversized single block must be split."""
    limit = min(max(start + 1, limit), len(text))
    window_start = max(start, limit - 400)
    newline = text.rfind("\n", window_start, limit)
    if newline >= start:
        candidate = newline + 1
        if start < candidate <= limit:
            return candidate
    space = text.rfind(" ", window_start, limit)
    if space >= start:
        candidate = space + 1
        if start < candidate <= limit:
            return candidate
    return limit


def _pagination_footer(start: int, end: int, total: int) -> str:
    return (
        "\n\n[knowledge_search pagination: showing characters "
        f"{start}-{end} of {total}; call again with "
        f"offset={end} for the next page]"
    )


def _paginate_segmented_text(
    text: str,
    offset: int,
    page_max_chars: int,
    segment_spans: list[tuple[int, int]],
) -> tuple[str, dict[str, int | bool | None]]:
    """Paginate on complete block boundaries; split only an oversized block."""
    total_chars = len(text)
    page_offset = min(max(0, offset), total_chars)
    if page_offset >= total_chars:
        return "", {
            "offset": page_offset,
            "next_offset": None,
            "total_chars": total_chars,
            "returned_chars": 0,
            "has_more": False,
        }

    remaining_chars = total_chars - page_offset
    if remaining_chars <= page_max_chars:
        return text[page_offset:], {
            "offset": page_offset,
            "next_offset": None,
            "total_chars": total_chars,
            "returned_chars": remaining_chars,
            "has_more": False,
        }

    body_budget = page_max_chars - SEARCH_PAGINATION_FOOTER_RESERVE
    last_complete_end = None
    page_end = None

    for seg_start, seg_end in segment_spans:
        if seg_end <= page_offset:
            continue
        if seg_start < page_offset < seg_end:
            if seg_end - page_offset <= body_budget:
                last_complete_end = seg_end
                continue
            page_end = _clean_split_point(
                text, page_offset, page_offset + body_budget
            )
            break
        if seg_end - page_offset <= body_budget:
            last_complete_end = seg_end
            continue
        if last_complete_end is not None:
            if seg_start - page_offset <= body_budget:
                page_end = seg_start
            else:
                page_end = last_complete_end
        elif seg_end - seg_start <= body_budget:
            # Only the heading or separator put this block over budget. Use
            # spare footer space if possible, otherwise defer the whole block.
            footer = _pagination_footer(page_offset, seg_end, total_chars)
            fits = seg_end - page_offset + len(footer) <= page_max_chars
            page_end = seg_end if fits else seg_start
        else:
            page_end = _clean_split_point(
                text,
                page_offset,
                min(page_offset + body_budget, seg_end),
            )
        break

    if page_end is None:
        page_end = last_complete_end if last_complete_end is not None else min(
            page_offset + body_budget, total_chars
        )
    if page_end <= page_offset:
        page_end = min(page_offset + body_budget, total_chars)

    if page_end >= total_chars:
        return text[page_offset:], {
            "offset": page_offset,
            "next_offset": None,
            "total_chars": total_chars,
            "returned_chars": total_chars - page_offset,
            "has_more": False,
        }

    footer = _pagination_footer(page_offset, page_end, total_chars)
    if len(footer) > SEARCH_PAGINATION_FOOTER_RESERVE:
        raise RuntimeError("pagination footer exceeded reserved budget")
    page_text = text[page_offset:page_end] + footer
    if len(page_text) > page_max_chars:
        raise RuntimeError("segmented pagination exceeded page limit")
    return page_text, {
        "offset": page_offset,
        "next_offset": page_end,
        "total_chars": total_chars,
        "returned_chars": page_end - page_offset,
        "has_more": True,
    }


def paginate_search_text(
    text: str,
    offset: int,
    max_chars: int | None = None,
    segment_spans: list[tuple[int, int]] | None = None,
) -> tuple[str, dict[str, int | bool | None]]:
    """Return a bounded page and continuation metadata.

    Structured block results use segment-aware pagination. Legacy raw text
    keeps the original character-window behavior for backwards compatibility.
    """
    page_max_chars = max(512, max_chars or SEARCH_OUTPUT_MAX_CHARS)
    if segment_spans:
        return _paginate_segmented_text(
            text, offset, page_max_chars, segment_spans
        )

    total_chars = len(text)
    page_offset = min(max(0, offset), total_chars)
    remaining_chars = total_chars - page_offset
    footer = ""
    page_end = total_chars

    if remaining_chars > page_max_chars:
        page_end = page_offset + page_max_chars - SEARCH_PAGINATION_FOOTER_RESERVE
        footer = _pagination_footer(page_offset, page_end, total_chars)
        if len(footer) > SEARCH_PAGINATION_FOOTER_RESERVE:
            raise RuntimeError("pagination footer exceeded reserved budget")

    page_text = text[page_offset:page_end] + footer
    has_more = page_end < total_chars
    return page_text, {
        "offset": page_offset,
        "next_offset": page_end if has_more else None,
        "total_chars": total_chars,
        "returned_chars": page_end - page_offset,
        "has_more": has_more,
    }


class _SearchContinuations:
    """Check recent multi-source offsets on the event loop, keeping only process-local hashes."""

    def __init__(self, limit: int = 4096, ttl: float = 300):
        self.limit = limit
        self.ttl = ttl
        self.pages: OrderedDict[tuple[int, int], tuple[float, int]] = OrderedDict()

    def check(self, key: int, offset: int, next_offset: int | None, text: str) -> bool:
        now = time.monotonic()
        while self.pages and next(iter(self.pages.values()))[0] <= now:
            self.pages.popitem(last=False)

        # An arbitrary character offset is still valid for legacy callers.
        # Only reject a known continuation when the underlying document changed.
        revision = hash(text)
        previous = self.pages.get((key, offset))
        if previous is not None and previous[1] != revision:
            return False
        if next_offset is not None:
            cursor = (key, next_offset)
            self.pages[cursor] = (now + self.ttl, revision)
            self.pages.move_to_end(cursor)
            if len(self.pages) > self.limit:
                self.pages.popitem(last=False)
        return True


_search_continuations = _SearchContinuations()


def rank_search_document(
    result, query: str, is_chip: bool
) -> tuple[str, list[tuple[int, int]] | None, str]:
    """Rank blocks with one JEV choice request, or fall back to lexical order."""
    if not isinstance(result, dict) or not isinstance(result.get("blocks"), dict):
        return extract_search_text(result), None, "legacy"
    # Use the same query for every page, even if the client's locale changes.
    english = not HAN_CHAR.search(query)
    main_blocks, chip_blocks = extract_search_blocks(result)
    if not main_blocks and not chip_blocks:
        raw = extract_search_text(result)
        if raw.startswith(SEARCH_INTRO_TEXT) and raw.endswith(SEARCH_OUTRO_PREFIX):
            raw = (
                "No documentation excerpts returned. Try the exact model or a broader filter."
                if english else "未匹配到参考片段，请尝试完整型号或放宽检索范围。"
            )
        return raw, None, "legacy"

    missing = result.get("unavailable_source", "")
    if jev_ranker.configured:
        candidates = retrieval_order_search_blocks(main_blocks, chip_blocks, is_chip)
        try:
            ranked = jev_ranker.rank(query, candidates)
            text, spans = build_search_document(
                ranked.blocks, english=english, unavailable_source=missing
            )
            logger.info(
                "jev ranking ok: candidates=%d selected=%d latency_ms=%.0f model=%s",
                len(candidates),
                len(ranked.blocks),
                ranked.latency_ms,
                ranked.model,
            )
            return text, spans, "jev"
        except JevRankError as exc:
            logger.warning(
                "jev ranking failed: reason=%s; using lexical fallback",
                exc.reason,
            )

    fallback_blocks = lexical_rank_search_blocks(main_blocks, chip_blocks, query, is_chip)
    text, spans = build_search_document(
        fallback_blocks, english=english, unavailable_source=missing
    )
    return text, spans, "lexical"


def retrieve_and_rank_search(
    query_text: str,
    *,
    is_chip: bool,
    filter_type: str | None,
) -> tuple[str, list[tuple[int, int]] | None, str]:
    """Blocking search path executed in the MCP tool worker pool."""
    result = retrieve_knowledge_text(
        query_text,
        is_chip=is_chip,
        filter_type=filter_type,
    )
    return rank_search_document(result, query_text, is_chip)


def make_result(
    text: str,
    outcome: str,
    *,
    is_error: bool = False,
    **structured_fields,
) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content={"text": text, "outcome": outcome, **structured_fields},
        is_error=is_error,
    )


mcp = MCPServer(
    name=APP_NAME,
    title="M5Stack Official Documentation",
    description="Official M5Stack product documentation, programming guides and chip datasheets.",
    instructions=(
        "Use knowledge_search for source excerpts and knowledge_answer for a technical "
        "answer from M5Stack. Reply in the user's language, regardless of the source language. "
        "Keep model names and API identifiers exact. Queries and questions may be logged. "
        "Omit credentials and private data. Use knowledge_feedback to report confirmed "
        "documentation gaps, incorrect examples or tool errors for human review."
    ),
    version=APP_VERSION,
)
# Preserve the old import surface for existing integrations.
server = mcp


SEARCH_DESCRIPTION = """Search official M5Stack docs for specifications, pinouts, power requirements,
compatibility, APIs, code examples and troubleshooting. Use is_chip for datasheets.
Pages contain up to 12,000 characters by default. If evidence is missing and has_more
is true, repeat the same query and filters with offset set to next_offset.
Structured attachments identify page images and PDFs by source section and type."""

ANSWER_DESCRIPTION = """Ask the M5Stack field application engineering (FAE) AI for a technical
explanation, hardware recommendation or troubleshooting steps. Allow a minute or more
for complex questions. Use knowledge_search for quick source excerpts."""

FEEDBACK_DESCRIPTION = """Send a report to M5Stack for human review. Check the model and search
filters first. Describe a documentation gap, error, missing feature, broken example
or tool issue. Reports are logged. Exclude credentials and private data. An accepted
report returns a feedback_id and is queued for review."""


async def _execute_tool(
    name: str,
    arguments: dict | None,
    ctx: Context | None = None,
) -> types.CallToolResult:
    started = time.monotonic()
    active_tools, peak_tools = cloud_logger.activity_enter("tool")
    request_metadata = dict(REQUEST_METADATA.get())
    outcome = "error"
    error_type = ""
    result_len = 0
    query_len = 0
    filter_type = ""
    is_chip = False
    search_offset = 0
    result_total_len = 0
    result_has_more = False
    input_text = ""
    input_truncated = False
    feedback_id = ""

    def message(en: str, zh: str) -> str:
        # Use the caller's text independently of log redaction and truncation.
        key = {
            "knowledge_search": "query",
            AI_ANSWER_TOOL_NAME: "question",
            FEEDBACK_TOOL_NAME: "feedback",
        }[name]
        return zh if HAN_CHAR.search(str((arguments or {}).get(key) or "")) else en

    try:
        if name == "knowledge_search":
            query = arguments.get("query") if arguments else None
            is_chip = bool(arguments.get("is_chip", False)) if arguments else False
            filter_type = str(arguments.get("filter_type") or "") if arguments else ""
            raw_search_offset = arguments.get("offset", 0) if arguments else 0
            query_len = len(str(query or ""))
            input_text, input_truncated = bounded_log_text(query)
            if not query:
                outcome = "invalid_arguments"
                error_type = "missing_query"
                return make_result(
                    message("Provide a query.", "错误：缺少查询参数"), outcome, is_error=True
                )
            try:
                search_offset = int(raw_search_offset or 0)
                if search_offset < 0:
                    raise ValueError
            except (TypeError, ValueError):
                outcome = "invalid_arguments"
                error_type = "invalid_offset"
                return make_result(
                    message(
                        "offset must be a non-negative integer.", "错误：offset 必须是非负整数"
                    ),
                    outcome,
                    is_error=True,
                )

            call = partial(
                retrieve_and_rank_search,
                str(query),
                is_chip=is_chip,
                filter_type=filter_type or None,
            )
            try:
                ranked_result_text, segment_spans, _ranking_mode = await run_blocking_tool(
                    tool_semaphore,
                    tool_executor,
                    call,
                    MCP_TOOL_TIMEOUT,
                    MCP_TOOL_QUEUE_TIMEOUT,
                )
            except ToolQueueTimeout:
                outcome = "overloaded"
                error_type = "queue_timeout"
                return make_result(
                    message("Search is busy. Try again later.", "服务当前繁忙，请稍后重试"),
                    outcome,
                    is_error=True,
                )
            except asyncio.TimeoutError:
                outcome = "timeout"
                error_type = "tool_timeout"
                return make_result(
                    message(
                        f"Search timed out after {MCP_TOOL_TIMEOUT:.0f} seconds. Try again later.",
                        f"查询超时：已等待 {MCP_TOOL_TIMEOUT:.0f} 秒，请稍后重试",
                    ),
                    outcome,
                    is_error=True,
                )
            except Exception as exc:  # noqa: BLE001 - external SDK boundary
                error_type = type(exc).__name__
                logger.error("knowledge_search failed: error_type=%s", error_type)
                return make_result(
                    message(
                        "Search is unavailable. Try again later.", "查询服务暂时不可用，请稍后重试"
                    ),
                    outcome,
                    is_error=True,
                )

            result_text, pagination = paginate_search_text(
                ranked_result_text, search_offset, segment_spans=segment_spans
            )
            if is_chip and (search_offset or pagination["has_more"]):
                # Legacy SSE supplies the session on the message POST. For
                # stateless HTTP, scope identical searches by client when known.
                metadata = {**request_metadata, **current_mcp_metadata(ctx)}
                scope = metadata.get("mcp_session_id") or metadata.get("client_ip", "")
                key = hash((scope, str(query), filter_type))
                if not _search_continuations.check(
                    key, search_offset, pagination["next_offset"], ranked_result_text
                ):
                    error_type = "search_results_changed"
                    return make_result(
                        message(
                            "Search results changed. Restart the search with offset=0.",
                            "检索结果已变化，请从 offset=0 重新检索。",
                        ),
                        outcome,
                        is_error=True,
                    )
            outcome = "success"
            result_len = len(result_text)
            result_total_len = int(pagination["total_chars"] or 0)
            result_has_more = bool(pagination["has_more"])
            attachments, truncated = page_attachments(
                ranked_result_text, segment_spans, pagination["offset"], pagination["returned_chars"]
            )
            return make_result(
                result_text, outcome, **pagination,
                attachments=attachments, attachments_truncated=truncated,
            )

        if name == AI_ANSWER_TOOL_NAME:
            question = arguments.get("question") if arguments else None
            query_len = len(str(question or ""))
            input_text, input_truncated = bounded_log_text(question)
            if not question:
                outcome = "invalid_arguments"
                error_type = "missing_question"
                return make_result(
                    message("Provide a question.", "错误：缺少 question 参数"),
                    outcome,
                    is_error=True,
                )

            call = partial(answer_question, str(question))
            try:
                result = await run_blocking_tool(
                    ai_tool_semaphore,
                    ai_tool_executor,
                    call,
                    AI_TOOL_TIMEOUT,
                    AI_TOOL_QUEUE_TIMEOUT,
                )
            except ToolQueueTimeout:
                outcome = "overloaded"
                error_type = "queue_timeout"
                return make_result(
                    message(
                        "M5Stack FAE AI is busy. Try again later.",
                        "AI 回答服务当前繁忙，请稍后重试",
                    ),
                    outcome,
                    is_error=True,
                )
            except asyncio.TimeoutError:
                outcome = "timeout"
                error_type = "tool_timeout"
                return make_result(
                    message(
                        f"FAE AI timed out after {AI_TOOL_TIMEOUT:.0f} seconds. Try knowledge_search for excerpts.",
                        f"AI 回答超时：已等待 {AI_TOOL_TIMEOUT:.0f} 秒；可改用 knowledge_search 快速检索",
                    ),
                    outcome,
                    is_error=True,
                )
            except AIAnswerError as exc:
                error_type = type(exc).__name__
                logger.error("knowledge_answer failed: error_type=%s", error_type)
                return make_result(
                    message(
                        "M5Stack FAE AI is unavailable. Try again later.",
                        "AI 回答服务暂时不可用，请稍后重试",
                    ),
                    outcome,
                    is_error=True,
                )
            except Exception as exc:  # noqa: BLE001 - external AI provider boundary
                error_type = type(exc).__name__
                logger.error("knowledge_answer failed: error_type=%s", error_type)
                return make_result(
                    message(
                        "M5Stack FAE AI is unavailable. Try again later.",
                        "AI 回答服务暂时不可用，请稍后重试",
                    ),
                    outcome,
                    is_error=True,
                )

            outcome = "success"
            result_text = str(result)
            result_len = len(result_text)
            return make_result(result_text, outcome)

        if name == FEEDBACK_TOOL_NAME:
            category = str(arguments.get("category") or "") if arguments else ""
            severity = (
                str(arguments.get("severity") or "medium") if arguments else "medium"
            )
            source_tool = (
                str(arguments.get("source_tool") or "knowledge_search")
                if arguments
                else "knowledge_search"
            )
            input_text, input_truncated = feedback_text(arguments, "feedback", 8000)
            original_question, original_question_truncated = feedback_text(
                arguments, "original_question", 8000
            )
            product, product_truncated = feedback_text(arguments, "product", 200)
            expected_information, expected_information_truncated = feedback_text(
                arguments,
                "expected_information",
                4000,
            )
            query_len = len(input_text)

            if category not in {
                "missing_documentation",
                "incorrect_information",
                "unsupported_feature",
                "broken_example",
                "tool_error",
                "other",
            }:
                outcome = "invalid_arguments"
                error_type = "invalid_feedback_category"
                return make_result(
                    message("Invalid feedback category.", "反馈失败：category 不合法"),
                    outcome,
                    is_error=True,
                    accepted=False,
                )
            if len(input_text) < 10:
                outcome = "invalid_arguments"
                error_type = "feedback_too_short"
                return make_result(
                    message(
                        "Provide at least 10 characters of feedback.",
                        "反馈失败：feedback 至少需要 10 个字符",
                    ),
                    outcome,
                    is_error=True,
                    accepted=False,
                )
            if severity not in {"low", "medium", "high"}:
                outcome = "invalid_arguments"
                error_type = "invalid_feedback_severity"
                return make_result(
                    message("Invalid feedback severity.", "反馈失败：severity 不合法"),
                    outcome,
                    is_error=True,
                    accepted=False,
                )
            if source_tool not in {"knowledge_search", "knowledge_answer", "other"}:
                outcome = "invalid_arguments"
                error_type = "invalid_feedback_source_tool"
                return make_result(
                    message("Invalid source_tool.", "反馈失败：source_tool 不合法"),
                    outcome,
                    is_error=True,
                    accepted=False,
                )

            feedback_id = uuid.uuid4().hex
            accepted = cloud_logger.emit(
                "knowledge_feedback",
                **{**request_metadata, **current_mcp_metadata(ctx)},
                feedback_id=feedback_id,
                category=category,
                severity=severity,
                source_tool=source_tool,
                feedback=input_text,
                feedback_truncated=input_truncated,
                original_question=original_question,
                original_question_truncated=original_question_truncated,
                product=product,
                product_truncated=product_truncated,
                expected_information=expected_information,
                expected_information_truncated=expected_information_truncated,
                manual_review=True,
                priority="high",
                review_status="pending",
            )
            if not accepted:
                outcome = "storage_unavailable"
                error_type = "cloud_log_queue_unavailable"
                return make_result(
                    message(
                        "Feedback was not saved. The queue is unavailable. Try again later.",
                        "反馈暂未保存：云日志队列不可用，请稍后重试。",
                    ),
                    outcome,
                    is_error=True,
                    accepted=False,
                    feedback_id=None,
                )

            outcome = "success"
            response_text = (
                message(
                    "Feedback queued for review by M5Stack. ",
                    "反馈已接收并排队进入 M5Stack 人工评估流程。",
                )
                + f"feedback_id={feedback_id}"
            )
            result_len = len(response_text)
            return make_result(
                response_text,
                outcome,
                accepted=True,
                feedback_id=feedback_id,
            )

        error_type = "unknown_tool"
        raise ValueError(f"Unknown tool: {name}")
    finally:
        active_after = cloud_logger.activity_exit("tool")
        cloud_logger.emit(
            "mcp_tool_call",
            **{**request_metadata, **current_mcp_metadata(ctx)},
            tool_name=name,
            outcome=outcome,
            error_type=error_type,
            query_len=query_len,
            input_text=input_text,
            input_truncated=input_truncated,
            result_len=result_len,
            result_total_len=result_total_len,
            result_offset=search_offset,
            result_has_more=result_has_more,
            filter_type=filter_type,
            is_chip=is_chip,
            duration_ms=round((time.monotonic() - started) * 1000, 2),
            active_tools_at_start=active_tools,
            peak_tools=peak_tools,
            active_tools_after=active_after,
            feedback_id=feedback_id,
        )


@mcp.tool(
    name="knowledge_search",
    title="Search M5Stack documentation",
    description=SEARCH_DESCRIPTION,
    annotations=types.ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
    structured_output=True,
)
async def knowledge_search_tool(
    query: Annotated[
        str,
        Field(
            min_length=1, max_length=20000,
            description="Question or keywords, including the exact model, SKU, interface or API identifier.",
        ),
    ],
    is_chip: Annotated[
        bool, Field(description="Include chip datasheets, register details and electrical limits.")
    ] = False,
    filter_type: Annotated[
        FilterType | None,
        Field(
            description="Limit the search to a documentation category. Use product for "
            "hardware, product_no_eol to exclude discontinued products, program for "
            "general development, or a platform name. Omit for all categories."
        ),
    ] = None,
    offset: Annotated[
        int,
        Field(
            ge=0,
            le=1_000_000_000,
            description="Character offset. Start at 0 and use next_offset to continue.",
        ),
    ] = 0,
    ctx: Context | None = None,
) -> Annotated[types.CallToolResult, SearchToolOutput]:
    return await _execute_tool(
        "knowledge_search",
        {
            "query": query,
            "is_chip": is_chip,
            "filter_type": filter_type,
            "offset": offset,
        },
        ctx,
    )


@mcp.tool(
    name=AI_ANSWER_TOOL_NAME,
    title="Ask M5Stack FAE AI",
    description=ANSWER_DESCRIPTION,
    annotations=types.ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
    structured_output=True,
)
async def knowledge_answer_tool(
    question: Annotated[
        str,
        Field(
            min_length=1,
            max_length=20000,
            description="Technical question in the user's language, with relevant context only.",
        ),
    ],
    ctx: Context | None = None,
) -> Annotated[types.CallToolResult, BasicToolOutput]:
    return await _execute_tool(AI_ANSWER_TOOL_NAME, {"question": question}, ctx)


@mcp.tool(
    name=FEEDBACK_TOOL_NAME,
    title="Send feedback to M5Stack",
    description=FEEDBACK_DESCRIPTION,
    annotations=types.ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    structured_output=True,
)
async def knowledge_feedback_tool(
    category: Annotated[FeedbackCategory, Field(description="Type of issue to report.")],
    feedback: Annotated[
        str,
        Field(
            min_length=10,
            max_length=8000,
            description="What went wrong or is missing, how to reproduce it and the impact.",
        ),
    ],
    original_question: Annotated[
        str | None,
        Field(max_length=8000, description="Original question with sensitive information removed."),
    ] = None,
    product: Annotated[
        str | None,
        Field(
            max_length=200,
            description="Affected product, chip, Unit, Module or SDK, including the version if known.",
        ),
    ] = None,
    expected_information: Annotated[
        str | None,
        Field(max_length=4000, description="Expected documentation, correction or example."),
    ] = None,
    severity: Annotated[
        FeedbackSeverity, Field(description="Impact on the user or project.")
    ] = "medium",
    source_tool: Annotated[
        FeedbackSourceTool, Field(description="Tool that exposed the issue.")
    ] = "knowledge_search",
    ctx: Context | None = None,
) -> Annotated[types.CallToolResult, FeedbackToolOutput]:
    return await _execute_tool(
        FEEDBACK_TOOL_NAME,
        {
            "category": category,
            "feedback": feedback,
            "original_question": original_question,
            "product": product,
            "expected_information": expected_information,
            "severity": severity,
            "source_tool": source_tool,
        },
        ctx,
    )


async def list_tools():
    """Compatibility helper retained for existing tests and integrations."""
    return await mcp.list_tools()


async def handle_call_tool(
    name: str, arguments: dict | None
) -> list[types.TextContent]:
    """Compatibility helper returning the legacy text-content list."""
    result = await _execute_tool(name, arguments)
    return [item for item in result.content if isinstance(item, types.TextContent)]


mcp_server_config = load_mcp_server_config()
transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=list(mcp_server_config.allowed_hosts),
    allowed_origins=list(mcp_server_config.allowed_origins),
)

sse_transport_app = mcp.sse_app(
    sse_path="/sse",
    message_path="/messages/",
    host="0.0.0.0",
    transport_security=transport_security,
)
streamable_transport_app = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    json_response=mcp_server_config.json_response,
    stateless_http=mcp_server_config.stateless_http,
    max_request_body_size=mcp_server_config.max_request_body_size,
    host="0.0.0.0",
    transport_security=transport_security,
)


class LegacyMessagePathMiddleware:
    """Keep legacy SSE GET; accept Streamable HTTP POST at the same URL."""

    def __init__(self, wrapped_app):
        self.wrapped_app = wrapped_app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.wrapped_app(scope, receive, send)
        if scope.get("path") == "/messages":
            scope = dict(scope)
            scope["path"] = "/messages/"
            scope["raw_path"] = b"/messages/"
        elif scope.get("path") in {"/sse", "/sse/"} and scope.get("method") == "POST":
            # Modern clients try POST before falling back to SSE. Dispatch
            # internally so existing /sse URLs work without a 405/reconnect loop.
            scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        await self.wrapped_app(scope, receive, send)


async def health(_request):
    return JSONResponse(
        {
            "status": "ok",
            "server": APP_NAME,
            "version": APP_VERSION,
            "mcp_sdk": "2.0.0",
            "transports": {
                "streamable_http": "/mcp",
                "legacy_sse": "/sse",
                "legacy_messages": "/messages",
                "stateless_http": mcp_server_config.stateless_http,
                "json_response": mcp_server_config.json_response,
            },
            "cloud_logging": cloud_logger.status(),
            "rate_limit": rate_limiter.status(),
            "jev": {
                "enabled": jev_config.enabled,
                "configured": jev_config.configured,
                "model": jev_config.model,
                "top_k": jev_config.top_k,
            },
        }
    )


@contextlib.asynccontextmanager
async def lifespan(_app):
    cloud_logger.start()
    try:
        async with mcp.session_manager.run():
            yield
    finally:
        tool_executor.shutdown(wait=False, cancel_futures=True)
        ai_tool_executor.shutdown(wait=False, cancel_futures=True)
        cloud_logger.stop()


starlette_app = Starlette(
    routes=[
        *sse_transport_app.routes,
        *streamable_transport_app.routes,
        Route("/health", endpoint=health, methods=["GET"]),
    ],
    lifespan=lifespan,
)
message_compatible_app = LegacyMessagePathMiddleware(starlette_app)
rate_limited_app = PerIpRateLimitMiddleware(
    message_compatible_app,
    rate_limiter,
    client_ip_getter=lambda scope: resolve_client_ip_from_scope(
        scope, cloud_logger.config
    )[0],
    on_blocked=lambda event, **fields: cloud_logger.emit(
        event,
        **{
            **fields,
            "client_ip": fields.get("client_ip", "")
            if cloud_logger.config.collect_client_ip
            else "",
        },
    ),
)
app = RequestTelemetryMiddleware(rate_limited_app, cloud_logger)


if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=5058,
        access_log=False,
        log_config=None,
        backlog=int(os.getenv("M5DOC_UVICORN_BACKLOG", "2048")),
        timeout_keep_alive=int(os.getenv("M5DOC_UVICORN_KEEP_ALIVE", "10")),
    )
