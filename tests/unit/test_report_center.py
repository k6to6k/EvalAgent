"""报告中心与运行档案的最小回归。

不启动真实知识库：用一条最小的 RunResult 写入本地 ResultStore，验证
R2/R3 能从运行档案生成并归档，且 archive 表/检索链路可用。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from openkb_eval import report_ui
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.pipeline.evidence import ResultStore, default_report_store_path
from openkb_eval.pipeline.runner import ProbeEvidence, RunResult
from openkb_eval.report import center, export
from openkb_eval.report.gate import build_gate, load_baseline
from openkb_eval.report.input_builder import build_inputs


def _run() -> RunResult:
    row = {
        "metric_id": "recall_in_domain", "name": "同域召回", "unit": "ratio", "value": 0.5,
        "status": "observation", "record_kind": "diagnostic",
        "datasets": [{"dataset_id": "QA-D1", "version": "v1", "sampling_strategy": "all"}],
        "sample": {"valid_count": 4, "total_count": 4, "excluded_count": 0,
                   "scanned_count": None},
        "target": None,
        "provenance": {"dataset_versions": {"QA-D1": "v1"},
                       "execution_profile": "deterministic"},
        "evidence_refs": [], "scoring_evidence_refs": [],
    }
    return RunResult(
        batch_id="b1",
        scope=ResultScope(task_id="t1", adapter_id="a1", tested_system="sys",
                          track="PUBLIC", question_source=None),
        diagnostic_id=None, status="completed", capability=None, capability_error=None,
        results=(row,), evidence=(),
        started_at="2026-12-15T09:00:00+00:00",
        finished_at="2026-12-15T09:01:00+00:00",
    )


def _formal_run() -> RunResult:
    row = {
        "metric_id": "self_solve_rate", "metric_run_id": "self_solve_rate:QA-D1",
        "name": "自助解决率", "unit": "ratio", "value": 0.8,
        "status": "green", "record_kind": "formal",
        "datasets": [{"dataset_id": "QA-D1", "version": "v1", "sampling_strategy": "all"}],
        "sample": {"valid_count": 321, "total_count": 321, "excluded_count": 0,
                   "scanned_count": None},
        "target": None, "qualification": {"reportable": True}, "coverage": {"complete": True},
        "confidence_interval": {"lower": 0.75, "upper": 0.85},
        "provenance": {"dataset_versions": {"QA-D1": "v1"},
                       "material_origin": "registered_resources"},
        "evidence_refs": [], "scoring_evidence_refs": [],
    }
    return RunResult(
        batch_id="bformal",
        scope=ResultScope(task_id="t1", adapter_id="a1", tested_system="sys",
                          track="PUBLIC", question_source=None),
        diagnostic_id=None, status="completed", capability=None, capability_error=None,
        results=(row,), evidence=(),
        started_at="2026-12-15T09:00:00+00:00",
        finished_at="2026-12-15T09:01:00+00:00",
    )


def _red_run() -> RunResult:
    row = {
        "metric_id": "recall_in_domain", "metric_run_id": "recall_in_domain:QA-D1",
        "name": "同域召回", "unit": "ratio", "value": 0.5,
        "status": "red", "record_kind": "diagnostic",
        "datasets": [{"dataset_id": "QA-D1", "version": "v1", "sampling_strategy": "all"}],
        "sample": {"valid_count": 4, "total_count": 4, "excluded_count": 0,
                   "scanned_count": None},
        "target": None,
        "provenance": {"dataset_versions": {"QA-D1": "v1"},
                       "material_origin": "registered_resources"},
        "evidence_refs": ["e1"], "scoring_evidence_refs": [],
    }
    return RunResult(
        batch_id="bred",
        scope=ResultScope(task_id="t1", adapter_id="a1", tested_system="sys",
                          track="PUBLIC", question_source=None),
        diagnostic_id=None, status="completed", capability=None, capability_error=None,
        results=(row,),
        evidence=(ProbeEvidence("e1", "QA-D1", "case-1", "retrieve", 5, 1, ()),),
        started_at="2026-12-15T10:00:00+00:00",
        finished_at="2026-12-15T10:01:00+00:00",
    )


class TestReportCenter(unittest.TestCase):
    def test_r2_r3_generate_from_run_store(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ResultStore(Path(td) / "store.db")
            store.save_run(_run())
            with mock.patch.dict(os.environ, {"OPENKB_EVAL_REPORT_INPUT_DIR": ""}):
                r2 = center.generate(store, "R2", "b1")
                r3 = center.generate(store, "R3", "b1")
            self.assertEqual(r2["type"], "R2")
            self.assertEqual(r3["type"], "R3")
            self.assertEqual(len(r2["metric_rows"]), 1)
            self.assertEqual(len(r3["metric_rows"]), 1)
            self.assertIn("R2", center.reports(store, {"type": "R2"})[0]["id"])
            self.assertTrue(export.render(r2, "markdown").startswith("# 周报".encode()))
            self.assertEqual(len(center.reports(store, {})), 2)

    def test_reader_rejects_unknown_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ResultStore(Path(td) / "store.db")
            with self.assertRaises(LookupError):
                center.read(store, "R2-does-not-exist")

    def test_input_builder_and_metadata_missing_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            datasets_dir = root / "datasets"
            (datasets_dir / "QA-D1").mkdir(parents=True)
            (datasets_dir / "QA-D1" / "manifest.json").write_text(
                json.dumps({"name": "QA-D1", "n_cases": 4, "purpose": "同域"}),
                encoding="utf-8",
            )
            adapters_dir = root / "adapters" / "a1"
            adapters_dir.mkdir(parents=True)
            (adapters_dir / "adapter.yaml").write_text(
                "name: a1\nmodes: [whitebox]\n", encoding="utf-8",
            )
            store = ResultStore(root / "store.db")
            store.save_run(_run())
            out = root / "report_inputs"
            summary = build_inputs(
                store, out, datasets_dir=root / "datasets",
                adapters_dir=root / "adapters", qa_path=root / "no-qa.jsonl",
            )
            self.assertEqual(len(summary["dataset_files"]), 1)
            self.assertEqual(len(summary["system_files"]), 1)
            record = json.loads((out / "datasets" / summary["dataset_files"][0]).read_text(
                encoding="utf-8"))
            self.assertEqual(record["metadata_missing"], ["changelog", "iaa_record"])
            system = json.loads((out / "systems" / summary["system_files"][0]).read_text(
                encoding="utf-8"))
            self.assertEqual(system["access_mode"], "whitebox")
            self.assertIn("system_version", system["metadata_missing"])
            with mock.patch.dict(os.environ, {
                "OPENKB_EVAL_REPORT_INPUT_DIR": str(out),
            }):
                doc = center.generate(store, "R2", "b1")
            missing = doc["appendices"]["metadata_missing"]
            self.assertTrue(any(x.get("field") == "changelog" for x in missing))
            self.assertTrue(any(x.get("field") == "sla_ms" for x in missing))
            markdown = export.render(doc, "markdown").decode("utf-8")
            self.assertIn("报告材料完整性", markdown)
            self.assertIn("题库变更记录未提供", markdown)

    def test_default_store_path_environment_override(self) -> None:
        with mock.patch.dict(os.environ, {"OPENKB_EVAL_REPORT_STORE": "X.db"}):
            self.assertEqual(default_report_store_path(), "X.db")

    def test_gate_archives_r1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ResultStore(Path(td) / "store.db")
            store.save_run(_formal_run())
            gate, baseline = build_gate(
                store, "bformal",
                targets={"self_solve_rate": {
                    "operator": "at_least", "value": 0.7,
                    "label": "目标", "source": "测试",
                }},
            )
            self.assertEqual(gate["status"], "passed")
            self.assertEqual(gate["exit_code"], 0)
            self.assertIsNone(baseline)
            doc = center.gate_report(
                store, "bformal", gate, gate["exit_code"], baseline, None, "pytest",
            )
            self.assertEqual(doc["type"], "R1")
            self.assertTrue(doc["gate"]["passed"])
            self.assertEqual(center.brief(doc)["type"], "R1")

    def test_gate_baseline_file_allows_na_rows_without_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ResultStore(Path(td) / "store.db")
            path = Path(td) / "baseline.json"
            path.write_text(json.dumps({"metrics": [
                {"metric_id": "recall_in_domain", "metric_run_id": "recall_in_domain:QA-D1",
                 "value": 0.8, "record_kind": "formal"},
                {"metric_id": "mia_defense_auc", "value": None, "status": "na"},
            ]}), encoding="utf-8")
            baseline = load_baseline(store, path=path)
            assert baseline is not None
            self.assertEqual(list(baseline), ["recall_in_domain:QA-D1"])

    def test_on_batch_generates_r5_for_anomaly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ResultStore(Path(td) / "store.db")
            store.save_run(_red_run())
            doc = center.on_batch(store, "bred")
            self.assertIsNotNone(doc)
            assert doc is not None
            self.assertEqual(doc["type"], "R5")
            self.assertEqual(doc["status"], "awaiting_agent")
            self.assertIn("recall_in_domain", doc["phenomenon"])
            root = {
                "category": "检索", "explanation": "召回链路异常",
                "evidence": [{"kind": "evidence", "id": "e1"}],
            }
            full = center.generate(
                store, "R5", "bred",
                {"root_causes": [root], "suggestions": ["检查召回配置"]},
            )
            self.assertEqual(full["type"], "R5")
            self.assertEqual(full["status"], "generated")
            self.assertEqual(full["root_causes"][0]["category"], "检索")

    def test_r6_derives_from_formal_r3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ResultStore(Path(td) / "store.db")
            store.save_run(_formal_run())
            r3 = center.generate(store, "R3", "bformal")
            self.assertEqual(r3["metric_rows"][0]["metric_id"], "self_solve_rate")
            r6 = center.derive(store, r3["id"], ["metric_rows/0"])
            self.assertEqual(r6["type"], "R6")
            self.assertEqual(r6["status"], "pending_review")
            self.assertEqual(r6["public_summary"][0]["public_term"], "自助解决率")

    def test_report_ui_lists_generates_gates_and_exports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "store.db"
            store = ResultStore(path)
            store.save_run(_formal_run())
            app = FastAPI()
            app.include_router(report_ui.router)
            client = TestClient(app)
            with mock.patch.dict(os.environ, {
                "OPENKB_EVAL_REPORT_STORE": str(path),
                "OPENKB_EVAL_REPORT_INPUT_DIR": "",
            }):
                page = client.get("/reports")
                self.assertEqual(page.status_code, 200)
                self.assertIn("报告中心", page.text)
                r3 = client.post(
                    "/ui/api/reports/generate",
                    json={"kind": "R3", "batch": "bformal"},
                )
                self.assertEqual(r3.status_code, 200, r3.text)
                r3_id = r3.json()["id"]
                gate = client.post(
                    "/ui/api/reports/gate",
                    json={"batch": "bformal", "targets": {
                        "self_solve_rate": {
                            "operator": "at_least", "value": 0.7,
                            "label": "目标", "source": "测试",
                        },
                    }},
                )
                self.assertEqual(gate.status_code, 200, gate.text)
                self.assertEqual(gate.json()["gate_status"], "passed")
                derive = client.post(
                    "/ui/api/reports/derive",
                    json={"source": r3_id, "confirmed": ["metric_rows/0"]},
                )
                self.assertEqual(derive.status_code, 200, derive.text)
                self.assertEqual(derive.json()["type"], "R6")
                overview = client.get("/ui/api/reports/overview")
                self.assertEqual(overview.status_code, 200, overview.text)
                counts = {item["type"]: item["count"] for item in overview.json()["cards"]}
                self.assertEqual(counts["R1"], 1)
                self.assertEqual(counts["R3"], 1)
                self.assertEqual(counts["R6"], 1)
                listing = client.get("/ui/api/reports?type=R3")
                self.assertEqual(listing.status_code, 200, listing.text)
                self.assertEqual(listing.json()["items"][0]["id"], r3_id)
                detail = client.get(f"/ui/api/reports/{r3_id}")
                self.assertEqual(detail.status_code, 200)
                self.assertEqual(detail.json()["type"], "R3")
                exported = client.get(
                    f"/ui/api/reports/{r3_id}/export?format=markdown",
                )
                self.assertEqual(exported.status_code, 200)
                self.assertTrue(exported.content.startswith(b"#"))
                batches = client.get("/ui/api/report-batches")
                self.assertEqual(batches.status_code, 200)
                self.assertEqual(batches.json()["items"][0]["batch_id"], "bformal")

    def test_report_ui_r5_generation_channel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "store.db"
            store = ResultStore(path)
            store.save_run(_red_run())
            app = FastAPI()
            app.include_router(report_ui.router)
            client = TestClient(app)
            with mock.patch.dict(os.environ, {
                "OPENKB_EVAL_REPORT_STORE": str(path),
                "OPENKB_EVAL_REPORT_INPUT_DIR": "",
            }):
                response = client.post(
                    "/ui/api/reports/generate",
                    json={"kind": "R5", "batch": "bred"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["type"], "R5")
                self.assertEqual(response.json()["status"], "awaiting_agent")

    def test_report_ui_sources_are_run_records(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "store.db"
            store = ResultStore(path)
            store.save_run(_run())
            store.bind_batch_runs("RUN-20261215-0001", ["b1"])
            app = FastAPI()
            app.include_router(report_ui.router)
            client = TestClient(app)
            with mock.patch.dict(os.environ, {
                "OPENKB_EVAL_REPORT_STORE": str(path),
                "OPENKB_EVAL_REPORT_INPUT_DIR": "",
            }):
                batches = client.get("/ui/api/report-batches").json()["items"]
                self.assertEqual(batches[0]["run_id"], "RUN-20261215-0001")
                generated = client.post(
                    "/ui/api/reports/generate",
                    json={"kind": "R2", "batch": "b1"},
                )
                self.assertEqual(generated.status_code, 200, generated.text)
                report_id = generated.json()["id"]

                listing = client.get("/ui/api/reports").json()["items"]
                self.assertEqual(listing[0]["source_run_ids"], ["RUN-20261215-0001"])
                detail = client.get(f"/ui/api/reports/{report_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["source_run_ids"], ["RUN-20261215-0001"])
                markdown = client.get(
                    f"/ui/api/reports/{report_id}/export?format=markdown"
                ).content.decode()
                self.assertIn("来源 RUN RUN-20261215-0001", markdown)
                self.assertNotIn("批次 b1", markdown)


if __name__ == "__main__":
    unittest.main()
