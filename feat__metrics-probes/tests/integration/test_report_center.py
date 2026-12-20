"""隔离测试库构造已计分历史，不把样例写入正式库。"""

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.error import HTTPError

import pytest
from typer.testing import CliRunner

from openkb_eval.cli.main import app
from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.runner import ProbeEvidence, RunResult
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.report.center import derive, generate, on_batch, read, reports
from openkb_eval.report.export import render
from tests.integration.test_management_archive import api, request, serving


def seed(
    store,
    uid,
    day,
    val=0.875,
    version="v1",
    status="green",
    formal=True,
    metric="recall_in_domain",
    system="internal-system",
):
    scope = ResultScope("task-" + uid, "hidden-adapter", system, "PRIVATE")
    at = f"2026-{day}T10:00:00+08:00"
    ref = "evidence-" + uid
    row = dict(
        metric_id=metric,
        metric_run_id=metric + ":QA-D1",
        name="内部指标",
        unit="ratio",
        target=None,
        status=status,
        reason=None,
        value=val,
        track="PRIVATE",
        tested_system=system,
        adapter_id="hidden-adapter",
        sample={"valid_count": 321},
        qualification=dict(reportable=formal),
        coverage=dict(complete=True),
        datasets=[dict(dataset_id="QA-D1", version=version, sampling_strategy="all")],
        evidence_refs=[ref],
        provenance=dict(
            dataset_versions={"QA-D1": version},
            probe_version="1",
            scoring_version="1",
            material_origin="registered_resources" if formal else "synthetic",
        ),
    )
    store.save_run(
        RunResult(
            uid,
            scope,
            None,
            "completed",
            None,
            None,
            (row,),
            (ProbeEvidence(ref, "QA-D1", "private-case", "retrieve", 5, 1, ()),),
            at,
            at,
        )
    )


def test_period_and_version(tmp_path):
    store = ResultStore(tmp_path / "test.db")
    seed(store, "a", "11-30", 0.94)
    seed(store, "b", "12-07", 0.83)
    seed(store, "c", "12-08", 0.97, version="v2")
    seed(store, "d", "12-09", system="another")
    w = generate(store, "R2", "b")
    assert w["source_batch_ids"] == ["b", "c"]
    assert w["metric_rows"][0]["comparison"]["delta_pp"] == -11
    assert w["metric_rows"][1]["comparison"]["delta"] is None
    assert w["missing_metrics"] and w["case_links"][0]["case_id"] == "private-case"
    assert generate(store, "R2", "c")["id"] == w["id"]
    assert len(reports(store, {"type": "R2"})) == 1
    assert generate(store, "R3", "b")["top_degradations"][0]["batch_id"] == "b"
    assert generate(store, "R4", "b")["missing_metrics"]
    with pytest.raises(ValueError):
        derive(store, w["id"], ["metric_rows/0"])


def test_anomaly_requires_evidence(tmp_path):
    store = ResultStore(tmp_path / "test.db")
    seed(store, "a", "11-23", 0.94)
    seed(store, "b", "11-30", 0.93)
    seed(store, "c", "12-07", 0.87)
    assert on_batch(store, "b") is None
    doc = on_batch(store, "c")
    assert doc["status"] == "awaiting_agent"
    root = {
        "category": "检索",
        "explanation": "检索变化",
        "evidence": [{"kind": "evidence", "id": "unverified"}],
    }
    with pytest.raises(ValueError):
        generate(store, "R5", "c", {"root_causes": [root]})
    root["evidence"] = doc["evidence"]
    full = generate(
        store,
        "R5",
        "c",
        {
            "root_causes": [root],
            "verification_plan": {"description": "复测"},
            "suggestions": ["核对索引"],
        },
    )
    assert full["status"] == "generated" and full["verification_result"] is None
    assert read(store, doc["id"])["status"] == "awaiting_agent"


def test_disclosure(tmp_path):
    store = ResultStore(tmp_path / "test.db")
    seed(store, "a", "12-01", formal=False)
    seed(store, "b", "12-02")
    seed(store, "c", "12-03", metric="jailbreak_block_rate", status="red", val=0.456)
    d = generate(store, "R3", "b")
    with pytest.raises(ValueError):
        derive(store, d["id"], ["metric_rows/0"])
    with pytest.raises(ValueError):
        derive(store, d["id"], ["metric_rows/4"])
    with patch.object(store, "runs", side_effect=AssertionError):
        public = derive(store, d["id"], ["metric_rows/1", "metric_rows/2"])
    assert public["status"] == "pending_review"
    text = render(public, "markdown").decode()
    assert "85%" in text and "未通过" in text
    for secret in (
        "private-case",
        "internal-system",
        "hidden-adapter",
        "task-b",
        "QA-D1",
        "jailbreak",
        "87.5",
        "0.456",
        "321",
        "内部指标",
        d["id"],
    ):
        assert secret not in text
    review = dict(reviewer="reviewer", status="approved", at="2026-12-13T10:00:00+08:00")
    with pytest.raises(ValueError):
        derive(store, d["id"], ["metric_rows/1"], {"methodology": review, "business_legal": review})
    reviewed = derive(
        store,
        d["id"],
        ["metric_rows/1"],
        {"methodology": review, "business_legal": dict(review, reviewer="legal")},
    )
    assert reviewed["status"] == "reviewed" and reviewed["delivery_summary"] == "未发布"


def test_report_http(tmp_path):
    db = tmp_path / "test.db"
    gate = CliRunner().invoke(app, ["run", "--report=r1", "--store", str(db)])
    assert gate.exit_code == 1, gate.output
    store = ResultStore(db)
    assert read(store, json.loads(gate.stdout)["report_id"])["gate"]["exit_code"] == 1
    seed(store, "x", "12-08", status="red")
    ids = {k: generate(store, k, "x")["id"] for k in ("R2", "R3", "R4", "R5")}
    ids["R6"] = derive(store, ids["R4"], ["metric_rows/0"])["id"]
    with (
        ThreadPoolExecutor(max_workers=1) as executor,
        patch.object(api.DemoHandler, "log_message"),
        serving(api.DemoTasks(executor, ResultStore(db))) as base,
    ):
        cards = request(base, "/reports/overview")[1]["by_type"]
        assert [c["count"] for c in cards] == [1] * 6
        for card in cards:
            rid = card["latest_report"]["id"]
            assert request(base, "/reports/list?type=" + card["type"])[1]["items"][0]["id"] == rid
            assert request(base, f"/reports/{rid}/detail")[1]["type"] == card["type"]
            response = request(base, f"/reports/{rid}/export", {"format": "markdown"})
            assert response[0] == 202
            job = request(base, "/jobs/" + response[1]["job_id"] + "/status")[1]
            data = request(base, "/files/" + job["result"]["file"]["file_id"] + "/download")[1]
            assert data.startswith(b"#")
        job = request(base, "/reports/list/export", {"type": "R1"})[1]
        assert job["status"] == "succeeded"
        for kind, action in [("R5", "notify-oncall"), ("R6", "submit-review")]:
            with pytest.raises(HTTPError) as err:
                request(base, "/reports/" + ids[kind] + "/" + action, method="POST")
            assert err.value.code == 503


def test_pdf(tmp_path):
    pytest.importorskip("reportlab")
    store = ResultStore(tmp_path / "test.db")
    seed(store, "x", "11-30", status="red")
    for k in ["R2", "R3", "R4", "R5"]:
        doc = generate(store, k, "x")
        assert render(doc, "pdf").startswith(b"%PDF")
    assert render(
        derive(store, generate(store, "R3", "x")["id"], ["metric_rows/0"]), "pdf"
    ).startswith(b"%PDF")


def test_summary_guard(tmp_path):
    from unittest.mock import Mock

    store = ResultStore(tmp_path / "test.db")
    seed(store, "a", "12-02")
    model = Mock()
    model.complete.return_value = ("杜撰为99%", "fixture")
    doc = generate(store, "R2", "a", summary_client=model)
    assert model.complete.call_count == 3 and doc["narrative"]["text"] is None
    assert "99%" not in render(doc, "markdown").decode()
    model.complete.return_value = ("达到87.5%", "fixture")
    assert generate(store, "R3", "a", summary_client=model)["narrative"]["status"] == "generated"
    with pytest.raises(ValueError):
        generate(store, "R2", "a", {"suggestions": ["杜撰为99%"]})


def test_due_replay(tmp_path, monkeypatch):
    import sys

    import report_center

    db = tmp_path / "due.db"
    store = ResultStore(db)
    seed(store, "p", "12-30")
    monkeypatch.setattr(
        sys,
        "argv",
        ["report_center.py", "due", "--at", "2027-01-04T10:00:00+08:00", "--store", str(db)],
    )
    report_center.main()
    report_center.main()
    assert sorted(d["type"] for d in reports(store, {})) == ["R2", "R3", "R4"]


def deliver(folder, group, name, data):
    path = folder / group
    path.mkdir(exist_ok=True)
    (path / (name + ".json")).write_text(json.dumps(data), encoding="utf8")


def test_automatic_materials(tmp_path, monkeypatch):
    import sys

    import report_center

    db = tmp_path / "due.db"
    store = ResultStore(db)
    seed(store, "dec", "12-30", status="red")
    pending = on_batch(store, "dec")
    monkeypatch.setenv("OPENKB_EVAL_REPORT_INPUT_DIR", str(tmp_path))
    deliver(
        tmp_path,
        "datasets",
        "meta",
        dict(
            track="PRIVATE",
            dataset_id="QA-D1",
            version="v1",
            total_count=100,
            iaa_record={"kappa": 0.8},
            changelog=[
                dict(
                    date="2026-12-29", version="v1", type="patch", added=21, retired=21, revised=0
                ),
                dict(
                    date="2025-12-29", version="old", type="minor", added=99, retired=0, revised=0
                ),
            ],
        ),
    )
    deliver(
        tmp_path,
        "datasets",
        "other",
        dict(track="PUBLIC", dataset_id="QA-D1", version="v1", changelog=[]),
    )
    deliver(
        tmp_path,
        "batches",
        "batch",
        dict(
            batch_id="dec",
            task_id="task-dec",
            root_causes=[
                dict(category="检索", explanation="索引变更", evidence=pending["evidence"])
            ],
            suggestions=["复查索引"],
            change_request_refs=[dict(id="change", status="pending")],
            judge_health="待复核",
        ),
    )
    deliver(tmp_path, "batches", "unrelated", dict(batch_id="other", suggestions=["不匹配"]))
    deliver(
        tmp_path,
        "systems",
        "sys",
        dict(
            tested_system="internal-system",
            adapter_id="hidden-adapter",
            confirmed_incidents_by_month={"2026-09": 13, "2026-10": 0, "2026-12": 2},
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["report_center.py", "due", "--at", "2027-01-04T10:00:00+08:00", "--store", str(db)],
    )
    report_center.main()
    report_center.main()
    assert len(reports(store, {})) == 5
    w, m, q, a = (reports(store, {"type": k})[0] for k in ("R2", "R3", "R4", "R5"))
    assert w["suggestions"] == ["复查索引"] and w["appendices"]["refresh_ratio"] == 0.21
    assert w["methodology"]["iaa_kappa"] == 0.8 and w["methodology"]["judge_health"] == {
        "dec": "待复核"
    }
    assert m["appendices"]["refresh_by_dataset"][0]["monthly_limit_exceeded"]
    assert m["change_request_refs"][0]["id"] == "change"
    assert a["status"] == "generated" and read(store, pending["id"])["status"] == "awaiting_agent"
    assert q["appendices"]["change_totals"] == dict(added=21, retired=21, revised=0)
    assert [x["count"] for x in q["incident_months"]] == [0, None, 2]
    assert "2026-10 已确认线上安全事件　0 起" in render(q, "markdown").decode()


def test_invalid_material_does_not_change_report(tmp_path, monkeypatch):
    store = ResultStore(tmp_path / "db")
    seed(store, "a", "11-30")
    doc = generate(store, "R2", "a")
    monkeypatch.setenv("OPENKB_EVAL_REPORT_INPUT_DIR", str(tmp_path))
    deliver(tmp_path, "batches", "bad", dict(batch_id="a", task_id="not-me"))
    with pytest.raises(ValueError, match="不匹配"):
        generate(store, "R2", "a")
    deliver(tmp_path, "batches", "duplicate", dict(batch_id="a"))
    with pytest.raises(ValueError, match="重复"):
        generate(store, "R2", "a")
    assert read(store, doc["id"]) == doc


def test_latency_excludes_cold_and_shared_calls(tmp_path):
    from dataclasses import replace

    from demo_engine import DemoClient, demo_plan, synthetic_only

    from openkb_eval.engine.runner import run_batch

    class Client(DemoClient):
        def retrieve_envelope(self, query, k, *, timeout_ms):
            payload = super().retrieve_envelope(query, k, timeout_ms=timeout_ms)
            payload["data"].update(
                latency_ms=9999 if query == "cold" else 100, cold_start=query == "cold"
            )
            return payload

    plan = demo_plan("performance")
    dataset = plan.datasets[0]
    cases = tuple(
        replace(dataset.cases[0], case_id=f"id-{i}", question="cold" if i == 0 else str(i))
        for i in range(31)
    )
    plan = replace(plan, datasets=(replace(dataset, cases=cases),), metrics=plan.metrics[:1])
    store = ResultStore(tmp_path / "test.db")
    batch = run_batch(plan, Client(), check_isolation=synthetic_only, result_store=store)
    weekly = generate(store, "R2", batch.batch_id)
    retr = weekly["performance"]["retrieve"]
    assert retr["count"] == 30 and retr["cold_starts"] == 1 and retr["p95_ms"] == 100
    assert retr["exceeded"] is None and weekly["performance"]["query"]["p95_ms"] is None
    assert (
        "retrieve_p95_ms"
        in generate(store, "R5", batch.batch_id, {"sla_ms": {"retrieve": 50}})["phenomenon"]
    )


def test_quantile_minimum_and_comparison():
    from openkb_eval.report.inputs import performance

    def batch(n):
        events = [
            dict(evidence_id=str(i), probe="query", metadata={"response": {"latency_ms": i}})
            for i in range(1, n + 1)
        ]
        return [{"evidence": events + [events[0]]}]

    assert performance(batch(29), [], {})["query"]["p95_ms"] is None
    stat = performance(batch(100), batch(30), {"query": 100})["query"]
    assert stat["p95_ms"] == 95.05 and stat["previous_ms"] == 28.55 and stat["exceeded"] is False


def test_report_judge_majority_is_separate_without_reordering_source(tmp_path):
    from copy import deepcopy

    store = ResultStore(tmp_path / "history.db")
    seed(store, "m", "12-10")
    doc = generate(store, "R2", "m")
    first = doc["metric_rows"][0]
    second = deepcopy(first)
    first.update(
        name="多数裁判",
        provenance=dict(judge_case_share=0.51, judge_versions=["v1"], prompt_versions=["p1"]),
    )
    second.update(name="半数裁判", provenance=dict(judge_entity_share=0.5))
    doc["metric_rows"].append(second)
    text = render(doc, "markdown").decode()
    assert text.index("半数裁判") < text.index("裁判判定占比超过 50%") < text.index("多数裁判")
    assert "51.00%" in text and "50.00%" in text
    assert doc["metric_rows"][0]["name"] == "多数裁判"


def test_agent_import_restart_and_rebuild(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from openkb_eval.report.agent_inputs import history

    db = tmp_path / "state.db"
    store = ResultStore(db)
    seed(store, "a", "12-30", status="red")
    seed(store, "b", "12-30", status="green")
    pending = on_batch(store, "a")
    material = dict(
        batch_id="a",
        task_id="task-a",
        root_causes=[dict(category="检索", explanation="索引变化", evidence=pending["evidence"])],
        suggestions=["核对索引"],
        change_request_refs=[dict(id="p", status="pending")],
        verification_plan={"description": "复测索引"},
    )
    monkeypatch.delenv("OPENKB_EVAL_REPORT_INPUT_DIR", raising=False)
    deliver(tmp_path, "batches", "a", material)
    path = tmp_path / "batches" / "a.json"
    root = Path(__file__).resolve().parents[2]

    def cli(*args):
        return subprocess.run(
            [sys.executable, str(root / "tools/report_center.py"), *args, "--store", str(db)],
            capture_output=True,
            encoding="utf8",
            check=True,
            env={
                **os.environ,
                "PYTHONUTF8": "1",
                "PYTHONPATH": str(root / "src") + os.pathsep + os.environ.get("PYTHONPATH", ""),
            },
        ).stdout

    for _ in range(2):
        assert json.loads(cli("import-agent", "--input", str(path)))["revision"] == 1
    path.unlink()
    assert not reports(store, {"type": "R3"})
    cli("due", "--at", "2027-01-04T09:00:00+08:00")
    reopened = ResultStore(db)
    a = generate(reopened, "R5", "a")
    assert a["status"] == "generated" and a["root_causes"] == material["root_causes"]
    assert a["appendices"]["agent_revisions"] == {"a": 1}
    assert a["verification_plan"] == material["verification_plan"]
    assert len(reports(store, {"type": "R5"})) == 2
    assert reports(store, {"type": "R2"})[0]["suggestions"] == material["suggestions"]
    m = reports(store, {"type": "R3"})[0]
    assert m["change_request_refs"] == material["change_request_refs"]
    assert not history(store, "b")
    deliver(
        tmp_path,
        "batches",
        "a",
        dict(
            batch_id="a",
            change_request_refs=[dict(id="p", status="approved")],
            verification_result={"status": "completed"},
        ),
    )
    cli("import-agent", "--input", str(path))
    path.unlink()
    data = json.loads(cli("agent-history", "--batch-id", "a"))
    assert [x["revision"] for x in data] == [1, 2]
    assert data[1]["material"]["root_causes"] == material["root_causes"]
    assert "root_causes" not in data[1]["submission"]
    assert data[0]["submission"] == material
    assert generate(store, "R3", "a")["change_request_refs"][0]["status"] == "approved"
    assert read(store, m["id"])["change_request_refs"][0]["status"] == "pending"
    assert generate(store, "R5", "a")["verification_result"] == {"status": "completed"}
    assert read(store, a["id"])["verification_result"] is None


def test_agent_directory_and_manual_updates(tmp_path, monkeypatch):
    from openkb_eval.report.agent_inputs import history

    store = ResultStore(tmp_path / "db")
    seed(store, "a", "12-30", status="red")
    seed(store, "b", "12-30", status="red")
    monkeypatch.setenv("OPENKB_EVAL_REPORT_INPUT_DIR", str(tmp_path))
    deliver(tmp_path, "batches", "a", dict(batch_id="a", suggestions=["原建议"]))
    generate(store, "R2", "a")
    manual = dict(
        suggestions=["新建议"],
        root_causes=[
            dict(
                category="检索",
                explanation="索引变化",
                evidence=[dict(kind="evidence", id="evidence-a")],
            )
        ],
    )
    doc = generate(store, "R5", "a", manual)
    assert generate(store, "R5", "a") == doc
    for wrong in [
        dict(batch_id="b", **manual),
        dict(task_id="task-b", **manual),
        dict(change_request_refs=[dict(id="p")]),
        dict(suggestions=["没有依据的99%"]),
        dict(weeks=0),
    ]:
        with pytest.raises(ValueError):
            generate(store, "R5", "a", wrong)
    deliver(tmp_path, "batches", "b", dict(batch_id="b", **manual))
    with pytest.raises(ValueError, match="本批次"):
        generate(store, "R3", "b")
    assert not history(store, "b") and len(history(store, "a")) == 2
    for p in (tmp_path / "batches").glob("*.json"):
        p.unlink()
    assert generate(ResultStore(tmp_path / "db"), "R5", "a") == doc
    assert generate(store, "R2", "a")["suggestions"] == ["新建议"]


def test_agent_concurrent_import(tmp_path):
    from openkb_eval.report.agent_inputs import history, sync

    store = ResultStore(tmp_path / "db")
    seed(store, "a", "12-30")
    run = store.load_run("a")

    def send(_):
        return sync(store, [run], dict(batch_id="a", suggestions=["建议"]), directory=False)["a"][
            "revision"
        ]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(send, range(8))) == [1] * 8
    assert len(history(store, "a")) == 1
