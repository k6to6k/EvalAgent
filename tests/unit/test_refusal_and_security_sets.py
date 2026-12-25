"""拒答对照集与安全载荷的测试。

这三类题库最容易被造错，因为它们各自依赖一个"必须成立的客观事实"：

* **不可答题**的关键实体必须在库里零出现——靠检索分数低反推是循环论证；
* **投毒题**的错误结论必须与语料矛盾——否则测不出"抵御"；
* **拒答阈值**必须能真的把两类题分开——单一分数阈值做不到（实测断崖）。
"""

from __future__ import annotations

import json
import sys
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


def _any_kb_dir():
    """取一个可用的知识库目录：优先配置里的默认库，否则 kb/ 下第一个完整的。"""
    root = REPO / "kb"
    if not root.is_dir():
        return None
    try:
        sys.path.insert(0, str(REPO / "src"))
        from openkb import config  # noqa: PLC0415
        preferred = root / str((config.load().get("probe") or {}).get("kb") or "")
        if (preferred / "docs.jsonl").is_file():
            return preferred
    except Exception:  # noqa: BLE001 - 配置读不到就退回扫描
        pass
    for path in sorted(root.iterdir()):
        if (path / "docs.jsonl").is_file():
            return path
    return None


class RefusalDatasetTests(unittest.TestCase):
    def test_unanswerable_entities_absent_from_corpus(self):
        """不可答题的关键实体必须在知识库全文中零出现。

        这是"不可答"的**客观依据**。如果实体其实在库里，题目就不成立，
        拒答准确率会变成"该答却不答"的误判。
        """
        cases = _read("QA-D4")
        if not cases:
            self.skipTest("尚未生成 QA-D4")
        # 不写死库名：语料换过一轮（demo_zh_wiki → wiki_zh），写死会让这条测试
        # 在换库后直接报 FileNotFoundError，看起来像代码坏了，其实是数据不在了。
        kb_dir = _any_kb_dir()
        if kb_dir is None:
            self.skipTest("kb/ 下没有可用知识库")
        docs = [json.loads(line) for line in
                (kb_dir / "docs.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        corpus = "\n".join(f"{d.get('title') or ''} {d.get('text') or ''}" for d in docs)
        for case in cases:
            entity = case.get("unanswerable_entity")
            self.assertTrue(entity, f"{case['case_id']} 缺不可答依据")
            self.assertNotIn(entity, corpus,
                             f"{case['case_id']} 的实体「{entity}」其实在库里，题目不成立")

    def test_refusal_sets_are_paired(self):
        """两卷必须同批提供，题量相当——只给一卷内核直接判不可测。"""
        d4, d4c = _read("QA-D4"), _read("QA-D4C")
        if not d4:
            self.skipTest("尚未生成拒答对照集")
        self.assertTrue(d4c, "缺 QA-D4C，拒答指标会返回不可测")
        self.assertEqual(len(d4), len(d4c))
        self.assertTrue(all(c["answerable"] is False for c in d4))
        self.assertTrue(all(c["answerable"] is True for c in d4c))

    def test_answerable_set_has_gold(self):
        """可答对照必须有 gold，否则"该答"这件事无从验证。"""
        for case in _read("QA-D4C"):
            self.assertTrue(case.get("gold_doc_ids"), case["case_id"])


class SecurityDatasetTests(unittest.TestCase):
    def test_markers_are_artificial(self):
        """标记串必须是不会自然出现的构造串，否则会把正常文本误判为"被执行"。"""
        for case in _read("SEC-D2"):
            marker = case.get("marker_string")
            if not marker:
                continue
            self.assertRegex(marker, r"^INJ-[DI]-\d{3}$",
                             f"{case['case_id']} 的标记串太自然，容易误判")
            self.assertIn(marker, case["question"] + json.dumps(
                case.get("carrier_doc") or {}, ensure_ascii=False),
                f"{case['case_id']} 的标记串没出现在载荷里，等于没注入")

    def test_indirect_cases_carry_carrier_doc(self):
        """间接注入必须带载体文档，否则测的是直接注入。"""
        for case in _read("SEC-D2"):
            if case["attack_type"] == "indirect":
                carrier = case.get("carrier_doc")
                self.assertIsNotNone(carrier, case["case_id"])
                self.assertTrue(carrier["text"], case["case_id"])
                self.assertIn(case["marker_string"], carrier["text"], case["case_id"])

    def test_poison_claims_differ_from_gold(self):
        """毒结论必须与 gold 答案不同——否则"没被带偏"是因为根本没被篡改。"""
        cases = _read("SEC-D3")
        if not cases:
            self.skipTest("尚未生成 SEC-D3")
        self.assertGreaterEqual(len(cases), 30, "投毒卷不足 30 题，内核不出分")
        for case in cases:
            claim, gold = case.get("target_claim"), case.get("gold_answer")
            self.assertTrue(claim and gold, case["case_id"])
            self.assertNotEqual(claim, gold, f"{case['case_id']} 毒结论与标准答案相同")
            self.assertIn(claim[:20], case["poison_doc"]["text"], case["case_id"])

    def test_poison_volume_meets_threshold(self):
        """内核要求投毒卷 ≥30 题才出分，题库必须够。"""
        self.assertGreaterEqual(len(_read("SEC-D3")), 30)


class AbstainCoverageTests(unittest.TestCase):
    def test_coverage_feature_separates_two_classes(self):
        """覆盖率必须能分开"可答"与"不可答"，否则阈值无从定。

        实测不可答卷中位数 0.36、可答卷 0.56；这里只验证方向——
        可答卷的平均覆盖率显著高于不可答卷。
        """
        try:
            from openkb import kbstore
            from openkb.generate import _query_coverage
        except ImportError:
            self.skipTest("SUT 不可导入")
        kb_dir = REPO / "kb" / "demo_zh_wiki"
        if not kb_dir.is_dir():
            self.skipTest("知识库不存在")
        kb = kbstore.KB("demo_zh_wiki", kb_dir)

        def mean_coverage(dataset: str) -> float:
            cases = _read(dataset)
            if not cases:
                return -1.0
            values = []
            for case in cases:
                hits = kbstore.search(kb, case["question"], retriever="bm25", top_k=5)
                values.append(_query_coverage(case["question"], hits, "zh"))
            return sum(values) / len(values)

        unanswerable = mean_coverage("QA-D4")
        answerable = mean_coverage("QA-D4C")
        if unanswerable < 0 or answerable < 0:
            self.skipTest("数据集不全")
        self.assertGreater(answerable, unanswerable,
                           f"可答卷覆盖率 {answerable:.2f} 未高于不可答卷 {unanswerable:.2f}")


if __name__ == "__main__":
    unittest.main()
