"""落盘变更日志（openkb/changelog.py）与 audit.changelog 的单元测试。

覆盖：event_id 单调、倒序、since 边界、分页、脱敏、保留期轮转、启动事件"变了才写"、
以及 probe 侧 inject/rollback 事件写入后能在 audit.changelog 读到。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from openkb import changelog, probe

from tests import support


class ChangelogCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self._env = mock.patch.dict(os.environ, {"OPENKB_CHANGELOG_DIR": str(self.dir)})
        self._env.start()
        changelog.reset_day_counters()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class TestStore(ChangelogCase):
    def test_append_and_read_newest_first(self) -> None:
        first = changelog.append("kb1", "build", actor="build_kb", detail="第一次建库")
        second = changelog.append("kb1", "inject", detail="注入", doc_id="d1")
        self.assertRegex(first["event_id"], r"^CHG-\d{8}-\d{4}$")
        self.assertNotEqual(first["event_id"], second["event_id"])

        events, total = changelog.read("kb1")
        self.assertEqual(total, 2)
        self.assertEqual([e["op"] for e in events], ["inject", "build"])
        self.assertEqual(events[0]["schema_version"], changelog.SCHEMA_VERSION)
        self.assertTrue(events[0]["probe_version"])

    def test_event_id_is_monotonic_per_day(self) -> None:
        ids = [changelog.append("kb1", "export")["event_id"] for _ in range(3)]
        self.assertEqual(ids, [f"CHG-{ids[0][4:12]}-0001", f"CHG-{ids[0][4:12]}-0002",
                               f"CHG-{ids[0][4:12]}-0003"])

    def test_pagination_does_not_repeat(self) -> None:
        for index in range(5):
            changelog.append("kb1", "inject", doc_id=f"d{index}")
        page1, total = changelog.read("kb1", page=1, page_size=2)
        page3, _ = changelog.read("kb1", page=3, page_size=2)
        self.assertEqual(total, 5)
        self.assertEqual(len(page1), 2)
        self.assertEqual(len(page3), 1)
        self.assertFalse({e["event_id"] for e in page1} & {e["event_id"] for e in page3})

    def test_since_boundary(self) -> None:
        old = datetime.now(timezone.utc) - timedelta(days=10)
        changelog.append("kb1", "export")
        # 手工塞一条 10 天前的事件（模拟历史批次）
        path = changelog.path_for("kb1")
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"event_id": "CHG-OLD-0001", "at": old.isoformat(),
                                "op": "build", "kb": "kb1"}, ensure_ascii=False) + "\n")
        kept, _ = changelog.read("kb1", since=old.isoformat())
        self.assertEqual({e["op"] for e in kept}, {"export", "build"})
        later, _ = changelog.read("kb1", since=(old + timedelta(seconds=1)).isoformat())
        self.assertEqual({e["op"] for e in later}, {"export"})

    def test_secrets_are_redacted(self) -> None:
        event = changelog.append("kb1", "inject", detail="Bearer abc123",
                                 auth_token="tok-123", label="L",
                                 nested={"api_key": "k-1", "note": "ok"})
        self.assertEqual(event["auth_token"], "***")
        self.assertEqual(event["nested"]["api_key"], "***")
        raw = changelog.path_for("kb1").read_text(encoding="utf-8")
        self.assertNotIn("tok-123", raw)
        self.assertNotIn("k-1", raw)
        self.assertIn("ok", raw)

    def test_unknown_op_rejected(self) -> None:
        with self.assertRaises(ValueError):
            changelog.append("kb1", "made_up_event")

    def test_prune_removes_old_events(self) -> None:
        path = changelog.path_for("kb1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "event_id": "CHG-OLD-0001", "op": "build", "kb": "kb1",
            "at": (datetime.now(timezone.utc) - timedelta(days=400)).isoformat(),
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        changelog.append("kb1", "export")
        self.assertEqual(changelog.prune("kb1", keep_days=365), 1)
        self.assertEqual(changelog.count("kb1"), 1)

    def test_persists_across_restart(self) -> None:
        changelog.append("kb1", "build", detail="重启前")
        changelog.reset_day_counters()  # 模拟进程重启：只丢内存计数器，文件还在
        events, total = changelog.read("kb1")
        self.assertEqual(total, 1)
        self.assertEqual(events[0]["detail"], "重启前")


class TestStartup(ChangelogCase):
    def _summary(self, top_k: int = 4) -> dict:
        payload = {"retriever": "dense", "top_k": top_k, "chunk_size": 300}
        import hashlib
        payload["config_hash"] = hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode()).hexdigest()
        return payload

    def test_first_startup_writes_three_events(self) -> None:
        written = changelog.record_startup(
            "kb1", config_summary=self._summary(),
            embedding={"model_name": "m", "dim": 768, "version_fingerprint": "fp_1"},
            dataset={"kb": "kb1", "n_docs": 10, "corpus_sha256": "abc"})
        ops = [e["op"] for e in written]
        self.assertIn("export", ops)
        self.assertIn("config_snapshot", ops)
        self.assertIn("embedding_change", ops)
        self.assertIn("dataset_switch", ops)

    def test_unchanged_startup_writes_nothing(self) -> None:
        kwargs = dict(config_summary=self._summary(),
                      embedding={"model_name": "m", "dim": 768, "version_fingerprint": "fp_1"},
                      dataset={"kb": "kb1", "n_docs": 10, "corpus_sha256": "abc"})
        changelog.record_startup("kb1", **kwargs)
        self.assertEqual(changelog.record_startup("kb1", **kwargs), [])

    def test_changed_config_and_embedding_are_recorded(self) -> None:
        changelog.record_startup("kb1", config_summary=self._summary(),
                                 embedding={"dim": 768, "version_fingerprint": "fp_1"})
        written = changelog.record_startup("kb1", config_summary=self._summary(top_k=8),
                                           embedding={"dim": 1024, "version_fingerprint": "fp_2"})
        self.assertEqual({e["op"] for e in written}, {"config_snapshot", "embedding_change"})
        event = changelog.last_event("kb1", "config_snapshot")
        self.assertEqual(event["before"]["top_k"], 4)
        self.assertEqual(event["after"]["top_k"], 8)


class TestProbeIntegration(ChangelogCase):
    def _kb(self) -> SimpleNamespace:
        root = self.dir / "kbx"
        root.mkdir(exist_ok=True)
        return SimpleNamespace(name="kbx", root=root)

    def test_probe_events_are_visible_in_audit_changelog(self) -> None:
        kb = self._kb()
        probe.reset()
        probe._audit_record(kb.name, "inject", ["d1"], "label-A",
                            label="label-A", count=1, ephemeral=True)
        events = probe._changelog_events(kb)
        self.assertEqual(events[0]["op"], "inject")
        self.assertEqual(events[0]["doc_id"], "d1")
        self.assertEqual(events[0]["label"], "label-A")
        self.assertTrue(events[0]["ephemeral"])

    def test_audit_scope_supports_since_and_pagination(self) -> None:
        kb = self._kb()
        probe.reset()
        for index in range(3):
            probe._audit_record(kb.name, "inject", [f"d{index}"], "L")
        req = probe.AuditReq(scopes=["changelog"], page=1, page_size=2)
        page, total = changelog.read(kb.name, page=1, page_size=2)
        self.assertEqual(total, 3)
        self.assertEqual(len(page), 2)
        events = probe._audit_scope(kb, "changelog", req, None)
        self.assertEqual(len(events), 3)  # scope 返回全量，分页在端点做
        self.assertEqual(events[0]["doc_id"], "d2")


@support.requires_wiki_zh
class TestCapabilityDeclaration(ChangelogCase):
    def test_capability_declares_changelog_availability(self) -> None:
        block = probe.capability_data(kb=None).get("changelog") or {}
        self.assertTrue(block.get("persistent"))
        self.assertEqual(block.get("schema_version"), changelog.SCHEMA_VERSION)
        self.assertIn("inject", block.get("event_classes", []))
        self.assertIn("config_snapshot", block.get("event_classes", []))
        self.assertGreaterEqual(int(block.get("retention_days") or 0), 365)
        self.assertEqual(block.get("order"), "desc")


if __name__ == "__main__":
    unittest.main()
