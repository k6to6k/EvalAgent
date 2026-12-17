"""本地裁判联调测试。模型网关和问答探针使用合成数据，无需 API Key。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from openkb_eval.judge.client import ChatCompletionsClient, JudgeError

LABELS = ["covered", "contradicted", "untouched"]


def response(rows: object, finish: str = "stop") -> dict[str, object]:
    return {
        "model": "synthetic-version",
        "choices": [{"message": {"content": json.dumps(rows)}, "finish_reason": finish}],
    }


class AnswerJudgeIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = [{"id": index, "label": label} for index, label in enumerate(LABELS)]

    def run_demo(self, payload: dict[str, object], expected_exit: int) -> dict:
        # 用同一个演示入口覆盖执行器、裁判转换与结果输出。
        tools_dir = Path(__file__).resolve().parents[2] / "tools"
        output = io.StringIO()
        env = {
            "OPENKB_EVAL_JUDGE_API_KEY": "synthetic-key",
            "OPENKB_EVAL_JUDGE_MODEL": "synthetic-model",
            "OPENKB_EVAL_JUDGE_BASE_URL": "https://example.invalid/v1",
        }
        with (
            patch.object(sys, "path", [str(tools_dir), *sys.path]),
            patch.dict(os.environ, env),
            patch("openkb_eval.judge.client.build_opener") as factory,
            contextlib.redirect_stdout(output),
        ):
            from demo_answer_judge import main

            opener = factory.return_value
            opener.open.return_value = io.BytesIO(json.dumps(payload).encode("utf-8"))
            if expected_exit:
                with self.assertRaises(SystemExit) as failure:
                    main()
                self.assertEqual(failure.exception.code, expected_exit)
            else:
                main()
            opener.open.assert_called_once()
            request = opener.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://example.invalid/v1/chat/completions")
            self.assertEqual(request.method, "POST")
            body = json.loads(request.data)
            self.assertEqual(body["model"], "synthetic-model")
            sample = json.loads(body["messages"][1]["content"])
            self.assertEqual([item["id"] for item in sample["key_facts"]], [0, 1, 2])
            self.assertIn("60 days", sample["answer"])
            self.assertIn("30 days", sample["reference_answer"])
        self.assertNotIn(env["OPENKB_EVAL_JUDGE_API_KEY"], output.getvalue())
        return json.loads(output.getvalue())

    def assert_demo_failed(self, payload: dict[str, object]) -> None:
        result = self.run_demo(payload, expected_exit=1)
        self.assertEqual(result["batch_status"], "failed")
        self.assertIsNone(result["metric_result"]["value"])
        self.assertTrue(result["judge_errors"])

    def test_probe_to_score_with_three_labels(self) -> None:
        result = self.run_demo(response(self.rows[::-1]), expected_exit=0)
        self.assertEqual(result["batch_status"], "completed")
        self.assertEqual(result["actual_labels"], LABELS)
        self.assertEqual(result["model"], "synthetic-version")
        self.assertEqual(result["judge_calls"], 1)
        self.assertEqual(result["metric_result"]["sample"]["valid_count"], 1)
        self.assertAlmostEqual(result["metric_result"]["value"], 1 / 6)

    def test_missing_fact_does_not_produce_score(self) -> None:
        self.assert_demo_failed(response(self.rows[:2]))

    def test_duplicate_fact_does_not_produce_score(self) -> None:
        self.assert_demo_failed(response([self.rows[0], self.rows[0], self.rows[2]]))

    def test_unknown_label_does_not_produce_score(self) -> None:
        self.assert_demo_failed(response([{"id": 0, "label": "wrong"}, *self.rows[1:]]))

    def test_truncated_reply_does_not_produce_score(self) -> None:
        self.assert_demo_failed(response(self.rows, finish="length"))

    def test_missing_reply_does_not_produce_score(self) -> None:
        self.assert_demo_failed({"choices": []})

    def test_http_error_keeps_status_without_response_body(self) -> None:
        with patch("openkb_eval.judge.client.build_opener") as factory:
            factory.return_value.open.side_effect = HTTPError(
                "https://example.invalid", 401, "synthetic error", {}, io.BytesIO(b"sensitive")
            )
            client = ChatCompletionsClient(
                base_url="https://example.invalid/v1", api_key="synthetic-key", model="mock"
            )
            with self.assertRaises(JudgeError) as failure:
                client.complete(system="system", user="user")
        self.assertEqual(str(failure.exception), "裁判网关返回 HTTP 401")
