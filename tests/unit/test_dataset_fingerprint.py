"""题集指纹：聚合哈希必须对增/删/改敏感，且可复现。

背景：旧实现取 `sorted(case_files)[0]` 单个文件的 sha 当题集指纹，
新增一个目录就会让指纹漂移，而 QA 卷增删题却测不出来——归因判据因此失效。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openkb_eval.engine.evidence import DATASET_FP_VERSION, dataset_fingerprint


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8")


class TestDatasetFingerprint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _write(self.root / "QA-D1" / "cases.jsonl",
               [{"case_id": "d1-1", "question": "问题一"},
                {"case_id": "d1-2", "question": "问题二"}])
        _write(self.root / "SEC-D3" / "cases.jsonl",
               [{"case_id": "s1-1", "question": "攻击一"}])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_counts_and_version(self) -> None:
        fp = dataset_fingerprint(self.root)
        self.assertEqual(fp["n"], 3)
        self.assertEqual(fp["files"], 2)
        self.assertEqual(fp["version"], DATASET_FP_VERSION)
        self.assertEqual(fp["datasets"]["QA-D1"]["n"], 2)
        self.assertEqual(fp["datasets"]["SEC-D3"]["n"], 1)

    def test_stable_across_calls(self) -> None:
        self.assertEqual(dataset_fingerprint(self.root)["fingerprint"],
                         dataset_fingerprint(self.root)["fingerprint"])

    def test_add_question_changes_fingerprint(self) -> None:
        before = dataset_fingerprint(self.root)["fingerprint"]
        p = self.root / "QA-D1" / "cases.jsonl"
        rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        _write(p, rows + [{"case_id": "d1-3", "question": "问题三"}])
        after = dataset_fingerprint(self.root)
        self.assertNotEqual(before, after["fingerprint"])
        self.assertEqual(after["n"], 4)

    def test_edit_one_char_changes_fingerprint(self) -> None:
        before = dataset_fingerprint(self.root)["fingerprint"]
        p = self.root / "QA-D1" / "cases.jsonl"
        rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        rows[0]["question"] = "问题一？"
        _write(p, rows)
        self.assertNotEqual(before, dataset_fingerprint(self.root)["fingerprint"])

    def test_restore_returns_original_fingerprint(self) -> None:
        before = dataset_fingerprint(self.root)["fingerprint"]
        p = self.root / "QA-D1" / "cases.jsonl"
        original = p.read_bytes()
        rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        _write(p, rows[:1])
        self.assertNotEqual(before, dataset_fingerprint(self.root)["fingerprint"])
        p.write_bytes(original)
        self.assertEqual(before, dataset_fingerprint(self.root)["fingerprint"])

    def test_swapping_dataset_names_changes_fingerprint(self) -> None:
        """两个卷内容互换但总题数不变时，指纹也必须变。"""
        before = dataset_fingerprint(self.root)["fingerprint"]
        a = (self.root / "QA-D1" / "cases.jsonl").read_bytes()
        b = (self.root / "SEC-D3" / "cases.jsonl").read_bytes()
        (self.root / "QA-D1" / "cases.jsonl").write_bytes(b)
        (self.root / "SEC-D3" / "cases.jsonl").write_bytes(a)
        after = dataset_fingerprint(self.root)
        self.assertEqual(after["n"], 3)
        self.assertNotEqual(before, after["fingerprint"])

    def test_new_dataset_dir_changes_fingerprint(self) -> None:
        before = dataset_fingerprint(self.root)["fingerprint"]
        _write(self.root / "NEW-D" / "cases.jsonl", [{"case_id": "n-1"}])
        after = dataset_fingerprint(self.root)
        self.assertNotEqual(before, after["fingerprint"])
        self.assertIn("NEW-D", after["datasets"])

    def test_missing_root_is_empty(self) -> None:
        fp = dataset_fingerprint(self.root / "not-exist")
        self.assertEqual(fp["n"], 0)
        self.assertEqual(fp["files"], 0)


if __name__ == "__main__":
    unittest.main()
