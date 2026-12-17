# -*- coding: utf-8 -*-
"""103983：D5 执行入口固定 seed/温度常量核正单测。

需求 103983：统一已验证 D5 配置 GLM-5.3 / temperature 0.2 / seed 20261029 / low /
max_tokens 8192 / SDK 重试 0——执行入口必须采用固定 seed（不再按任务 id CRC32 派生）。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate import qad5_gen  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad5_gen import D5GenTaskSpec  # noqa: E402


def _spec(task_id: str = "D5-TEST-P001") -> D5GenTaskSpec:
    return D5GenTaskSpec(
        task_id=task_id, doc_id="PUBBJ-test0001",
        question_intent="汇总问答任务——主体：《测试文件》（发文主体：北京市测试局）。"
                        "维度：「条件」「流程」；条件与例外仅限快照。",
        context_chunks=[{"chunk_id": "PUBBJ-test0001#c1",
                         "text": "北京市测试局负责组织实施全市测试管理工作。\n\n"
                                 "申请单位应当具备独立法人资格，于每年 3 月 31 日前提交申请材料。"}],
        reference_facts=[
            {"group": "北京市测试局", "facet": "职责",
             "fact": "北京市测试局负责组织实施全市测试管理工作。",
             "evidence_span": "北京市测试局负责组织实施全市测试管理工作。"},
            {"group": "申请单位", "facet": "条件",
             "fact": "申请单位应当具备独立法人资格，于每年 3 月 31 日前提交申请材料。",
             "evidence_span": "申请单位应当具备独立法人资格，于每年 3 月 31 日前提交申请材料。"},
        ],
        batch_id="D5RTEST", run_id="run-d5-test-P001",
    )


class FixedSeedConstants103983(unittest.TestCase):
    def test_constants_bound(self):
        self.assertEqual(qad5_gen.QAD5_GEN_SEED, 20261029)
        self.assertEqual(qad5_gen.QAD5_GEN_TEMPERATURE, 0.2)
        self.assertEqual(qad5_gen.QAD5_GEN_MODEL_PROPOSED, "GLM-5.3")

    def test_no_crc32_derivation_remains(self):
        src = (REPO / "src/openkb_eval/datasets/builder/s2_generate/qad5_gen.py").read_text(
            encoding="utf-8")
        self.assertNotIn("crc32", src.replace("不再按任务 id CRC32 派生", "")
                          .replace("历史 crc32(task_id) 口径", ""))
        self.assertNotIn("import zlib", src)

    def test_run_d5_gen_sends_fixed_seed(self):
        sent: list[dict] = []

        class _Probe:
            def complete(self, prompt, *, model, temperature, seed):
                sent.append({"model": model, "temperature": temperature, "seed": seed})
                return ('{"status": "generated", "question": "测试问题？", '
                        '"paraphrases": ["改写一", "改写二"], "gold_answer": "依据快照的汇总回答。", '
                        '"key_facts": [{"fact": "北京市测试局负责组织实施全市测试管理工作。", '
                        '"evidence_span": "北京市测试局负责组织实施全市测试管理工作。"}], '
                        '"difficulty": "medium"}')

            last_call_report = {"model_configured": "GLM-5.3", "model_reported": "glm-5.3",
                                "usage": {"total_tokens": 123}}

        import tempfile
        specs = [_spec("D5-TEST-P001"), _spec("D5-TEST-P002")]
        # est_verify 同口径预填（冻结 est=实际渲染复算）
        import math
        for s in specs:
            s.est_input_tokens = math.ceil(len(qad5_gen._render_prompt_for_est(s)) / 2.2)
        with tempfile.TemporaryDirectory() as td:
            out = qad5_gen.run_d5_gen(
                specs,
                provider=_Probe(), model="GLM-5.3",
                output_root=Path(td) / "runs", data_root=Path(td),
                chars_per_token=2.2, pre_call_cap=10_000_000)
        self.assertEqual(len(sent), 2)
        for call in sent:
            self.assertEqual(call["seed"], 20261029)      # 固定 seed（两任务同值）
            self.assertEqual(call["temperature"], 0.2)
        # 两任务不再因 task_id 不同而得到不同 seed
        self.assertEqual(sent[0]["seed"], sent[1]["seed"])
        self.assertEqual(out["usage_total"], 246)


if __name__ == "__main__":
    unittest.main()
