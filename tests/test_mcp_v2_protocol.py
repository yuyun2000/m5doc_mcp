import json
import unittest
from unittest.mock import patch

import httpx2

import server


class MCPV2ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def _assert_post_sse_alias_preserves_security_and_logs_identity(self, client):
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "MCP-Method": "tools/call", "MCP-Name": "knowledge_search", "User-Agent": "node"}
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {
                "name": "knowledge_search", "arguments": {"query": "public smoke question"},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {"name": "Cursor", "version": "3.0"},
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            },
        }
        with patch.object(server, "retrieve_knowledge_text", return_value="official result"), patch.object(server.cloud_logger, "emit", return_value=True) as emit:
            response = await client.post("/sse", json=payload, headers=headers)
            events = {call.args[0]: call.kwargs for call in emit.call_args_list if call.args}
        denied_host = await client.post("/sse", json=payload, headers={**headers, "Host": "evil.example"})
        denied_origin = await client.post("/sse", json=payload, headers={**headers, "Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["result"]["isError"])
        self.assertEqual(denied_host.status_code, 421)
        self.assertEqual(denied_origin.status_code, 403)
        for event in ("http_request", "mcp_tool_call"):
            self.assertEqual(events[event]["mcp_client_name"], "Cursor")
            self.assertEqual(events[event]["http_path"], "/sse")
        self.assertNotIn("public smoke question", repr(events["http_request"]))

    async def test_modern_discover_legacy_initialize_and_transport_security(self):
        transport = httpx2.ASGITransport(app=server.app)
        base_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Host": "mcp.m5stack.com",
        }
        modern_headers = {
            **base_headers,
            "MCP-Protocol-Version": "2026-07-28",
            "MCP-Method": "server/discover",
        }
        modern_body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "server/discover",
            "params": {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {
                        "name": "m5doc-test",
                        "version": "1.0",
                    },
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            },
        }
        legacy_body = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "legacy-test", "version": "1.0"},
            },
        }

        async with (
            server.mcp.session_manager.run(),
            httpx2.AsyncClient(
                transport=transport,
                base_url="https://mcp.m5stack.com",
            ) as client,
        ):
            await self._assert_post_sse_alias_preserves_security_and_logs_identity(client)
            modern = await client.post("/mcp", json=modern_body, headers=modern_headers)
            legacy = await client.post("/mcp", json=legacy_body, headers=base_headers)
            modern_list = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/list",
                    "params": modern_body["params"],
                },
                headers={**modern_headers, "MCP-Method": "tools/list"},
            )
            legacy_list = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
                headers={**base_headers, "MCP-Protocol-Version": "2025-11-25"},
            )
            legacy_message = await client.post(
                "/messages?session_id=missing",
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=base_headers,
            )
            invalid_host = await client.post(
                "/mcp",
                json=legacy_body,
                headers={**base_headers, "Host": "evil.example"},
            )
            invalid_origin = await client.post(
                "/mcp",
                json=legacy_body,
                headers={**base_headers, "Origin": "https://evil.example"},
            )
            oversized = await client.post(
                "/mcp",
                content=json.dumps({**modern_body, "padding": "x" * (4 * 1024 * 1024)}),
                headers=modern_headers,
            )

        self.assertEqual(modern.status_code, 200)
        self.assertIn("2026-07-28", modern.json()["result"]["supportedVersions"])
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(legacy.json()["result"]["protocolVersion"], "2025-11-25")
        expected_tools = ["knowledge_search", "knowledge_answer", "knowledge_feedback"]
        self.assertEqual(
            [tool["name"] for tool in modern_list.json()["result"]["tools"]],
            expected_tools,
        )
        self.assertEqual(
            [tool["name"] for tool in legacy_list.json()["result"]["tools"]],
            expected_tools,
        )
        self.assertIn("outputSchema", modern_list.json()["result"]["tools"][0])
        self.assertNotEqual(legacy_message.status_code, 307)
        self.assertNotIn("location", legacy_message.headers)
        self.assertEqual(invalid_host.status_code, 421)
        self.assertEqual(invalid_origin.status_code, 403)
        self.assertEqual(oversized.status_code, 413)

    def test_legacy_and_streamable_routes_are_present(self):
        paths = {getattr(route, "path", "") for route in server.starlette_app.routes}
        self.assertTrue({"/sse", "/messages", "/mcp", "/health"}.issubset(paths))


if __name__ == "__main__":
    unittest.main()
