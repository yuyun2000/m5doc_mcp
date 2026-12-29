import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import server
from jev_ranker import JevRankError
from cloud_logging import REQUEST_METADATA


def emitted_event(mock_emit, event_name):
    for call in mock_emit.call_args_list:
        if call.args and call.args[0] == event_name:
            return call.kwargs
    raise AssertionError(f"event not emitted: {event_name}")


class ServerToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_sse_tool_uses_message_metadata_instead_of_get_context(self):
        ctx = SimpleNamespace(
            request_context=SimpleNamespace(request=SimpleNamespace(scope={"state": {
                "m5doc_request_metadata": {
                    "request_id": "message-post", "http_method": "POST",
                    "http_path": "/messages/", "mcp_client_name": "Cursor",
                },
            }})),
            session=SimpleNamespace(client_params=None),
            request_id="rpc-1", protocol_version="2025-11-25",
        )
        token = REQUEST_METADATA.set({"request_id": "connection-get", "http_method": "GET", "http_path": "/sse"})
        try:
            with patch.object(server, "retrieve_knowledge_text", return_value="official reference"), patch.object(server.cloud_logger, "emit", return_value=True) as emit:
                await server._execute_tool("knowledge_search", {"query": "public documentation"}, ctx)
            event = emitted_event(emit, "mcp_tool_call")
            self.assertEqual(event["request_id"], "message-post")
            self.assertEqual(event["http_method"], "POST")
            self.assertEqual(event["mcp_client_name"], "Cursor")
        finally:
            REQUEST_METADATA.reset(token)

    async def test_tool_list_contains_feedback(self):
        tools = await server.list_tools()
        self.assertEqual(
            [tool.name for tool in tools],
            ["knowledge_search", "knowledge_answer", "knowledge_feedback"],
        )
        self.assertEqual(tools[0].input_schema["required"], ["query"])
        self.assertIn("offset", tools[0].input_schema["properties"])
        self.assertEqual(
            set(tools[0].output_schema["properties"]),
            {
                "text",
                "outcome",
                "offset",
                "next_offset",
                "total_chars",
                "returned_chars",
                "has_more",
                "attachments",
                "attachments_truncated",
            },
        )
        self.assertTrue(tools[0].annotations.read_only_hint)
        self.assertFalse(tools[2].annotations.read_only_hint)

    async def test_search_cloud_log_contains_original_query(self):
        query = "AtomS3 CAN Unit wiring example"
        with (
            patch.object(server, "retrieve_knowledge_text", return_value={"info": "result"}),
            patch.object(server.cloud_logger, "emit", return_value=True) as emit,
        ):
            result = await server.handle_call_tool(
                "knowledge_search",
                {"query": query, "is_chip": False, "filter_type": "product"},
            )

        event = emitted_event(emit, "mcp_tool_call")
        self.assertEqual(event["input_text"], query)
        self.assertFalse(event["input_truncated"])
        self.assertIn("result", result[0].text)

    async def test_registered_search_returns_text_and_structured_content(self):
        with (
            patch.object(server, "retrieve_knowledge_text", return_value="official result"),
            patch.object(server.cloud_logger, "emit", return_value=True),
        ):
            result = await server.mcp.call_tool(
                "knowledge_search",
                {"query": "AtomS3", "is_chip": False},
            )

        self.assertEqual(result.content[0].text, "official result")
        self.assertEqual(result.structured_content["text"], "official result")
        self.assertEqual(result.structured_content["outcome"], "success")
        self.assertEqual(result.structured_content["total_chars"], len("official result"))
        self.assertFalse(result.structured_content["has_more"])
        self.assertIsNone(result.structured_content["next_offset"])

    async def test_search_ranking_prioritizes_model_and_interleaves_chip_docs(self):
        result = {
            "blocks": {
                "main": [
                    {
                        "source": "./uiflow2-docs/controllers/corep4x.csv",
                        "content": "CoreP4X MicroPython Example Speaker Tone",
                    },
                    {
                        "source": "./uiflow2-docs/controllers/sticks3.csv",
                        "content": "StickS3 Speaker playRaw setVolumePercentage",
                    },
                    {
                        "source": "./uiflow2-docs/hardware/speaker.csv",
                        "content": "Speaker.playRaw channel and volume methods",
                    },
                    {
                        "source": "./uiflow2-docs/unit/pdm.csv",
                        "content": "PDM Unit record voice",
                    },
                ],
                "chip": [
                    {"source": "StickS3 audio codec datasheet", "content": "chip volume control"},
                    {"source": "Unrelated display datasheet", "content": "display timing"},
                ],
            }
        }

        ranked = server.rank_search_result(
            result,
            "UIFlow2 MicroPython StickS3 Speaker playRaw setVolumePercentage",
            is_chip=True,
        )

        self.assertLess(
            ranked.index("StickS3 Speaker playRaw"), ranked.index("CoreP4X")
        )
        self.assertLess(ranked.index("Speaker.playRaw"), ranked.index("CoreP4X"))
        self.assertLess(ranked.index("【芯片文档"), ranked.index("CoreP4X"))
        self.assertIn("【芯片文档：StickS3 audio codec datasheet】", ranked)

    async def test_search_result_is_bounded_and_continues_from_next_offset(self):
        page_size = server.SEARCH_OUTPUT_MAX_CHARS
        raw = (
            "knowledge document start\n"
            + ("x" * (page_size * 3))
            + "\nknowledge document end"
        )
        kwargs = {
            "query": "StickS3 Speaker playRaw tone setVolumePercentage multiple channels",
            "is_chip": False,
            "filter_type": "uiflow",
        }
        with (
            patch.object(
                server, "retrieve_knowledge_text", return_value={"info": raw}
            ) as retrieve,
            patch.object(server.cloud_logger, "emit", return_value=True),
        ):
            first = await server.mcp.call_tool(
                "knowledge_search", {**kwargs, "offset": 0}
            )
            first_text = first.content[0].text
            self.assertLessEqual(len(first_text), page_size)
            self.assertTrue(first_text.startswith("knowledge document start"))
            self.assertIn("[knowledge_search pagination", first_text)
            self.assertEqual(first.structured_content["total_chars"], len(raw))
            self.assertTrue(first.structured_content["has_more"])
            next_offset = first.structured_content["next_offset"]
            self.assertGreater(next_offset, 0)
            self.assertLess(next_offset, len(raw))

            second = await server.mcp.call_tool(
                "knowledge_search", {**kwargs, "offset": next_offset}
            )

        second_text = second.content[0].text
        self.assertLessEqual(len(second_text), page_size)
        self.assertTrue(second_text.startswith(raw[next_offset:next_offset + 40]))
        self.assertEqual(second.structured_content["offset"], next_offset)
        self.assertEqual(retrieve.call_count, 2)

    async def test_search_rejects_negative_offset_in_compatibility_path(self):
        with patch.object(server.cloud_logger, "emit", return_value=True):
            result = await server._execute_tool(
                "knowledge_search", {"query": "AtomS3", "offset": -1}
            )

        self.assertTrue(result.is_error)
        self.assertEqual(result.structured_content["outcome"], "invalid_arguments")
        self.assertIn("offset", result.content[0].text)

    async def test_answer_cloud_log_contains_original_question(self):
        question = "Why does CoreS3 fail to initialize the camera?"
        with (
            patch.object(server, "answer_question", return_value="Check the camera bus."),
            patch.object(server.cloud_logger, "emit", return_value=True) as emit,
        ):
            result = await server.handle_call_tool(
                "knowledge_answer",
                {"question": question},
            )

        event = emitted_event(emit, "mcp_tool_call")
        self.assertEqual(event["input_text"], question)
        self.assertFalse(event["input_truncated"])
        self.assertIn("camera bus", result[0].text)

    async def test_feedback_is_marked_for_high_priority_manual_review(self):
        with patch.object(server.cloud_logger, "emit", return_value=True) as emit:
            result = await server.handle_call_tool(
                "knowledge_feedback",
                {
                    "category": "missing_documentation",
                    "feedback": "The AtomS3 CAN Unit wiring and termination example is missing.",
                    "original_question": "How should AtomS3 connect to the CAN Unit?",
                    "product": "AtomS3 CAN Unit",
                    "expected_information": "Add wiring, termination and sample code.",
                    "severity": "medium",
                    "source_tool": "knowledge_search",
                },
            )

        event = emitted_event(emit, "knowledge_feedback")
        self.assertTrue(event["manual_review"])
        self.assertEqual(event["priority"], "high")
        self.assertEqual(event["review_status"], "pending")
        self.assertEqual(event["category"], "missing_documentation")
        self.assertIn("feedback_id=", result[0].text)

    async def test_feedback_fails_closed_when_cloud_queue_is_unavailable(self):
        with patch.object(server.cloud_logger, "emit", return_value=False):
            result = await server.handle_call_tool(
                "knowledge_feedback",
                {
                    "category": "tool_error",
                    "feedback": "知识库检索连续多次返回空结果，请检查。",
                },
            )

        self.assertIn("暂未保存", result[0].text)

    async def test_feedback_queue_failure_in_english(self):
        with patch.object(server.cloud_logger, "emit", return_value=False):
            result = await server.mcp.call_tool(
                "knowledge_feedback",
                {"category": "tool_error", "feedback": "The search tool returns no data."},
            )
        self.assertTrue(result.is_error)
        self.assertFalse(result.structured_content["accepted"])
        self.assertIsNone(result.structured_content.get("feedback_id"))
        self.assertEqual(result.structured_content["outcome"], "storage_unavailable")
        self.assertIn("not saved", result.content[0].text)

    async def test_localized_pages_preserve_mixed_source_text_and_offsets(self):
        first = "Original 原文 " + "x" * 180
        second = "Register value 0x42 " + "测" * 360
        data = {"blocks": {"main": [{"content": first}],
                           "chip": [{"content": second, "source": "IC.pdf"}]}}
        ranker = SimpleNamespace(
            configured=True,
            rank=lambda query, blocks: SimpleNamespace(
                blocks=blocks, latency_ms=0, model="test"
            ),
        )
        with (
            patch.object(server, "retrieve_knowledge_text", return_value=data),
            patch.object(server, "jev_ranker", ranker),
            patch.object(server, "SEARCH_OUTPUT_MAX_CHARS", 512),
            patch.object(server.cloud_logger, "emit", return_value=True),
        ):
            for configured in (False, True):
                ranker.configured = configured
                for query, label in (
                    ("CoreS3 register", "[Chip datasheet: IC.pdf]"),
                    ("CoreS3 寄存器", "【芯片文档：IC.pdf】"),
                ):
                    parts = []
                    offset = 0
                    for _ in range(8):
                        result = await server.mcp.call_tool(
                            "knowledge_search", {"query": query, "is_chip": True, "offset": offset}
                        )
                        page = result.structured_content
                        self.assertFalse(result.is_error)
                        self.assertEqual(page["text"], result.content[0].text)
                        self.assertLessEqual(len(page["text"]), 512)
                        self.assertEqual(page["offset"], offset)
                        parts.append(page["text"][:page["returned_chars"]])
                        if not page["has_more"]:
                            self.assertIsNone(page["next_offset"])
                            break
                        self.assertGreater(page["returned_chars"], 0)
                        offset += page["returned_chars"]
                        self.assertEqual(page["next_offset"], offset)
                    else:
                        self.fail("Pagination did not terminate")
                    self.assertGreater(len(parts), 1)
                    body = "".join(parts)
                    self.assertEqual(len(body), page["total_chars"])
                    self.assertIn(first + "\n---\n" + label + "\n" + second, body)
                    self.assertEqual(body.count(first), 1)
                    self.assertEqual(body.count(second), 1)

    async def test_search_uses_single_jev_result_and_segment_pagination(self):
        blocks = [
            {"source": "core.csv", "content": "first untouched block"},
            {"source": "core.csv", "content": "selected block alpha"},
            {"source": "core.csv", "content": "selected block beta"},
        ]
        result_payload = {"blocks": {"main": blocks, "chip": []}}
        fake_ranker = SimpleNamespace(
            configured=True,
            calls=[],
        )

        def fake_rank(query, candidates):
            fake_ranker.calls.append((query, [c["content"] for c in candidates]))
            return SimpleNamespace(
                blocks=[candidates[2], candidates[1]],
                latency_ms=1.0,
                model="jev-test",
                selected_ids=("s2", "s1"),
                probabilities={"s0": 0.1, "s1": 0.2, "s2": 0.7},
                usage={},
            )

        fake_ranker.rank = fake_rank
        with (
            patch.object(server, "retrieve_knowledge_text", return_value=result_payload),
            patch.object(server, "jev_ranker", fake_ranker),
            patch.object(server.cloud_logger, "emit", return_value=True),
        ):
            result = await server.mcp.call_tool(
                "knowledge_search",
                {"query": "CoreS3 主控", "is_chip": False, "filter_type": "product"},
            )

        self.assertEqual(len(fake_ranker.calls), 1)
        self.assertEqual(fake_ranker.calls[0][0], "CoreS3 主控")
        self.assertEqual(len(fake_ranker.calls[0][1]), 3)
        text = result.content[0].text
        self.assertIn("selected block beta", text)
        self.assertIn("selected block alpha", text)
        self.assertNotIn("first untouched block", text)
        self.assertFalse(result.structured_content["has_more"])

    async def test_search_falls_back_to_lexical_when_jev_fails(self):
        blocks = [
            {"source": "core.csv", "content": "CoreS3 主控 ESP32-S3"},
            {"source": "other.csv", "content": "unrelated display page"},
        ]
        fake_ranker = SimpleNamespace(configured=True)

        def fail_rank(_query, _candidates):
            raise JevRankError("timeout")

        fake_ranker.rank = fail_rank
        with (
            patch.object(
                server,
                "retrieve_knowledge_text",
                return_value={"blocks": {"main": blocks, "chip": []}},
            ),
            patch.object(server, "jev_ranker", fake_ranker),
            patch.object(server.cloud_logger, "emit", return_value=True),
        ):
            result = await server.mcp.call_tool(
                "knowledge_search",
                {"query": "CoreS3 主控", "is_chip": False},
            )

        text = result.content[0].text
        self.assertIn("CoreS3 主控 ESP32-S3", text)
        self.assertIn("unrelated display page", text)
        self.assertEqual(result.structured_content["outcome"], "success")

    def test_segment_pagination_stops_before_next_block(self):
        blocks = [
            {"kind": "main", "source": "", "title": "", "content": "A" * 5000},
            {"kind": "main", "source": "", "title": "", "content": "B" * 5000},
            {"kind": "main", "source": "", "title": "", "content": "C" * 5000},
        ]
        text, spans = server.build_search_document(blocks)
        page_size = server.SEARCH_OUTPUT_MAX_CHARS
        first_text, first_meta = server.paginate_search_text(
            text, 0, segment_spans=spans
        )
        self.assertLessEqual(len(first_text), page_size)
        self.assertTrue(first_meta["has_more"])
        self.assertEqual(first_meta["next_offset"], spans[2][0])
        self.assertIn("A" * 5000, first_text)
        self.assertIn("B" * 5000, first_text)
        self.assertNotIn("C" * 5000, first_text)

        second_text, second_meta = server.paginate_search_text(
            text, first_meta["next_offset"], segment_spans=spans
        )
        self.assertFalse(second_meta["has_more"])
        self.assertTrue(second_text.startswith("C" * 5000))
        self.assertIn(server.SEARCH_OUTRO_PREFIX, second_text)

    def test_segment_pagination_splits_only_oversized_block(self):
        blocks = [{"kind": "main", "source": "", "title": "", "content": "D" * 15000}]
        text, spans = server.build_search_document(blocks)
        page_size = server.SEARCH_OUTPUT_MAX_CHARS
        first_text, first_meta = server.paginate_search_text(
            text, 0, segment_spans=spans
        )
        self.assertLessEqual(len(first_text), page_size)
        self.assertTrue(first_meta["has_more"])
        self.assertGreater(first_meta["returned_chars"], 0)
        self.assertLess(first_meta["next_offset"], len(text))

        second_text, second_meta = server.paginate_search_text(
            text, first_meta["next_offset"], segment_spans=spans
        )
        self.assertFalse(second_meta["has_more"])
        self.assertIn(server.SEARCH_OUTRO_PREFIX, second_text)

    async def test_health_reports_jev_without_secret(self):
        response = await server.health(None)
        body = json.loads(response.body)
        self.assertEqual(set(body["jev"]), {"enabled", "configured", "model", "top_k"})
        self.assertNotIn("api_key", body["jev"])


if __name__ == "__main__":
    unittest.main()
