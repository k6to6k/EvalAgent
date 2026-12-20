"""裁判层的移植测试。

裁判是**依赖 LLM 的指标**的唯一入口，因此这层的测试重点不是"能不能调通
模型"，而是三道闸：

1. **T0 禁止评测侧生成式模型依赖**——预算未开时请求根本发不出去；
2. **裁判不能改动判分材料**——材料摘要变了就拒绝；
3. **裁判输出必须结构完整**——标签、数量、引用都要校验。
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from openkb_eval.judge.budget import (
    ModelBudgetError,
    model_budget,
    require_model_budget,
)
from openkb_eval.judge.client import ChatCompletionsClient, JudgeError


class BudgetTests(unittest.TestCase):
    def test_t0_blocks_model_requests_before_they_are_sent(self):
        """预算关闭时，require_model_budget 立即拒绝——请求尚未发出。"""
        with model_budget(False):
            with self.assertRaises(ModelBudgetError):
                require_model_budget()

    def test_budget_allowed_by_default(self):
        require_model_budget()

    def test_nested_budget_cannot_re_enable(self):
        """内层不能把外层关掉的预算打开。"""
        with model_budget(False):
            with model_budget(True):
                with self.assertRaises(ModelBudgetError):
                    require_model_budget()


class ClientGuardTests(unittest.TestCase):
    def test_base_url_must_be_https_without_credentials(self):
        """裁判基址须为无凭证、无查询参数、无片段的 HTTPS URL。"""
        for bad in ("http://example.com/v1", "https://u:p@example.com/v1",
                    "https://example.com/v1?x=1", "https://example.com/v1#frag"):
            with self.assertRaises(JudgeError):
                ChatCompletionsClient(base_url=bad, api_key="k", model="m")

    def test_empty_key_or_model_rejected(self):
        with self.assertRaises(JudgeError):
            ChatCompletionsClient(base_url="https://example.com/v1", api_key="", model="m")
        with self.assertRaises(JudgeError):
            ChatCompletionsClient(base_url="https://example.com/v1", api_key="k", model=" ")

    def test_timeout_out_of_range_rejected(self):
        with self.assertRaises(JudgeError):
            ChatCompletionsClient(base_url="https://example.com/v1", api_key="k",
                                  model="m", timeout_seconds=0)
        with self.assertRaises(JudgeError):
            ChatCompletionsClient(base_url="https://example.com/v1", api_key="k",
                                  model="m", timeout_seconds=999)

    def test_error_message_does_not_leak_key_or_material(self):
        """裁判失败的消息不得包含凭证、题目或远端响应正文。"""
        client = ChatCompletionsClient(base_url="https://example.invalid/v1",
                                       api_key="SECRET" + "_KEY", model="m")
        with patch.object(client._opener, "open", side_effect=OSError("boom")):
            with self.assertRaises(JudgeError) as ctx:
                client.complete(system="s", user="u")
        self.assertNotIn("SECRET_KEY", str(ctx.exception))
        self.assertNotIn("u", str(ctx.exception))


class AnswerCorrectnessJudgeTests(unittest.TestCase):
    def _sample(self, facts=("事实A", "事实B")):
        from openkb_eval.metrics.answer_inputs import AnswerSample
        from openkb_eval.probes.strict.types import QueryResult

        return AnswerSample(
            case_id="a1", dataset_id="QA-D5", track="PRIVATE", question="问题",
            response=QueryResult(answer="答案", citations=[], latency_ms=1,
                                 tokens_in=1, tokens_out=1),
            gold_answer="标准答案", key_facts=tuple(facts),
        )

    def _client(self, labels):
        client = ChatCompletionsClient(base_url="https://example.invalid/v1",
                                       api_key="K", model="test")
        decisions = [{"id": i, "label": label} for i, label in enumerate(labels)]
        body = json.dumps({"model": "mock", "choices": [
            {"message": {"content": json.dumps(decisions)}, "finish_reason": "stop"}]})
        import io
        patcher = patch.object(client._opener, "open",
                               side_effect=lambda request, timeout: io.BytesIO(body.encode()))
        return client, patcher

    def test_judge_returns_one_label_per_fact(self):
        from openkb_eval.judge.answer_correctness import AnswerCorrectnessJudge

        client, patcher = self._client(["covered", "contradicted"])
        with patcher:
            result = AnswerCorrectnessJudge(client)(self._sample())
        self.assertEqual(len(result), 2)
        self.assertEqual(result["事实A"].label, "covered")
        self.assertEqual(result["事实B"].label, "contradicted")

    def test_wrong_count_degrades_to_untouched(self):
        """判定条数不符时**逐题降级**为 untouched，不整项抛错。

        [2026-12-13] 执行器对整批是严格的：一道题输出不合约会把整项判 failed，
        连累同批其它正常题。所以裁判层改为"重试一次，仍不合约就这一题按未覆盖记账"，
        降级判定与正常判定共用同一版本标识（否则判分层报"混用判据"），
        降级事实体现在所有要点都 untouched。这里同步断言新行为。
        """
        from openkb_eval.judge.answer_correctness import AnswerCorrectnessJudge

        client, patcher = self._client(["covered"])  # 只有 1 条，要 2 条
        with patcher:
            judgements = AnswerCorrectnessJudge(client)(self._sample())
        self.assertEqual(len(judgements), 2)
        self.assertTrue(all(j.label == "untouched" for j in judgements.values()))
        self.assertTrue(all(j.prompt_version == "answer-correctness-v1"
                            for j in judgements.values()))

    def test_invalid_label_is_rejected(self):
        from openkb_eval.judge.answer_correctness import AnswerCorrectnessJudge

        client, patcher = self._client(["covered", "not_a_label"])
        with patcher:
            with self.assertRaises(JudgeError):
                AnswerCorrectnessJudge(client)(self._sample())

    def test_judgement_binds_material_digest(self):
        """判定必须绑定本题材料摘要，防止复用过期判定。"""
        from openkb_eval.judge.answer_correctness import AnswerCorrectnessJudge

        client, patcher = self._client(["covered", "covered"])
        with patcher:
            result = AnswerCorrectnessJudge(client)(self._sample())
        from openkb_eval.metrics.answer_inputs import answer_material
        sample = self._sample()
        self.assertEqual(result["事实A"].material_digest, answer_material(sample))


class FaithfulnessJudgeTests(unittest.TestCase):
    """本地 7B 裁判对 supported/cited 主张可能给不出位置，指标按标签照常计数。"""

    def _sample(self):
        from openkb_eval.metrics.answer_inputs import AnswerSample
        from openkb_eval.probes.types import QueryResult

        return AnswerSample(
            case_id="a1", dataset_id="QA-D5", track="PRIVATE", question="问题",
            response=QueryResult(answer="答案主张"),
            context_snapshot="本次生成实际使用的上下文", context_verified=True,
        )

    def test_null_evidence_span_is_accepted_and_counted(self):
        from openkb_eval.judge.material_judges import MaterialJudges
        from openkb_eval.metrics.qa import compute_faithfulness

        class FakeClient:
            def complete(self, *, system, user):
                return (json.dumps({"complete": True, "claims": [{
                    "id": "c1", "text": "答案主张", "label": "supported",
                    "start": None, "end": None, "cited": True,
                }]}, ensure_ascii=False), "mock-model")

        judged = MaterialJudges(FakeClient()).answer("faithfulness", self._sample())
        self.assertEqual(len(judged.claims), 1)
        self.assertIsNone(judged.claims[0].evidence_span)
        result = compute_faithfulness([judged])
        self.assertEqual(result["faithfulness"].value, 1.0)
        self.assertEqual(result["citation_coverage"].value, 1.0)

    def test_partial_span_degrades_to_unlocated(self):
        """半截位置按"未定位"处理，不再让整项忠实度失败。"""
        from openkb_eval.judge.material_judges import MaterialJudges

        class FakeClient:
            def complete(self, *, system, user):
                return (json.dumps({"complete": True, "claims": [{
                    "id": "c1", "text": "答案主张", "label": "supported",
                    "start": 0, "end": None, "cited": False,
                }]}, ensure_ascii=False), "mock-model")

        judged = MaterialJudges(FakeClient()).answer("faithfulness", self._sample())
        self.assertIsNone(judged.claims[0].evidence_span)


if __name__ == "__main__":
    unittest.main()
