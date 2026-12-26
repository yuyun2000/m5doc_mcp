import asyncio
import json
import logging
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from cloud_logging import (
    AsyncCloudLogger,
    CloudLogConfig,
    CloudLogHandler,
    RequestTelemetryMiddleware,
    _credential_setting,
    _jsonrpc_method_from_body,
    _jsonrpc_metadata_from_body,
    _MCPClientRegistry,
    classify_http_traffic,
    redact_log_message,
    request_metadata_from_scope,
    resolve_client_ip_from_scope,
)
from server import run_blocking_tool


def make_config(**overrides):
    values = {
        "enabled": True,
        "endpoint": "tls.example.test",
        "region": "cn-beijing",
        "access_key": "test-access-key",
        "secret_key": "test-secret-key",
        "topic_id": "test-topic-id",
        "source": "m5doc-mcp-test",
        "batch_size": 10,
        "flush_interval": 0.01,
        "queue_capacity": 100,
        "request_timeout": 1,
        "shutdown_timeout": 1,
        "max_backoff": 0.1,
        "trusted_proxies": ("127.0.0.1/32", "::1/128"),
        "fingerprint_salt": "unit-test-salt",
        "collect_client_ip": True,
        "message_log_interval_seconds": 60,
        "message_log_max_keys": 100,
    }
    values.update(overrides)
    return CloudLogConfig(**values)


class FakeTLSService:
    def __init__(self):
        self.requests = []

    def put_logs_v2(self, request):
        self.requests.append(request)


class LegacyPutLogsV2Logs:
    """Matches the volcengine 1.0.123 constructor used in production."""

    def __init__(self, source=None, filename=None):
        self.source = source
        self.filename = filename
        self.log_tags = {}
        self.logs = []

    def add_log(self, contents, log_time=0, time_ns=None):
        self.logs.append(
            type(
                "LegacyLog",
                (),
                {"log_dict": contents, "time": log_time, "time_ns": time_ns},
            )()
        )


class CloudLoggingTests(unittest.TestCase):
    def test_placeholder_tls_credential_falls_back_to_existing_volcengine_key(self):
        value = _credential_setting(
            {"access_key": "your_placeholder"},
            "access_key",
            "M5DOC_TEST_UNUSED_ACCESS_KEY",
            "existing-volcengine-key",
        )

        self.assertEqual(value, "existing-volcengine-key")

    def test_queue_is_non_blocking_and_bounded(self):
        logger = AsyncCloudLogger(make_config(queue_capacity=1))

        self.assertTrue(logger.emit("first"))
        self.assertFalse(logger.emit("second"))
        self.assertEqual(logger.status()["dropped"], 1)

    def test_background_worker_batches_and_uploads(self):
        service = FakeTLSService()
        logger = AsyncCloudLogger(
            make_config(), service_factory=lambda _config: service
        )

        with patch("cloud_logging.PutLogsV2Logs", LegacyPutLogsV2Logs):
            self.assertTrue(logger.start())
            logger.emit("mcp_tool_call", outcome="success", query_len=12)
            logger.stop()

        uploaded_events = []
        for request in service.requests:
            self.assertEqual(request.topic_id, "test-topic-id")
            for log in request.logs.logs:
                self.assertIsNone(log.time_ns)
                uploaded_events.append(log.log_dict["event"])
        self.assertIn("mcp_tool_call", uploaded_events)
        self.assertGreaterEqual(logger.status()["uploaded"], 1)

    def test_forwarded_ip_is_only_trusted_from_configured_proxy(self):
        config = make_config()
        headers = [
            (b"x-forwarded-for", b"192.0.2.99, 203.0.113.8, 127.0.0.1"),
            (b"user-agent", b"codex/1.0"),
            (b"accept-language", b"zh-CN"),
        ]
        trusted_scope = {
            "type": "http",
            "client": ("127.0.0.1", 50123),
            "headers": headers,
            "method": "POST",
            "path": "/mcp",
            "scheme": "https",
            "http_version": "1.1",
        }
        direct_scope = {**trusted_scope, "client": ("198.51.100.7", 50123)}

        trusted = request_metadata_from_scope(trusted_scope, config)
        direct = request_metadata_from_scope(direct_scope, config)

        self.assertEqual(trusted["client_ip"], "203.0.113.8")
        self.assertEqual(direct["client_ip"], "198.51.100.7")
        self.assertEqual(len(trusted["client_fingerprint"]), 32)
        self.assertEqual(
            trusted["client_fingerprint"],
            request_metadata_from_scope(trusted_scope, config)["client_fingerprint"],
        )

        trusted_scope["headers"].append((b"x-real-ip", b"198.51.100.23"))
        with_real_ip = request_metadata_from_scope(trusted_scope, config)
        self.assertEqual(with_real_ip["client_ip"], "198.51.100.23")

    def test_internal_ip_resolution_does_not_depend_on_log_collection(self):
        config = make_config(collect_client_ip=False)
        scope = {
            "type": "http",
            "client": ("127.0.0.1", 50123),
            "headers": [(b"x-real-ip", b"198.51.100.44")],
            "method": "POST",
            "path": "/mcp",
        }

        metadata = request_metadata_from_scope(scope, config)
        resolved_ip, peer_ip = resolve_client_ip_from_scope(scope, config)

        self.assertEqual(metadata["client_ip"], "")
        self.assertEqual(metadata["peer_ip"], "")
        self.assertEqual(resolved_ip, "198.51.100.44")
        self.assertEqual(peer_ip, "127.0.0.1")

    def test_log_redaction_masks_credentials(self):
        message = "Authorization: Bearer token-123 api_key=secret-456"
        redacted = redact_log_message(message)

        self.assertNotIn("token-123", redacted)
        self.assertNotIn("secret-456", redacted)
        self.assertIn("<redacted>", redacted)

    def test_cloud_handler_enqueues_without_exception_text(self):
        logger = AsyncCloudLogger(make_config(queue_capacity=2))
        handler = CloudLogHandler(logger)
        record = logging.LogRecord(
            "m5doc_test",
            logging.ERROR,
            __file__,
            1,
            "failed with api_key=secret-value",
            (),
            None,
        )

        handler.emit(record)

        payload = logger._queue.get_nowait()
        self.assertEqual(payload["event"], "application_log")
        self.assertNotIn("secret-value", payload["message"])

    def test_jsonrpc_method_rejects_arbitrary_client_text(self):
        body = b'{"jsonrpc":"2.0","method":"private user question"}'

        self.assertEqual(_jsonrpc_method_from_body(body, True, False), "invalid")

    def test_metadata_allowlist_redacts_identity_and_ignores_arguments(self):
        body = json.dumps({
            "method": "tools/call",
            "params": {
                "_meta": {"io.modelcontextprotocol/clientInfo": {"name": "client api_key=secret-value", "version": "1.0"}},
                "arguments": {"question": "private-question", "clientInfo": {"name": "fake-agent"}},
            },
        }).encode()
        metadata = _jsonrpc_metadata_from_body(body, True, False)
        self.assertIn("<redacted>", metadata["mcp_client_name"])
        self.assertNotIn("secret-value", repr(metadata))
        self.assertNotIn("private-question", repr(metadata))
        self.assertNotIn("fake-agent", repr(metadata))
        self.assertEqual(_jsonrpc_metadata_from_body(body, True, True), {})

    def test_session_registry_is_bounded_expires_and_separates_clients(self):
        registry = _MCPClientRegistry(max_keys=1, ttl=10)
        with patch("cloud_logging.time.monotonic", return_value=0):
            registry.put(("session1", "fp1"), {"mcp_client_name": "Cursor"})
            self.assertEqual(registry.get(("session1", "fp2")), {})
            self.assertEqual(registry.get(("session1", "fp1"))["mcp_client_name"], "Cursor")
            registry.put(("session2", "fp2"), {"mcp_client_name": "Codex"})
            self.assertEqual(registry.get(("session1", "fp1")), {})
        with patch("cloud_logging.time.monotonic", return_value=11):
            self.assertEqual(registry.get(("session2", "fp2")), {})

    def test_only_exact_read_discovery_404_is_expected(self):
        for path in ("/.well-known/oauth-authorization-server/sse", "/sse/.well-known/openid-configuration", "/mcp/.well-known/oauth-protected-resource"):
            self.assertEqual(classify_http_traffic("GET", path, 404), "oauth_discovery")
            self.assertEqual(classify_http_traffic("POST", path, 404), "not_found")
            self.assertEqual(classify_http_traffic("GET", path, 500), "server_error")
        self.assertEqual(classify_http_traffic("POST", "/messages/", 404), "not_found")
        self.assertEqual(classify_http_traffic("GET", "/.well-known/oauth-protected-resource/unknown", 404), "not_found")


class RequestTelemetryTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _message_scope():
        return {
            "type": "http",
            "client": ("198.51.100.10", 50000),
            "headers": [
                (b"host", b"mcp.m5stack.com"),
                (b"user-agent", b"Cursor/3.13.10"),
            ],
            "method": "POST",
            "path": "/messages/",
            "scheme": "https",
            "http_version": "1.1",
        }

    async def test_successful_message_posts_are_sampled_by_client_and_method(self):
        logger = AsyncCloudLogger(make_config(enabled=False))
        emitted = []
        logger.emit = lambda event, **fields: emitted.append((event, fields)) or True
        bodies_seen = []

        async def downstream(_scope, receive, send):
            chunks = []
            while True:
                message = await receive()
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    break
            bodies_seen.append(b"".join(chunks))
            await send({"type": "http.response.start", "status": 202, "headers": []})
            await send({"type": "http.response.body", "body": b"Accepted"})

        middleware = RequestTelemetryMiddleware(downstream, logger)
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"arguments": {"query": "private-user-question"}},
            }
        ).encode()

        async def run_request():
            split = len(payload) // 2
            messages = [
                {"type": "http.request", "body": payload[:split], "more_body": True},
                {"type": "http.request", "body": payload[split:], "more_body": False},
            ]

            async def receive():
                return messages.pop(0)

            async def send(_message):
                return None

            await middleware(self._message_scope(), receive, send)

        await run_request()
        await run_request()

        self.assertEqual(bodies_seen, [payload, payload])
        self.assertEqual(len(emitted), 1)
        event, fields = emitted[0]
        self.assertEqual(event, "http_request")
        self.assertEqual(fields["mcp_jsonrpc_method"], "tools/call")
        self.assertTrue(fields["transport_log_sampled"])
        self.assertNotIn("private-user-question", repr(fields))
        self.assertEqual(logger.status()["suppressed_transport_logs"], 1)

    async def test_message_post_errors_are_never_sampled(self):
        logger = AsyncCloudLogger(make_config(enabled=False))
        emitted = []
        logger.emit = lambda event, **fields: emitted.append((event, fields)) or True

        async def downstream(_scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 400, "headers": []})
            await send({"type": "http.response.body", "body": b"Bad Request"})

        middleware = RequestTelemetryMiddleware(downstream, logger)
        payload = b'{"jsonrpc":"2.0","method":"ping"}'

        async def run_request():
            async def receive():
                return {"type": "http.request", "body": payload, "more_body": False}

            async def send(_message):
                return None

            await middleware(self._message_scope(), receive, send)

        await run_request()
        await run_request()

        self.assertEqual(len(emitted), 2)
        self.assertTrue(all(fields["status_code"] == 400 for _, fields in emitted))
        self.assertTrue(
            all("transport_log_sampled" not in fields for _, fields in emitted)
        )
        self.assertEqual(logger.status()["suppressed_transport_logs"], 0)

    async def test_expected_oauth_discovery_404_is_preserved_and_classified(self):
        logger = AsyncCloudLogger(make_config(enabled=False))
        emitted = []
        logger.emit = lambda event, **fields: emitted.append((event, fields)) or True

        async def downstream(_scope, _receive, send):
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b"Not Found"})

        middleware = RequestTelemetryMiddleware(downstream, logger)
        scope = {
            "type": "http",
            "client": ("198.51.100.10", 50000),
            "headers": [(b"host", b"mcp.m5stack.com")],
            "method": "GET",
            "path": "/.well-known/oauth-protected-resource/sse",
            "scheme": "https",
            "http_version": "1.1",
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(_message):
            return None

        await middleware(scope, receive, send)

        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0][1]["status_code"], 404)
        self.assertEqual(emitted[0][1]["traffic_class"], "oauth_discovery")

    async def test_legacy_session_identity_follows_initialize_without_ip_guessing(self):
        logger = AsyncCloudLogger(make_config(enabled=False, message_log_interval_seconds=0))
        emitted = []
        logger.emit = lambda event, **fields: emitted.append((event, fields)) or True
        status = 202

        async def downstream(scope, receive, send):
            await receive()
            self.assertIsNotNone(scope["state"]["m5doc_request_metadata"])
            await send({"type": "http.response.start", "status": status, "headers": []})
            await send({"type": "http.response.body", "body": b"Accepted"})

        middleware = RequestTelemetryMiddleware(downstream, logger)

        async def request(payload, session="1" * 32):
            scope = {**self._message_scope(), "query_string": f"session_id={session}".encode()}

            async def receive():
                return {"type": "http.request", "body": json.dumps(payload).encode()}

            async def send(_message):
                pass

            await middleware(scope, receive, send)
            return emitted[-1][1]

        initialized = await request({"method": "initialize", "params": {"clientInfo": {"name": "Cursor", "version": "3"}}})
        cached = await request({"method": "tools/list"})
        other_session = await request({"method": "tools/list"}, session="2" * 32)
        self.assertEqual(initialized["mcp_client_name"], "Cursor")
        self.assertEqual(cached["mcp_client_name"], "Cursor")
        self.assertEqual(cached["client_identity_source"], "mcp_session")
        self.assertNotIn("mcp_client_name", other_session)
        status = 404
        await request({"method": "initialize", "params": {"clientInfo": {"name": "Rejected"}}}, session="3" * 32)
        status = 202
        rejected = await request({"method": "tools/list"}, session="3" * 32)
        self.assertNotIn("mcp_client_name", rejected)


class ToolConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_timed_out_worker_keeps_admission_slot_until_it_exits(self):
        release_worker = threading.Event()
        executor = ThreadPoolExecutor(max_workers=1)
        semaphore = asyncio.Semaphore(1)

        try:
            with self.assertRaises(asyncio.TimeoutError):
                await run_blocking_tool(
                    semaphore,
                    executor,
                    lambda: release_worker.wait(1),
                    timeout=0.01,
                    queue_timeout=0.01,
                )
            self.assertTrue(semaphore.locked())

            release_worker.set()
            deadline = time.monotonic() + 1
            while semaphore.locked() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertFalse(semaphore.locked())
        finally:
            release_worker.set()
            executor.shutdown(wait=True)

    async def test_cancelled_worker_keeps_admission_slot_until_it_exits(self):
        release_worker = threading.Event()
        worker_started = threading.Event()
        executor = ThreadPoolExecutor(max_workers=1)
        semaphore = asyncio.Semaphore(1)

        def blocking_call():
            worker_started.set()
            release_worker.wait(1)

        task = asyncio.create_task(
            run_blocking_tool(
                semaphore,
                executor,
                blocking_call,
                timeout=1,
                queue_timeout=0.1,
            )
        )
        try:
            while not worker_started.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(semaphore.locked())

            release_worker.set()
            deadline = time.monotonic() + 1
            while semaphore.locked() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertFalse(semaphore.locked())
        finally:
            release_worker.set()
            executor.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
