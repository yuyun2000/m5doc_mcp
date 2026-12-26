"""Only synthetic provider responses. No external ranker or telemetry."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import rag
import server


def product(name, skus, text):
    return (
        f"文档属性:产品信息\n产品名:{name} (SKU:{skus})\n"
        f"分段标题:{name} 规格\n分段内容:{text}"
    )


BOARD = product("DemoS3", "D128/D128-V1B", "A")
LITE = product("DemoS3-Lite", "D128-L", "B")
OTHER = product("Demo2", "D102", "DemoS3 compatible with D128-V1B")
LINK = "[DemoS3 accessory](https://example.org/demo.pdf)"


def response(*texts):
    return json.dumps({"code": 0, "data": {"result_list": [{"content": t} for t in texts]}})


class SearchEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target, name, value in (
            (server.cloud_logger, "emit", Mock()),
            (server, "jev_ranker", SimpleNamespace(configured=False)),
            (server, "_search_continuations", server._SearchContinuations()),
            (rag, "PRODUCT_TIEBREAK", True),
        ):
            stub = patch.object(target, name, value)
            stub.start()
            self.addCleanup(stub.stop)

    def test_clean_only_a_standalone_brand_prefix(self):
        for query in ("M5Stack", "m5stack_api", "M5StackCoreS3", "vendor/m5stack-lib"):
            with self.subTest(query=query), patch.object(
                rag, "search_knowledge_documents", return_value=response(LINK)
            ) as search:
                rag.retrieve_knowledge_text(query, is_chip=False)
                search.assert_called_once_with(query, 10, None)

    def test_legacy_arguments_and_source_distinctions(self):
        def upstream(query, limit, condition):
            self.assertEqual(limit, 10)
            if condition == rag.create_type_filter([4]):
                self.assertEqual(query, "M5Stack DemoS3")
                return response("PDF", "PDF")
            self.assertEqual(condition, rag.create_type_filter([0, 1, 2]))
            self.assertEqual(query, "DemoS3")
            points = [
                {"content": LINK}, {"content": LINK}, {}, {"content": " "}, {"content": None},
                {"content": BOARD, "doc_info": {"doc_name": "a", "title": "A"}},
                {"content": BOARD, "doc_info": {"doc_name": "b", "title": "B"}},
            ]
            return json.dumps({"code": 0, "data": json.dumps({"result_list": points})})

        with patch.object(rag, "search_knowledge_documents", side_effect=upstream) as search:
            result = rag.retrieve_knowledge_text("M5Stack DemoS3", 1, True, "product")
        self.assertEqual(search.call_count, 2)
        self.assertEqual([row["source"] for row in result["blocks"]["main"]], ["", "a", "b"])
        self.assertEqual(len(result["blocks"]["chip"]), 1)
        self.assertEqual(result["info"].count("PDF"), 1)
        self.assertEqual(result["info"].count(BOARD), 2)

    async def test_lexical_ties_only(self):
        for query, expected in (
            ("DemoS3", [BOARD, LINK, OTHER, LITE]),
            ("d128-v1b", [BOARD, OTHER, LINK, LITE]),
            ("DemoS3 vs Demo2", [OTHER, LINK, LITE, BOARD]),
            ("DemoS3-Unknown", [OTHER, LINK, LITE, BOARD]),
            ("D128-V1B-X", [OTHER, LINK, LITE, BOARD]),
            ("DemoS3 compatible", [OTHER, LINK, BOARD, LITE]),
        ):
            with self.subTest(query=query), patch.object(
                rag, "search_knowledge_documents", return_value=response(OTHER, LINK, LITE, BOARD)
            ):
                result = await server.mcp.call_tool("knowledge_search", {"query": query})
                text = result.structured_content["text"]
                self.assertIn("\n---\n".join(expected), text)

    def test_longer_product_names_only_override_contained_matches(self):
        def block(name):
            return {"content": f"Document Type: Product\nProduct Name: {name}\nProduct specs"}

        base, pro = block("DemoS3"), block("DemoS3 Pro")
        for query, first in (
            ("DemoS3 Pro", pro),
            ("DemoS3 Pro pinout", pro),
            ("DemoS3 Pro 的引脚", pro),
            ("DemoS3 Pro and DemoS3", base),
            ("DemoS3 vs DemoS3 Pro", base),
        ):
            with self.subTest(query=query):
                result = {"blocks": {"main": [base, pro]}}
                text, _, _ = server.rank_search_document(result, query, False)
                self.assertIn("\n" + first["content"] + "\n---\n", text)

    async def test_jev_gets_unique_evidence_and_controls_final_order(self):
        ranked = SimpleNamespace(
            configured=True,
            rank=Mock(side_effect=lambda q, rows: SimpleNamespace(
                blocks=rows[:3], latency_ms=1, model="fixture",
            )),
        )
        with (
            patch.object(server, "jev_ranker", ranked),
            patch.object(rag, "search_knowledge_documents",
                         return_value=response(OTHER, OTHER, LITE, BOARD)),
        ):
            reply = await server.mcp.call_tool("knowledge_search", {"query": "DemoS3"})
        ranked.rank.assert_called_once()
        self.assertEqual([b["content"] for b in ranked.rank.call_args.args[1]], [OTHER, LITE, BOARD])
        self.assertIn("\n---\n".join((OTHER, LITE, BOARD)), reply.content[0].text)

    async def test_unavailable_source_is_not_an_empty_search(self):
        for error in (
            json.dumps({"code": 27, "message": "internal detail"}),
            json.dumps({"code": 0, "data": "malformed"}),
            json.dumps({"code": 0, "data": {}}),
        ):
            with self.subTest(error=error), patch.object(
                rag, "search_knowledge_documents", return_value=error
            ):
                reply = await server.mcp.call_tool("knowledge_search", {"query": "DemoS3"})
                self.assertTrue(reply.is_error)
                self.assertNotIn("internal detail", reply.content[0].text)
        for query, notice in (("DemoS3", "No documentation excerpts"), ("资料", "未匹配")):
            with patch.object(rag, "search_knowledge_documents", return_value=response()):
                reply = await server.mcp.call_tool("knowledge_search", {"query": query})
                self.assertFalse(reply.is_error)
                self.assertIn(notice, reply.content[0].text)

    async def test_partial_failure_warning_survives_pagination(self):
        for failed_pdf, query, notice in (
            (True, "DemoS3", "Chip datasheets unavailable"),
            (False, "主控", "主知识库暂不可用"),
        ):
            def upstream(q, limit, condition):
                if bool(condition) == failed_pdf:
                    return json.dumps({"code": 27, "message": "internal detail"})
                return response("one" * 60, "two" * 60, "three" * 45)

            with (
                self.subTest(query=query),
                patch.object(rag, "search_knowledge_documents", side_effect=upstream),
                patch.object(server, "SEARCH_OUTPUT_MAX_CHARS", 640),
            ):
                offset = 0
                combined = ""
                while True:
                    result = await server.mcp.call_tool(
                        "knowledge_search", {"query": query, "is_chip": True, "offset": offset}
                    )
                    page = result.structured_content
                    self.assertLessEqual(len(page["text"]), 640)
                    combined += page["text"][:page["returned_chars"]]
                    if not page["has_more"]:
                        break
                    self.assertGreater(page["next_offset"], offset)
                    offset = page["next_offset"]
                self.assertGreater(offset, 0)
                self.assertEqual(len(combined), page["total_chars"])
                self.assertIn(notice, combined)
                self.assertNotIn("internal detail", combined)
                for text in ("one" * 60, "two" * 60, "three" * 45):
                    self.assertEqual(combined.count(text), 1)

    def test_source_notice_does_not_split_a_normal_block(self):
        for limit, length in ((640, 340), (12000, 11700)):
            with self.subTest(limit=limit):
                first = "a" * (length - 170) + "\n" + "b" * 169
                blocks = [{"kind": "main", "content": value} for value in (first, "c" * 500)]
                text, spans = server.build_search_document(
                    blocks, english=True, unavailable_source="chip"
                )
                page, meta = server.paginate_search_text(text, 0, limit, spans)
                self.assertIn("Chip datasheets unavailable", page)
                self.assertIn(first, page)
                self.assertLessEqual(len(page), limit)
                tail, end = server.paginate_search_text(text, meta["next_offset"], limit, spans)
                self.assertFalse(end["has_more"])
                self.assertEqual(page[:meta["returned_chars"]] + tail, text)

    async def test_continuation_rejects_source_loss_or_recovery(self):
        def upstream(query, limit, condition):
            source = "chip" if condition else "main"
            if source == unavailable:
                return json.dumps({"code": 27})
            return response(source * 40, "x" * 340, "y" * 420)

        for initial, changed in (("", "chip"), ("chip", ""), ("main", "chip")):
            with (
                self.subTest(initial=initial, changed=changed),
                patch.object(rag, "search_knowledge_documents", side_effect=upstream),
                patch.object(server, "SEARCH_OUTPUT_MAX_CHARS", 512),
            ):
                args = {"query": "DemoS3 pinout", "is_chip": True}
                unavailable = initial
                first = await server.mcp.call_tool("knowledge_search", args)
                offset = first.structured_content["next_offset"]
                self.assertGreater(offset, 0)
                unavailable = changed
                stale = await server.mcp.call_tool("knowledge_search", {**args, "offset": offset})
                self.assertTrue(stale.is_error)
                self.assertIn("offset=0", stale.content[0].text)
                restart = await server.mcp.call_tool("knowledge_search", args)
                self.assertFalse(restart.is_error)
                resumed = await server.mcp.call_tool(
                    "knowledge_search", {**args, "offset": restart.structured_content["next_offset"]}
                )
                self.assertFalse(resumed.is_error)

    def test_continuation_checks_are_bounded_and_preserve_arbitrary_offsets(self):
        guard = server._SearchContinuations(limit=2, ttl=30)
        with patch.object(server.time, "monotonic", return_value=100) as clock:
            self.assertTrue(guard.check(1, 0, 400, "first"))
            self.assertTrue(guard.check(2, 0, 400, "second"))
            self.assertTrue(guard.check(1, 100, None, "arbitrary"))
            self.assertFalse(guard.check(1, 400, None, "second"))
            self.assertTrue(guard.check(2, 400, 800, "second"))
            self.assertTrue(guard.check(1, 400, None, "evicted"))
            self.assertFalse(guard.check(2, 800, None, "changed"))
            clock.return_value += 31
            self.assertTrue(guard.check(2, 800, None, "expired"))

    def test_lexical_switch_and_localized_headers(self):
        other = {"content": product("Demo2", "D102", "D177-A D155-A")}
        for label, target in (
            ("D177-A", "文档属性：产品信息\r\n产品名：Demo7（SKU：D177／D177-A）\r\n分段内容：C"),
            ("D155-A", "Document Type: Product\nProduct Name: Demo5 (SKU: D155/D155-A)"),
        ):
            blocks = {"blocks": {"main": [other, {"content": target}]}}
            for enabled in (True, False):
                with self.subTest(label=label, enabled=enabled), patch.object(
                    rag, "PRODUCT_TIEBREAK", enabled
                ):
                    text, _, mode = server.rank_search_document(blocks, label, False)
                    self.assertEqual(mode, "lexical")
                    self.assertEqual(text.index(target) < text.index(other["content"]), enabled)
