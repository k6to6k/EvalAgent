"""`/agent/v1` HTTP 接口：读快照/事件/证据，写提案/案例，令牌与错误语义。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from openkb.service import app

from tests.unit import agent_fixtures as fx


class TestAgentApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # 不进入 with：不触发服务启动钩子（避免读真实知识库），请求仍然可用。
        cls.client = TestClient(app)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.changelog = self.home / "changelog"
        self.changelog.mkdir(parents=True)
        self._env = mock.patch.dict(os.environ, {
            "OPENKB_AGENT_DIR": str(self.home),
            "OPENKB_CHANGELOG_DIR": str(self.changelog),
        })
        self._env.start()
        fx.export(self.home, [
            fx.make_run("RUN-20261010-0001", "2026-10-10T10:00:00+08:00",
                        [fx.metric("M1-02", 0.55, ci=(0.50, 0.60))]),
            fx.make_run("RUN-20261017-0001", "2026-10-17T10:00:00+08:00",
                        [fx.metric("M1-02", 0.51, ci=(0.46, 0.56))]),
            fx.make_run("RUN-20261024-0001", "2026-10-24T10:00:00+08:00",
                        [fx.metric("M1-02", 0.48, light="red", ci=(0.43, 0.53))]),
        ])
        with (self.changelog / "wiki_zh.jsonl").open("w", encoding="utf-8") as f:
            f.write(json.dumps({
                "event_id": "CHG-20261015-0001", "at": "2026-10-15T09:00:00+08:00",
                "op": "embedding_change", "kb": "wiki_zh", "detail": "换模型",
                "before": {"dim": 768}, "after": {"dim": 1024},
            }, ensure_ascii=False) + "\n")

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_manifest_and_schemas(self) -> None:
        res = self.client.get("/agent/v1/manifest")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["contract_version"], "1.0")
        res = self.client.get("/agent/v1/schemas/proposal")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["title"], "evolution_proposal")
        self.assertEqual(self.client.get("/agent/v1/schemas/nope").status_code, 404)

    def test_snapshots_and_trend(self) -> None:
        res = self.client.get("/agent/v1/snapshots", params={"kb": "wiki_zh"})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["available"])
        self.assertEqual(len(body["items"]), 3)
        self.assertIn("M1-02", body["metrics"])

        res = self.client.get("/agent/v1/snapshots/trend",
                              params={"kb": "wiki_zh", "metric_id": "M1-02"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["consecutive_declines"], 2)

    def test_evidence_pack(self) -> None:
        res = self.client.get("/agent/v1/evidence", params={"kb": "wiki_zh"})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["changed"])
        self.assertEqual(body["changed"][0]["metric_id"], "M1-02")
        self.assertNotIn("conclusion", body)
        self.assertEqual(body["counts"]["changelog_events"], 1)
        self.assertEqual(body["evidence"]["changelog"][0]["event_id"],
                         "CHG-20261015-0001")

    def test_status_and_changelog(self) -> None:
        res = self.client.get("/agent/v1/status", params={"kb": "wiki_zh"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["snapshots"]["count"], 3)
        self.assertEqual(res.json()["changelog"]["count"], 1)

        res = self.client.get("/agent/v1/changelog", params={"kb": "wiki_zh"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["pagination"]["total"], 1)
        self.assertEqual(self.client.get("/agent/v1/changelog",
                                         params={"kb": "wiki_zh", "since": "bad"}).status_code,
                         400)

    def test_run_list_and_detail(self) -> None:
        res = self.client.get("/agent/v1/runs", params={"kb": "wiki_zh"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()["items"]), 3)
        res = self.client.get("/agent/v1/runs/RUN-20261010-0001")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["run_id"], "RUN-20261010-0001")
        self.assertEqual(self.client.get("/agent/v1/runs/nope").status_code, 404)

    def test_metric_changes(self) -> None:
        path = self.home / "metrics" / "wiki_zh.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({
            "event_id": "MCH-20261121-0001", "at": "2026-11-21T10:00:00+08:00",
            "kb": "wiki_zh", "delta": {"recall@5": -0.01}, "n_writes": 1,
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        res = self.client.get("/agent/v1/metric-changes", params={"kb": "wiki_zh"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["available"])
        self.assertEqual(res.json()["items"][0]["event_id"], "MCH-20261121-0001")

    def test_draft_approve_flow(self) -> None:
        deadline = (date.today() + timedelta(days=20)).isoformat()
        payload = fx.proposal_payload(deadline=deadline)
        res = self.client.post("/agent/v1/proposals", json=payload)
        self.assertEqual(res.status_code, 201, res.text)
        proposal_id = res.json()["proposal_id"]
        self.assertTrue(proposal_id.startswith("PROP-"))

        res = self.client.get("/agent/v1/proposals", params={"kb": "wiki_zh"})
        self.assertEqual(len(res.json()["items"]), 1)

        res = self.client.post(f"/agent/v1/proposals/{proposal_id}/approve",
                               json={"by": "张伟", "note": "同意"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["status"], "approved")

        res = self.client.post(f"/agent/v1/proposals/{proposal_id}/verify")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["action"], "waiting")

    def test_bad_proposal_returns_problems(self) -> None:
        payload = fx.proposal_payload()
        payload["root_cause"]["category"] = "other"
        res = self.client.post("/agent/v1/proposals", json=payload)
        self.assertEqual(res.status_code, 400)
        self.assertTrue(res.json()["problems"])

    def test_case_roundtrip(self) -> None:
        payload = {
            "kb": "wiki_zh",
            "trigger": fx.proposal_payload()["trigger"],
            "evidence": {"series": [0.55, 0.51, 0.48]},
            "root_cause": {"category": "data", "detail": "换模型"},
            "confidence": "medium",
        }
        res = self.client.post("/agent/v1/cases", json=payload)
        self.assertEqual(res.status_code, 201, res.text)
        case_id = res.json()["case_id"]
        res = self.client.get("/agent/v1/cases",
                              params={"kb": "wiki_zh", "category": "data"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["items"][0]["case_id"], case_id)

    def test_optional_token_guard(self) -> None:
        with mock.patch.dict(os.environ, {"OPENKB_AGENT_TOKEN": "secret"}):
            self.assertEqual(self.client.get("/agent/v1/status").status_code, 401)
            ok = self.client.get("/agent/v1/status",
                                 headers={"authorization": "Bearer secret"})
            self.assertEqual(ok.status_code, 200)

    def test_report_list_and_detail(self) -> None:
        reports = self.home / "reports"
        reports.mkdir()
        payload = {"report_id": "R5-20261121-0001", "kb": "wiki_zh",
                   "created_at": "2026-11-21T10:00:00+08:00",
                   "changed": [{"metric_id": "M1-02"}],
                   "counts": {"changed_metrics": 1}}
        (reports / "R5-20261121-0001.json").write_text(json.dumps(payload),
                                                       encoding="utf-8")
        res = self.client.get("/agent/v1/reports")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["items"][0]["name"], "R5-20261121-0001.json")
        res = self.client.get("/agent/v1/reports/R5-20261121-0001.json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["report_id"], "R5-20261121-0001")


if __name__ == "__main__":
    unittest.main()
