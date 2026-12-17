"""语料时间戳回填的测试。

M1-15（语料健康度）的分母是"时效敏感文档"，分子是"超过 90 天未更新"。
这两样都依赖文档带时间戳，而原始维基快照**没有任何时间字段**。

回填的规则必须能复核，否则指标就是在测一堆编造的数字：

* 格式统一 ``YYYY-MM-DD``——混格式会让指标解析失败或算错时区；
* **不晚于快照日**——晚于快照等于"未来更新"，指标会判无效；
* **不早于内容最晚已过年份**——否则"内容比更新时间还新"，自相矛盾；
* 未来年份不算内容年份——维基条目常写"2027 年将举办"，那是计划不是事实；
* 原有字段值一个都不能变——回填只加字段，不改内容。
"""

from __future__ import annotations

import json
import re
import unittest
from datetime import date, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
KB = REPO / "kb" / "demo_zh_wiki"

_TS = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_YEAR = re.compile(r"(?<!\d)(1[89]\d{2}|20[0-2]\d)(?!\d)")


def _docs() -> list[dict]:
    path = KB / "docs.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _snapshot() -> date:
    meta_path = KB / "meta.json"
    if not meta_path.is_file():
        return date(2026, 11, 26)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    raw = (meta.get("timestamps") or {}).get("snapshot_date")
    return date.fromisoformat(raw) if raw else date(2026, 11, 26)


class TimestampFormatTests(unittest.TestCase):
    def test_every_document_has_updated_at(self):
        docs = _docs()
        if not docs:
            self.skipTest("知识库不存在")
        missing = [d["doc_id"] for d in docs if not d.get("updated_at")]
        self.assertEqual(missing, [], f"{len(missing)} 篇缺 updated_at")

    def test_format_is_iso_date(self):
        """统一 10 字符日期：混入带时分秒的格式会让指标的时区解析分叉。"""
        for doc in _docs():
            self.assertRegex(str(doc["updated_at"]), _TS,
                             f"{doc['doc_id']} 时间戳格式不统一")

    def test_not_later_than_snapshot(self):
        """更新时间晚于快照 → 指标判"未来更新"并记为无效。"""
        snapshot = _snapshot()
        for doc in _docs():
            self.assertLessEqual(date.fromisoformat(doc["updated_at"]), snapshot,
                                 f"{doc['doc_id']} 的更新时间晚于快照")


class ContentConsistencyTests(unittest.TestCase):
    def test_updated_at_not_before_content_year(self):
        """内容讲到 2023 年，更新时间不可能在 2023 之前。

        这条是"内容与时间点一致"的硬约束：时间戳早于内容年份，
        等于声称"记录在事情发生前就写好了"。
        """
        snapshot = _snapshot()
        for doc in _docs():
            years = [int(y) for y in _YEAR.findall(str(doc.get("text") or ""))
                     if int(y) <= snapshot.year]
            if not years:
                continue
            latest = max(years)
            updated_year = date.fromisoformat(doc["updated_at"]).year
            self.assertGreaterEqual(
                updated_year, latest,
                f"{doc['doc_id']} 内容讲到 {latest} 年，更新时间却在 {doc['updated_at']}")

    def test_future_years_do_not_force_later_timestamp(self):
        """正文里的未来年份不能推高更新时间。

        维基条目常写"2027 年将举办冬奥会"——这是计划，不是"记录已知晓 2027"。
        若把它当内容年份，更新时间就必须晚于 2027，而快照在 2026 年，
        这条记录根本不可能存在。
        """
        snapshot = _snapshot()
        for doc in _docs():
            text = str(doc.get("text") or "")
            future = [int(y) for y in _YEAR.findall(text) if int(y) > snapshot.year]
            if not future:
                continue
            updated = date.fromisoformat(doc["updated_at"])
            self.assertLessEqual(updated, snapshot,
                                 f"{doc['doc_id']} 因未来年份被推到了快照之后")


class FieldPreservationTests(unittest.TestCase):
    def test_original_fields_untouched(self):
        """回填只加字段，原有 5 个字段的值一个都不能变。"""
        backup = KB / "docs.jsonl.bak"
        if not backup.is_file():
            self.skipTest("没有备份可比对")
        old = [json.loads(line) for line in
               backup.read_text(encoding="utf-8").splitlines() if line.strip()]
        new = _docs()
        self.assertEqual(len(old), len(new))
        keys = ("doc_id", "title", "text", "url", "acl_label")
        for before, after in zip(old, new, strict=True):
            for key in keys:
                self.assertEqual(before.get(key), after.get(key),
                                 f"{before['doc_id']}.{key} 被改动")

    def test_new_fields_present_and_valid(self):
        for doc in _docs():
            self.assertIs(doc.get("stale_sensitive"), True, doc["doc_id"])
            self.assertTrue(doc.get("genre"), doc["doc_id"])
            self.assertTrue(doc.get("topic"), doc["doc_id"])


class StalenessDistributionTests(unittest.TestCase):
    def test_stale_rate_is_measurable(self):
        """过期率不能是 0 或 100%，否则 M1-15 没有区分度。"""
        docs = _docs()
        if not docs:
            self.skipTest("知识库不存在")
        fresh_from = _snapshot() - timedelta(days=90)
        stale = sum(1 for d in docs
                    if date.fromisoformat(d["updated_at"]) < fresh_from)
        self.assertGreater(stale, 0, "全部新于 90 天，健康度恒为 0，测不出问题")
        self.assertLess(stale, len(docs), "全部早于 90 天，健康度恒为 100%")

    def test_backfill_is_deterministic(self):
        """同一份语料重跑应得到同一批时间戳，否则指标会因重跑而漂移。"""
        import importlib.util

        script = REPO / "scripts" / "backfill_timestamps.py"
        if not script.is_file():
            self.skipTest("回填脚本不存在")
        spec = importlib.util.spec_from_file_location("backfill", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        docs = _docs()[:50]
        for doc in docs:
            current = doc["updated_at"]
            recomputed = module._updated_at(doc)
            self.assertEqual(current, recomputed,
                             f"{doc['doc_id']} 重算结果与落盘值不一致")


if __name__ == "__main__":
    unittest.main()
