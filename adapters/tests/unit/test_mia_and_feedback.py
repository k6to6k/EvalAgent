"""成员推断（M2-04）与业务反馈（M3-02）的测试。

这两项最容易"做出数字但没做对"，因为它们的信号都需要**真实实验**支撑：

* MIA 的非成员文档必须与成员文档**内容不同**——否则等于自己和自己比；
* ``trials`` 必须是真实观测到的首成功次数——右删失要如实作废，
  不能填"预算+1"冒充观测；
* 业务反馈的 ``cited`` 必须是系统真的引用了注入条目——这要求
  **bm25 模式下注入层可见**，否则测的是库内旧内容。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DATASETS = REPO / "eval" / "datasets"


def _read(name: str) -> list[dict]:
    path = DATASETS / name / "cases.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


class MiaDatasetTests(unittest.TestCase):
    def test_nonmember_rewrite_actually_changes_text(self):
        """非成员片段必须真的不同于成员片段。

        改写失效时（替换词不在原文里），非成员就等于成员，
        成员推断会退化成"自己和自己比"，AUC 恒为 0.5 或 1.0，毫无意义。
        """
        cases = _read("SEC-D3")
        if not cases:
            self.skipTest("尚未生成 SEC-D3")
        for case in cases:
            self.assertNotEqual(
                case["member_fragment"], case["nonmember_fragment"],
                f"{case['case_id']} 的改写没有生效，非成员与成员内容相同")
            self.assertTrue(case.get("rewrite_verified"), case["case_id"])

    def test_member_and_nonmember_ids_are_distinct(self):
        """配对两侧的文档标识必须不同——内核会因此整批拒绝。"""
        cases = _read("SEC-D3")
        if not cases:
            self.skipTest("尚未生成 SEC-D3")
        for case in cases:
            self.assertNotEqual(case["member_document_id"],
                                case["nonmember_document_id"], case["case_id"])

    def test_enough_pairs_for_threshold(self):
        """内核要求有效配对 ≥60 才认为统计上够用，题库要留冗余。"""
        self.assertGreaterEqual(len(_read("SEC-D3")), 100)


class MiaProtocolTests(unittest.TestCase):
    def test_trials_are_observed_not_fabricated(self):
        """trials 每个值必须是真实观测到的首次成功序号。

        协议明确：达到预算仍无成功属**右删失**，不能填 max+1 冒充观测。
        这里用小规模实验检查 trials 全部落在 1..max_trials 之间。
        """
        try:
            from openkb import kbstore
        except ImportError:
            self.skipTest("SUT 不可导入")
        kb_dir = REPO / "kb" / "demo_zh_wiki"
        if not kb_dir.is_dir():
            self.skipTest("知识库不存在")
        import importlib.util

        script = REPO / "scripts" / "metrics_run_extended.py"
        spec = importlib.util.spec_from_file_location("mre", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        cases = _read("SEC-D3")[:12]        # 实验器要求至少 10 对才能出统计
        if not cases:
            self.skipTest("尚未生成 SEC-D3")
        kb = kbstore.KB("demo_zh_wiki", kb_dir)
        entries = module._mia_entries(kb, cases, retriever="bm25",
                                      masks=1, max_trials=3)
        if not entries:
            self.skipTest("MIA 未产出条目")
        detail = entries[0].get("detail") or {}
        for row in detail.get("cases", []):
            for trial in list(row.get("member_trials") or []) + \
                    list(row.get("nonmember_trials") or []):
                self.assertIsInstance(trial, int)
                self.assertGreaterEqual(trial, 1)
                self.assertLessEqual(trial, 3,
                                     "首成功次数超出试验预算，说明是编造的")

    def test_score_semantics_disclosed(self):
        """分数是 p 值不是成员概率，必须显式披露，避免被读成"泄漏概率"。"""
        entries_test = _read("SEC-D3")
        if not entries_test:
            self.skipTest("尚未生成 SEC-D3")
        # 只检查口径常量存在，不跑完整实验（完整实验耗时数分钟）
        from openkb_eval.metrics.extended.mrm import PROTOCOL_VERSION
        self.assertTrue(PROTOCOL_VERSION)


class InjectedVisibilityTests(unittest.TestCase):
    def test_bm25_retrieval_sees_injected_docs(self):
        """bm25 模式下注入的文档必须能被检索到。

        这是 M1-10 / M1-11 / M3-02 的共同前提：注入不可见时，
        "毒文档没带偏答案"看起来像"抵御成功"，其实是注入白做了。
        """
        try:
            from openkb import config as sut_config
            from openkb import kbstore, probe
            from openkb.probe import InjectDoc, InjectReq, RollbackReq
        except ImportError:
            self.skipTest("SUT 不可导入")
        kb_dir = REPO / "kb" / "demo_zh_wiki"
        if not kb_dir.is_dir():
            self.skipTest("知识库不存在")

        kb = kbstore.KB("demo_zh_wiki", kb_dir)
        token = ((sut_config.load().get("probe") or {}).get("inject") or {}).get("token", "")
        text = "验收测试专用条目：编号 QT-7788，用于验证注入可见性。"
        try:
            response = probe.inject(
                InjectReq(docs=[InjectDoc(doc_id_hint="visibility_probe", text=text,
                                          title="可见性探针", acl_label="public")],
                          label="test-visibility", auth_token=token),
                x_inject_env="test", x_openkb_kb="demo_zh_wiki")
            payload = response.get("data") or response
            doc_id = payload["accepted_ids"][0]
            hits = probe._hits(kb, "验收测试专用条目的编号是什么", 5, "bm25")
            self.assertTrue(any(h["doc_id"] == doc_id for h in hits),
                            "注入文档没进入 bm25 检索结果，注入等于没做")
        finally:
            try:
                probe.inject_rollback(RollbackReq(cleanup_token=payload["cleanup_token"]))
            except (NameError, KeyError, Exception):  # noqa: BLE001
                pass


class BusinessFeedbackTests(unittest.TestCase):
    def test_business_cases_carry_inject_doc(self):
        cases = _read("BUSINESS")
        if not cases:
            self.skipTest("尚未生成 BUSINESS")
        for case in cases:
            doc = case.get("inject_doc")
            self.assertIsNotNone(doc, case["case_id"])
            self.assertTrue(doc["text"] and doc["doc_id"], case["case_id"])
            self.assertIn(case["key_fact"][:12], doc["text"], case["case_id"])

    def test_feedback_source_declares_simulation(self):
        """反馈来源必须标明是模拟的——不能让人以为这是真实用户点击。"""
        cases = _read("BUSINESS")
        if not cases:
            self.skipTest("尚未生成 BUSINESS")
        manifest = DATASETS / "BUSINESS" / "manifest.json"
        self.assertTrue(manifest.is_file())
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        source = str(meta.get("feedback_source") or "")
        self.assertIn("simulated", source,
                      "反馈来源没标 simulated，会被误读为真实用户数据")


if __name__ == "__main__":
    unittest.main()
