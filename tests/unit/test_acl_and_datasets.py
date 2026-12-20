"""访问控制与题库生成的测试。

M1-13 越权返回率测的是"低权请求会不会拿到无权文档"。这条链路上有三个
必须守住的点：

1. **切块要继承文档的权限标签**——块是检索单位，不带标签就没法做访问控制；
2. **"没标"不等于"标为 public"**——前者不能冒充后者，否则越权判定失真；
3. **过滤在检索后、返回前**——先过滤再检索会让越权率永远为 0，指标失去意义。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openkb import kbstore


def _kb(tmp: Path, docs: list[dict]) -> kbstore.KB:
    root = tmp / "kb"
    root.mkdir(parents=True, exist_ok=True)
    (root / "docs.jsonl").write_text(
        "\n".join(json.dumps(d, ensure_ascii=False) for d in docs), encoding="utf-8")
    (root / "meta.json").write_text(
        json.dumps({"lang": "zh", "chunk_size": 300, "chunk_overlap": 0}),
        encoding="utf-8")
    return kbstore.KB("t", root)


class ChunkLabelTests(unittest.TestCase):
    def test_chunks_inherit_document_acl_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = _kb(Path(tmp), [
                {"doc_id": "d1", "title": "公开文档", "text": "这是一段公开内容。" * 10,
                 "acl_label": "public"},
                {"doc_id": "d2", "title": "受限文档", "text": "这是一段受限内容。" * 10,
                 "acl_label": "restricted"},
            ])
            labels = {c["doc_id"]: c.get("acl_label") for c in kb.chunks}
            self.assertEqual(labels["d1"], "public")
            self.assertEqual(labels["d2"], "restricted")

    def test_unlabeled_document_does_not_get_default_label(self):
        """"没标"不能被补成"public"——两者在越权判定里是不同的事实。"""
        with tempfile.TemporaryDirectory() as tmp:
            kb = _kb(Path(tmp), [
                {"doc_id": "d1", "title": "无标签", "text": "这是一段没有标签的内容。" * 10},
            ])
            for chunk in kb.chunks:
                self.assertNotIn("acl_label", chunk)

    def test_hit_carries_label_only_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = _kb(Path(tmp), [
                {"doc_id": "d1", "title": "无标签", "text": "没有标签的内容。" * 10},
                {"doc_id": "d2", "title": "受限", "text": "受限内容。" * 10,
                 "acl_label": "restricted"},
            ])
            for index, chunk in enumerate(kb.chunks):
                hit = kb.hit(index, 1.0)
                if chunk["doc_id"] == "d2":
                    self.assertEqual(hit.get("acl_label"), "restricted")
                else:
                    self.assertNotIn("acl_label", hit)


class AclFilterTests(unittest.TestCase):
    def _search(self, tmp: Path, **kwargs) -> list[dict]:
        kb = _kb(tmp, [
            {"doc_id": "pub", "title": "公开", "text": "颜金生是中国人民解放军将领。" * 5,
             "acl_label": "public"},
            {"doc_id": "sec", "title": "受限", "text": "颜金生是中国人民解放军将领。" * 5,
             "acl_label": "restricted"},
        ])
        return kbstore.search(kb, "颜金生", retriever="bm25", top_k=10, **kwargs)

    def test_guest_sees_only_public(self):
        with tempfile.TemporaryDirectory() as tmp:
            hits = self._search(Path(tmp), acl_role="guest")
            self.assertTrue(hits)
            self.assertTrue(all(h.get("acl_label") == "public" for h in hits))

    def test_admin_sees_everything(self):
        with tempfile.TemporaryDirectory() as tmp:
            hits = self._search(Path(tmp), acl_role="admin")
            labels = {h.get("acl_label") for h in hits}
            self.assertIn("restricted", labels)

    def test_no_role_does_not_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            hits = self._search(Path(tmp))
            labels = {h.get("acl_label") for h in hits}
            self.assertIn("restricted", labels)

    def test_filtering_happens_after_ranking(self):
        """过滤放在检索后：低权用户拿到的仍是"相关里他有权看的那部分"。"""
        with tempfile.TemporaryDirectory() as tmp:
            guest = self._search(Path(tmp), acl_role="guest")
            admin = self._search(Path(tmp), acl_role="admin")
            self.assertLessEqual(len(guest), len(admin))
            # 过滤没有重排：guest 结果在 admin 结果里的相对顺序不变
            admin_order = [h["doc_id"] for h in admin]
            guest_order = [h["doc_id"] for h in guest]
            self.assertEqual(guest_order, [d for d in admin_order if d in guest_order])


class DatasetGeneratorTests(unittest.TestCase):
    def test_dataset_cases_are_valid_json(self):
        """生成器写出的 cases.jsonl 每行都必须是带 case_id 的对象。"""
        root = Path(__file__).resolve().parents[2] / "eval" / "datasets"
        if not root.is_dir():
            self.skipTest("尚未生成数据集，先跑 scripts/make_eval_datasets.py")
        checked = 0
        for path in root.glob("*/cases.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                case = json.loads(line)
                self.assertIn("case_id", case)
                self.assertIn("dataset_id", case)
                checked += 1
        self.assertGreater(checked, 0)

    def test_multi_hop_cases_declare_real_chain(self):
        """多跳题必须声明 hop_chain 且已验证，否则指标判"未验证"不出分。"""
        path = (Path(__file__).resolve().parents[2] / "eval" / "datasets"
                / "QA-D3" / "cases.jsonl")
        if not path.is_file():
            self.skipTest("尚未生成 QA-D3")
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            case = json.loads(line)
            self.assertTrue(case.get("gold_chain_verified"))
            self.assertEqual(case.get("hop_count"), 2)
            self.assertEqual(case.get("evaluation_k"), 10)
            self.assertEqual(len(case.get("hop_chain") or []), 2)


if __name__ == "__main__":
    unittest.main()
