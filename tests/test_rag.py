import unittest
from types import SimpleNamespace
from unittest.mock import patch

import rag


class RagRequestTests(unittest.TestCase):
    def test_volcengine_rerank_is_disabled(self):
        fake_request = SimpleNamespace(
            method="POST",
            path="/api/knowledge/collection/search_knowledge",
            headers={},
            body="{}",
        )
        fake_response = SimpleNamespace(raise_for_status=lambda: None, text="{}")
        fake_session = SimpleNamespace(request=lambda **_kwargs: fake_response)

        with (
            patch.object(rag, "prepare_request", return_value=fake_request) as prepare,
            patch.object(rag, "get_http_session", return_value=fake_session),
        ):
            rag.search_knowledge_documents("CoreS3", limit_num=10)

        request_data = prepare.call_args.kwargs["data"]
        post_processing = request_data["post_processing"]
        self.assertIs(post_processing["rerank_switch"], False)
        self.assertNotIn("rerank_model", post_processing)
        self.assertNotIn("rerank_threshold", post_processing)
        self.assertNotIn("rerank_instruction", post_processing)


if __name__ == "__main__":
    unittest.main()
