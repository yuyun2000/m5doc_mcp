import unittest
from types import SimpleNamespace
from unittest.mock import patch

import requests

from jev_ranker import (
    JevConfig,
    JevRankError,
    JevRanker,
    normalize_systemone_url,
)


def make_config(**overrides):
    values = dict(
        enabled=True,
        api_url="https://api.inferera.com/v1/systemone",
        api_key="fake-jev-key",
        model="jev-test",
        top_k=3,
        connect_timeout=2.0,
        read_timeout=5.0,
        max_retries=0,
        pool_connections=2,
        pool_maxsize=4,
    )
    values.update(overrides)
    return JevConfig(**values)


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class JevRankerTests(unittest.TestCase):
    def test_normalize_systemone_url_accepts_origin_and_v1(self):
        self.assertEqual(
            normalize_systemone_url("https://api.inferera.com"),
            "https://api.inferera.com/v1/systemone",
        )
        self.assertEqual(
            normalize_systemone_url("https://api.inferera.com/v1/"),
            "https://api.inferera.com/v1/systemone",
        )
        self.assertEqual(
            normalize_systemone_url("https://proxy.example/custom/systemone"),
            "https://proxy.example/custom/systemone",
        )

    def test_build_payload_uses_one_choice_question_with_every_block(self):
        blocks = [
            {"source": "core.csv", "title": "CoreS3", "content": "block zero"},
            {"source": "unit.csv", "title": "Unit", "content": "block one"},
        ]
        payload = JevRanker(make_config()).build_payload("CoreS3 主控是什么", blocks)

        self.assertEqual(list(payload["questions"]), ["best_evidence"])
        question = payload["questions"]["best_evidence"]
        self.assertEqual(question["type"], "choice")
        self.assertEqual(set(question["criteria"]), {"s0", "s1"})
        self.assertEqual(question["criteria"]["s0"]["text"], "block zero")
        self.assertEqual(question["criteria"]["s1"]["source"], "unit.csv")
        self.assertEqual(payload["state"]["query"], "CoreS3 主控是什么")

    def test_rank_makes_one_post_and_keeps_top_k_in_probability_order(self):
        blocks = [
            {"source": "a", "title": "", "content": "block a"},
            {"source": "b", "title": "", "content": "block b"},
            {"source": "c", "title": "", "content": "block c"},
        ]
        response = FakeResponse(
            200,
            {
                "model": "jev-1.14.0",
                "answers": {
                    "best_evidence": {
                        "type": "choice",
                        "choice": "s1",
                        "confidence": 0.7,
                        "probabilities": {"s0": 0.1, "s1": 0.7, "s2": 0.2},
                    }
                },
                "usage": {"input_tokens": 123, "output_tokens": 7, "total_tokens": 130},
            },
        )
        with patch.object(requests.Session, "post", return_value=response) as post:
            result = JevRanker(make_config(top_k=2)).rank("query", blocks)

        self.assertEqual(post.call_count, 1)
        request_payload = post.call_args.kwargs["json"]
        self.assertEqual(list(request_payload["questions"]), ["best_evidence"])
        self.assertEqual(len(request_payload["questions"]["best_evidence"]["criteria"]), 3)
        self.assertEqual([b["content"] for b in result.blocks], ["block b", "block c"])
        self.assertEqual(result.selected_ids, ("s1", "s2"))
        self.assertEqual(result.usage["total_tokens"], 130)
        self.assertEqual(result.model, "jev-1.14.0")

    def test_rank_returns_safe_error_without_leaking_key(self):
        with patch.object(requests.Session, "post", return_value=FakeResponse(500, {"error": "secret"})):
            with self.assertRaises(JevRankError) as raised:
                JevRanker(make_config(api_key="ultra-secret-jev-key")).rank(
                    "query", [{"content": "block"}]
                )
        self.assertEqual(raised.exception.reason, "http_500")
        self.assertNotIn("ultra-secret-jev-key", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
