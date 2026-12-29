"""Synthetic product exports exercise the real registered MCP search tool."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import rag
import server
from search_attachments import page_attachments


def product(title, content, name="Core2", sku="K010"):
    return (
        f"文档属性:产品信息\n产品名:{name} (SKU:{sku})\n"
        f"分段标题:{name} {title}\n分段内容:{content}"
    )


def extract(block):
    return page_attachments(block, None, 0, len(block))[0]


class SearchAttachmentTests(unittest.IsolatedAsyncioTestCase):
    def test_block_scope_viewers_and_merged_headings(self):
        main = [
            product(
                "",
                '<PictureViewer><img src="https://example.org/cover.webp"></PictureViewer>',
            ),
            product(
                "管脚映射 BUS & 端口说明 & 尺寸图",
                """
                <img class="png" src="https://example.org/Core2GPIO.png">
                <img alt="module size" src="https://example.org/Core2 v1.1/a.jpg"/>
                ![?](https://example.org/ambiguous.png)
            """,
            ),
            product(
                "原理图",
                """
                [Core2 核心部分 原理图 PDF](https://example.org/a.pdf)
                [扩展板](https://example.org/b.pdf)
                <SchViewer>
                <img src="https://example.org/a_page_01.png">
                <img src="https://example.org/b_page_01.png">
                </SchViewer>
            """,
            ),
        ]
        text, spans = server.build_search_document(
            [{"kind": "main", "content": body} for body in main]
        )
        items, truncated = page_attachments(text, spans, 0, len(text))
        self.assertFalse(truncated)
        self.assertEqual(
            [x["resource_type"] for x in items],
            ["appearance", "pinout", "dimensions", "unknown"] + ["schematic"] * 4,
        )
        self.assertTrue(
            all(x["product"] == "Core2" and x["sku"] == "K010" for x in items)
        )
        self.assertTrue(all(x["version"] is None for x in items))
        self.assertTrue(all(text.startswith(x["url"], x["url_offset"]) for x in items))

    async def test_registered_tool_paginates_without_changing_text_or_losing_context(
        self,
    ):
        main = [
            product(
                "规格参数 & 三轴方向示意图",
                '<img src="https://example.org/imu.jpg">',
                "Core2 v1.1",
                "K010-V11",
            ),
            product(
                "原理图",
                "[原理图](https://example.org/wiring.pdf)\n<SchViewer>\n"
                + "\n".join(
                    f'<img src="https://example.org/{i}.png">' for i in range(5)
                )
                + "\n</SchViewer>",
                "Core2 v1.1",
                "K010-V11",
            ),
            product("外观", '<img src="https://example.org/other.jpg">'),
        ]
        payload = json.dumps(
            {"code": 0, "data": {"result_list": [{"content": s} for s in main]}}
        )
        with (
            patch.object(server, "jev_ranker", SimpleNamespace(configured=False)),
            patch.object(server.cloud_logger, "emit", return_value=True),
            patch.object(server, "SEARCH_OUTPUT_MAX_CHARS", 512),
            patch.object(
                rag, "search_knowledge_documents", return_value=payload
            ) as provider,
        ):
            args = {"query": "Core2 v1.1 原理图", "filter_type": "product"}
            text, spans, _ = server.rank_search_document(
                {"blocks": {"main": [{"content": s} for s in main]}},
                args["query"],
                False,
            )
            items, pages, body = [], 0, ""
            while True:
                result = await server.mcp.call_tool("knowledge_search", args)
                page = result.structured_content
                expected, pagination = server.paginate_search_text(
                    text, len(body), segment_spans=spans
                )
                self.assertEqual(page["text"], expected)
                self.assertEqual(result.content[0].text, expected)
                self.assertEqual({k: page[k] for k in pagination}, pagination)
                self.assertFalse(page["attachments_truncated"])
                body += page["text"][: page["returned_chars"]]
                pages += 1
                items.extend(page["attachments"])
                if not page["has_more"]:
                    break
                args["offset"] = page["next_offset"]
            self.assertGreater(pages, 1)
            self.assertEqual(provider.call_count, pages)
            self.assertEqual(body, text)
            self.assertEqual(items, page_attachments(text, spans, 0, len(text))[0])
            self.assertEqual(len(items), 8)
            for item in items:
                if item["sku"] == "K010":
                    self.assertEqual(item["resource_type"], "appearance")
                    self.assertIsNone(item["version"])
                else:
                    self.assertEqual(item["version"], "v1.1")
                    self.assertEqual(item["sku"], "K010-V11")
                    self.assertEqual(item["product"], "Core2 v1.1")
                    if item["url"].endswith("imu.jpg"):
                        self.assertEqual(item["resource_type"], "diagram")
                    else:
                        self.assertEqual(item["section"], "Core2 v1.1 原理图")
                        self.assertEqual(item["resource_type"], "schematic")

    def test_link_split_at_every_url_character(self):
        block = product("原理图", '<img src="https://example.org/sch.png?a=1&amp;b=2">')
        expected = extract(block)
        self.assertEqual(expected[0]["url"], "https://example.org/sch.png?a=1&b=2")
        for cut in range(block.index("https:") + 1, block.index('">')):
            self.assertEqual(page_attachments(block, None, 0, cut)[0], [])
            self.assertEqual(
                page_attachments(block, None, cut, len(block) - cut)[0], expected
            )

    def test_legacy_links_and_non_attachments(self):
        items = extract(
            """<PictureViewer>
            ![schematic](https://example.org/Core2_(v1.1).png)
            </PictureViewer>
            [Docs](https://example.org/help)
            <img src="data:image/png;base64,AAA">
            <img data-src="https://example.org/not-visible.png">
            <img src="https://[bad/image.png">
            ```html
            <img src="https://example.org/example.png">
            ```
            <a href='https://example.org/notes.PDF'>File</a>""".replace(
                "            ", ""
            )
        )
        self.assertEqual([i["resource_type"] for i in items], ["schematic", "unknown"])
        self.assertTrue(
            all(i["product"] is None and i["section"] is None for i in items)
        )

    def test_legacy_product_header_does_not_leak_to_neighboring_blocks(self):
        first = product(
            "原理图", '<img alt="product photo" src="https://example.org/s.png">'
        )
        second = product(
            "外观", '<img src="https://example.org/p.jpg">', "Core2 v1.1", "K010-V11"
        )
        third = '<img src="https://example.org/x.png">'
        items = extract(f"{first}\n---\n{second}\n---\n{third}")
        self.assertEqual(
            [x["resource_type"] for x in items], ["schematic", "appearance", "unknown"]
        )
        self.assertEqual([x["sku"] for x in items], ["K010", "K010-V11", None])

    def test_mixed_language_and_small_result_bounds(self):
        block = (
            "Document Type: Product\r\nProduct Name: Demo v2.0 (SKU:A12)\r\n"
            "Section Title: Demo Pinout\r\n"
            + "<img src='https://example.org/p.png'>"
            * 65
        )
        items, truncated = page_attachments(block, None, 0, len(block))
        self.assertTrue(truncated)
        self.assertEqual(len(items), 64)
        self.assertEqual(items[0]["sku"], "A12")
        self.assertEqual(items[0]["resource_type"], "pinout")
        self.assertEqual(items[0]["version"], "v2.0")
