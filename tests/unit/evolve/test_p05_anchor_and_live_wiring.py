"""P0-5: server-side anchor qualification, live wiring and progress isolation."""
from __future__ import annotations

import inspect
import json
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.anchor_qualification import (
    assess_formal_anchor,
    expected_snapshot_for,
)
from openkb_eval.evolve.formal_assembly import build_live_runner, ensure_runtime_catalog
from openkb_eval.evolve.management import ManagementService, create_management_app
from openkb_eval.evolve.management.common import request_meta

ROOT = Path(__file__).resolve().parents[3]
WIKI_DB = ROOT / "data" / "wiki_e2e" / "shared_v13.sqlite3"
WIKI_RULES = ROOT / "data" / "wiki_e2e" / "wiki_multi_hop_rules.yaml"
WIKI_CONFIG = ROOT / "data" / "wiki_e2e" / "agent.wiki.yaml"
REAL_ANCHOR = "668a0062a83e4ceebeb9e8a48de4e6bc"
CONSTRUCTED = (
    "FORMAL-90fb04321f76442a91c459a0a279d1e5",
    "FORMAL-c3a417f03ae7430ab32766a9d5cc730e",
    "FORMAL-4140ecad45384b6a967ae3929021d470",
)
FASTGPT_DB = Path(
    os.environ.get("OPENKB_EVAL_FASTGPT_HISTORY_DB", "").strip()
    or (ROOT / "data" / "fastgpt_e2e" / "shared_v13.sqlite3")
)
FASTGPT_T0 = "aa319cc17e4d473a8caf24d9777b98bf"
FASTGPT_T2 = "889b679fd0974f61b5f8901f70686910"


def _copy_db(source: Path, target: Path) -> Path:
    src = sqlite3.connect(source)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return target


def _execute(db: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(db)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Evidence-chain qualification
# ---------------------------------------------------------------------------


def test_wiki_real_anchor_is_eligible_and_constructed_are_not() -> None:
    real = assess_formal_anchor(
        WIKI_DB, REAL_ANCHOR, target_id="wiki_zh", adapter_code="openkb-probe",
        rules_path=WIKI_RULES,
    )
    assert real.eligible is True and real.kind == "real"
    assert real.datasets == ["QA-D3"]
    metric = real.metrics[0]
    assert metric["metric"] == "recall_multi_hop"
    assert metric["recomputed_hits"] == 2 and metric["recomputed_cases"] == 21
    assert abs(metric["recomputed_value"] - 0.09523809523809523) < 1e-9
    assert real.evidence_refs >= 21 and real.scoring_refs >= 1

    for code in CONSTRUCTED:
        bad = assess_formal_anchor(
            WIKI_DB, code, target_id="wiki_zh", adapter_code="openkb-probe",
            rules_path=WIKI_RULES,
        )
        assert bad.eligible is False and bad.kind == "constructed"
        assert bad.evidence_refs == 0 and bad.scoring_refs == 0
        assert any("evidence_refs" in reason for reason in bad.reasons)
        assert any("scoring_evidence_refs" in reason for reason in bad.reasons)


def test_constructed_is_not_trusted_because_of_name_or_target(tmp_path: Path) -> None:
    # Rename a constructed run to a real-looking code: must still be rejected
    # because the evidence chain is empty, not because of the FORMAL- prefix.
    db = _copy_db(WIKI_DB, tmp_path / "shared.sqlite3")
    _execute(db, "UPDATE run SET run_code = ? WHERE run_code = ?",
             ("RUN-LOOKS-REAL-9999", CONSTRUCTED[0]))
    renamed = assess_formal_anchor(
        db, "RUN-LOOKS-REAL-9999", target_id="wiki_zh", adapter_code="openkb-probe",
        rules_path=WIKI_RULES,
    )
    assert renamed.kind == "constructed" and renamed.eligible is False

    # A real evidence-bearing run renamed away from its prefix stays eligible.
    _execute(db, "UPDATE run SET run_code = ? WHERE run_code = ?",
             ("FORMAL-renamed-real", REAL_ANCHOR))
    real = assess_formal_anchor(
        db, "FORMAL-renamed-real", target_id="wiki_zh", adapter_code="openkb-probe",
        rules_path=WIKI_RULES,
    )
    assert real.kind == "real" and real.eligible is True


def test_target_and_adapter_mismatch_rejected() -> None:
    wrong_target = assess_formal_anchor(
        WIKI_DB, REAL_ANCHOR, target_id="fastgpt", adapter_code="openkb-probe",
        rules_path=WIKI_RULES,
    )
    assert wrong_target.eligible is False
    assert any("目标不一致" in reason for reason in wrong_target.reasons)
    wrong_adapter = assess_formal_anchor(
        WIKI_DB, REAL_ANCHOR, target_id="wiki_zh", adapter_code="fg_whitebox",
        rules_path=WIKI_RULES,
    )
    assert wrong_adapter.eligible is False
    assert any("适配器不一致" in reason for reason in wrong_adapter.reasons)
    unknown = assess_formal_anchor(
        WIKI_DB, "not-a-batch", target_id="wiki_zh", adapter_code="openkb-probe",
        rules_path=WIKI_RULES,
    )
    assert unknown.kind == "unknown" and unknown.eligible is False


def test_evidence_count_is_not_enough_score_and_reference_tamper_rejected(tmp_path: Path) -> None:
    # Same evidence refs count as the real batch, but a forged metric value.
    db = _copy_db(WIKI_DB, tmp_path / "value.sqlite3")
    _execute(db, "UPDATE run_metric SET value = 0.5 WHERE run_id = 4 AND metric_code = 'recall_multi_hop'")
    forged = assess_formal_anchor(
        db, REAL_ANCHOR, target_id="wiki_zh", adapter_code="openkb-probe",
        rules_path=WIKI_RULES,
    )
    assert forged.eligible is False
    assert any("重算值" in reason for reason in forged.reasons)

    # Delete one referenced evidence row: declared refs stay 21, resolution fails.
    db2 = _copy_db(WIKI_DB, tmp_path / "missing.sqlite3")
    ref = json.loads(sqlite3.connect(db2).execute(
        "SELECT caliber_json FROM run_metric WHERE run_id=4 AND metric_code='recall_multi_hop'"
    ).fetchone()[0])["scopes"][0]["evidence_refs"][0]
    _execute(db2, "DELETE FROM evidence WHERE evidence_code = ?", (ref,))
    missing = assess_formal_anchor(
        db2, REAL_ANCHOR, target_id="wiki_zh", adapter_code="openkb-probe",
        rules_path=WIKI_RULES,
    )
    assert missing.eligible is False
    assert any("证据引用不存在" in reason for reason in missing.reasons)

    # Move the referenced evidence to another RUN: must not be accepted.
    db3 = _copy_db(WIKI_DB, tmp_path / "crossrun.sqlite3")
    _execute(db3, "UPDATE evidence SET related_run_id = 48 WHERE evidence_code = ?", (ref,))
    cross = assess_formal_anchor(
        db3, REAL_ANCHOR, target_id="wiki_zh", adapter_code="openkb-probe",
        rules_path=WIKI_RULES,
    )
    assert cross.eligible is False
    assert any("不属于当前锚点 RUN" in reason for reason in cross.reasons)

    # Wrong dataset version in run_dataset.
    db4 = _copy_db(WIKI_DB, tmp_path / "version.sqlite3")
    _execute(db4, "UPDATE run_dataset SET dataset_version = 'wiki-v999' WHERE run_id = 4 AND dataset_code = 'QA-D3'")
    version = assess_formal_anchor(
        db4, REAL_ANCHOR, target_id="wiki_zh", adapter_code="openkb-probe",
        rules_path=WIKI_RULES,
    )
    assert version.eligible is False
    assert any("run_dataset" in reason for reason in version.reasons)

    # Expected corpus snapshot mismatch (FastGPT formal boundary).
    snapshot = assess_formal_anchor(
        WIKI_DB, REAL_ANCHOR, target_id="wiki_zh", adapter_code="openkb-probe",
        rules_path=WIKI_RULES,
        expected={"corpus": "deadbeef", "dataset_version": "wiki-v1"},
    )
    assert snapshot.eligible is False
    assert any("语料指纹" in reason for reason in snapshot.reasons)


@pytest.mark.skipif(not FASTGPT_DB.is_file(), reason="FastGPT historical shared DB not present")
def test_fastgpt_history_recomputes_d1_d2_d3_and_is_eligible() -> None:
    rules = ROOT / "data" / "fastgpt_e2e" / "fastgpt_recall_rules.yaml"
    assert rules.is_file(), "archived FastGPT recall rules must be present"
    t0 = assess_formal_anchor(
        FASTGPT_DB, FASTGPT_T0, target_id="fastgpt", adapter_code="fg_whitebox",
        rules_path=rules, expected=expected_snapshot_for("fastgpt"),
    )
    assert t0.eligible is True and t0.kind == "real"
    assert t0.datasets == ["QA-D1", "QA-D2", "QA-D3"]
    by_metric = {metric["metric"]: metric for metric in t0.metrics}
    assert set(by_metric) == {"recall_in_domain", "recall_cross_domain", "recall_multi_hop"}
    assert by_metric["recall_in_domain"]["recomputed_hits"] == 68
    assert by_metric["recall_cross_domain"]["recomputed_hits"] == 129
    assert by_metric["recall_multi_hop"]["recomputed_hits"] == 188
    assert all(metric["recomputed_cases"] == 220 for metric in t0.metrics)
    assert by_metric["recall_in_domain"]["recomputed_value"] == pytest.approx(68 / 220)
    assert by_metric["recall_cross_domain"]["recomputed_value"] == pytest.approx(129 / 220)
    assert by_metric["recall_multi_hop"]["recomputed_value"] == pytest.approx(188 / 220)

    t2 = assess_formal_anchor(
        FASTGPT_DB, FASTGPT_T2, target_id="fastgpt", adapter_code="fg_whitebox",
        rules_path=rules, expected=expected_snapshot_for("fastgpt"),
    )
    by_metric_t2 = {metric["metric"]: metric for metric in t2.metrics}
    assert by_metric_t2["recall_in_domain"]["recomputed_hits"] == 68
    assert by_metric_t2["recall_cross_domain"]["recomputed_hits"] == 129
    assert by_metric_t2["recall_multi_hop"]["recomputed_hits"] == 188


# ---------------------------------------------------------------------------
# Runner signature / server-side wiring
# ---------------------------------------------------------------------------


def _binding(tmp_path: Path, shared_run: str = REAL_ANCHOR) -> dict:
    retrieval = tmp_path / "retrieval.json"
    retrieval.write_text("{}", encoding="utf-8")
    return {
        "target_id": "wiki_zh",
        "adapter_id": "openkb-probe",
        "settings_path": str(WIKI_CONFIG),
        "rules_path": str(WIKI_RULES),
        "shared_path": str(WIKI_DB),
        "shared_run": shared_run,
        "retrieval_config_path": str(retrieval),
        "max_rounds": 1,
        "root": ROOT,
    }


def test_build_live_runner_accepts_override_and_stage_but_rejects_constructed(
    tmp_path: Path,
) -> None:
    runner = build_live_runner(_binding(tmp_path))
    params = inspect.signature(runner).parameters
    assert "shared_run" in params and "on_stage" in params
    assert runner.binding["shared_run"] == REAL_ANCHOR
    with pytest.raises(ConfigError) as excinfo:
        runner(
            None, run_code="RUN-X", adapter_id=1, baseline_run_id=1, level="T2",
            evidence_dir=tmp_path / "evidence",
            llm_call_limit=1, shared_run=CONSTRUCTED[0],
            on_stage=lambda *_: None,
        )
    assert getattr(excinfo.value, "error_code", "") == "LIVE_ANCHOR_INELIGIBLE"
    assert "不具备正式执行资格" in str(excinfo.value)
    # No evidence directory content was written before qualification failed.
    assert not (tmp_path / "evidence" / "live-RUN-X-incidents.sqlite").exists()


# ---------------------------------------------------------------------------
# ManagementService POST /runs guard, persistence and progress
# ---------------------------------------------------------------------------


def _fake_runner(calls: list, *, behavior: str = "complete", started=None, release=None):
    def runner(connection, *, run_code, adapter_id, baseline_run_id, level, evidence_dir,
               llm_call_limit, shared_run=None, on_stage=None):
        calls.append({
            "run_code": run_code, "shared_run": shared_run,
            "has_on_stage": callable(on_stage), "level": level,
        })
        if on_stage is not None:
            on_stage("PERCEIVING", 1, "start")
            on_stage("PERCEIVING", 1, "end")
        if started is not None:
            started.set()
        if release is not None:
            assert release.wait(timeout=20)
        if behavior == "raise":
            raise RuntimeError("runner exploded for test")
        return SimpleNamespace(
            log=SimpleNamespace(
                terminal_state=SimpleNamespace(value="COMPLETED"),
                total_cost=SimpleNamespace(llm_calls=0), stages=[],
            ),
        )
    runner.diagnostic_kind = "shared_live"
    return runner


def _service(tmp_path: Path, runner, *, async_diagnostics: bool = False):
    svc = ManagementService(tmp_path / "management.sqlite3", runner=runner,
                            async_diagnostics=async_diagnostics)
    ensure_runtime_catalog(svc.connection, root=ROOT, config_path=WIKI_CONFIG)
    svc.connection.commit()
    return svc


def _client(svc: ManagementService):
    from fastapi.testclient import TestClient

    return TestClient(create_management_app(svc))


def _post(client, shared_run, datasets=("QA-D3",), headers=None):
    return client.post(
        "/api/v1/runs",
        json={"adapter_id": "openkb-probe", "dataset_ids": list(datasets),
              "level": "T2", "shared_run": shared_run},
        headers=headers or {},
    )


def test_api_rejects_constructed_and_mismatch_without_creating_run(tmp_path: Path) -> None:
    calls: list = []
    runner = _fake_runner(calls)
    runner.binding = {
        "target_id": "wiki_zh", "adapter_id": "openkb-probe",
        "shared_path": str(WIKI_DB), "shared_run": REAL_ANCHOR,
        "rules_path": str(WIKI_RULES), "max_rounds": 1,
        "settings_path": str(WIKI_CONFIG),
    }
    svc = _service(tmp_path, runner)
    try:
        client = _client(svc)
        for code, dataset in zip(CONSTRUCTED, ("QA-D1", "QA-D2", "QA-D1")):
            resp = _post(client, code, datasets=(dataset,))
            assert resp.status_code == 409, resp.text
            body = resp.json()
            assert body["code"] == 2021
            assert body["data"]["anchor_kind"] == "constructed"
            assert any("evidence_refs" in reason for reason in body["data"]["anchor_reasons"])
        # Unknown batch and dataset scope mismatch are refused too.
        unknown = _post(client, "FORMAL-does-not-exist", datasets=("QA-D3",))
        assert unknown.status_code == 409 and unknown.json()["code"] == 2021
        wrong_scope = _post(client, REAL_ANCHOR, datasets=("QA-D1",))
        assert wrong_scope.status_code == 400 and wrong_scope.json()["code"] == 1002
        # Viewer cannot write even for the real anchor.
        viewer = _post(client, REAL_ANCHOR, headers={"X-Role": "viewer"})
        assert viewer.status_code == 403 and viewer.json()["code"] == 1004
        # None of the rejected requests created a run or called the runner.
        assert svc.connection.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0
        assert calls == []
    finally:
        svc.close()


def test_api_real_anchor_forwards_shared_run_and_stage(tmp_path: Path) -> None:
    calls: list = []
    runner = _fake_runner(calls)
    runner.binding = {
        "target_id": "wiki_zh", "adapter_id": "openkb-probe",
        "shared_path": str(WIKI_DB), "shared_run": REAL_ANCHOR,
        "rules_path": str(WIKI_RULES), "max_rounds": 1,
        "settings_path": str(WIKI_CONFIG),
    }
    svc = _service(tmp_path, runner)
    try:
        client = _client(svc)
        resp = _post(client, REAL_ANCHOR)
        assert resp.status_code == 202, resp.text
        data = resp.json()["data"]
        assert data["shared_run"] == REAL_ANCHOR and data["anchor_kind"] == "real"
        run_code = data["run_id"]
        assert calls and calls[0]["shared_run"] == REAL_ANCHOR
        assert calls[0]["has_on_stage"] is True
        detail = client.get(f"/api/v1/runs/{run_code}").json()["data"]
        assert detail["status"] == "completed"
        assert detail["shared_run"] == REAL_ANCHOR and detail["anchor_kind"] == "real"
        # live progress is released after completion; a later request is accepted.
        assert svc._live_progress == {}
        log_text = "\n".join(
            item["text"] for item in client.get(f"/api/v1/runs/{run_code}/logs").json()["data"]["items"]
        )
        assert "诊断完成 终态=COMPLETED" in log_text
        assert "启动智能体诊断" in log_text
        # Same anchor within the window is idempotent; stored anchor is exposed.
        again = _post(client, REAL_ANCHOR)
        assert again.status_code == 202 and again.json()["data"]["run_id"] == run_code
    finally:
        svc.close()


def test_failed_runner_releases_progress_and_records_failure(tmp_path: Path) -> None:
    calls: list = []
    runner = _fake_runner(calls, behavior="raise")
    runner.binding = {
        "target_id": "wiki_zh", "adapter_id": "openkb-probe",
        "shared_path": str(WIKI_DB), "shared_run": REAL_ANCHOR,
        "rules_path": str(WIKI_RULES), "max_rounds": 1,
        "settings_path": str(WIKI_CONFIG),
    }
    svc = _service(tmp_path, runner)
    try:
        client = _client(svc)
        resp = _post(client, REAL_ANCHOR)
        assert resp.status_code == 202
        run_code = resp.json()["data"]["run_id"]
        detail = client.get(f"/api/v1/runs/{run_code}").json()["data"]
        assert detail["status"] == "failed"
        assert "runner exploded" in (detail["error_message"] or "")
        assert svc._live_progress == {}
        # A failed run must not wedge future posts: the idempotent window still
        # returns the failed run (202), not a 409 concurrency error.
        nxt = _post(client, REAL_ANCHOR)
        assert nxt.status_code == 202
    finally:
        svc.close()


def test_async_run_reports_live_stage_and_blocks_concurrent_post(tmp_path: Path) -> None:
    calls: list = []
    started = threading.Event()
    release = threading.Event()
    runner = _fake_runner(calls, started=started, release=release)
    runner.binding = {
        "target_id": "wiki_zh", "adapter_id": "openkb-probe",
        "shared_path": str(WIKI_DB), "shared_run": REAL_ANCHOR,
        "rules_path": str(WIKI_RULES), "max_rounds": 1,
        "settings_path": str(WIKI_CONFIG),
    }
    svc = _service(tmp_path, runner, async_diagnostics=True)
    try:
        client = _client(svc)
        resp = _post(client, REAL_ANCHOR)
        assert resp.status_code == 202
        run_code = resp.json()["data"]["run_id"]
        assert started.wait(timeout=20), "background diagnostics did not start"
        live = client.get(f"/api/v1/runs/{run_code}").json()["data"]["live_stage"]
        assert live and live["stage"] == 1 and live["name"] == "PERCEIVING"
        assert "1" in live["stages"] and "duration_ms" in live["stages"]["1"]
        blocked = _post(client, REAL_ANCHOR)
        assert blocked.status_code == 409 and blocked.json()["code"] == 2021
        release.set()
        deadline = time.time() + 20
        while time.time() < deadline:
            detail = client.get(f"/api/v1/runs/{run_code}").json()["data"]
            if detail["status"] in ("completed", "failed"):
                break
            time.sleep(0.05)
        assert detail["status"] == "completed", detail
        assert detail["live_stage"] is None
        assert svc._live_progress == {}
        # After release the guard is open again (same anchor is idempotent).
        after = _post(client, REAL_ANCHOR)
        assert after.status_code == 202
    finally:
        release.set()
        svc.close()


def test_web_exposes_scenario_kind_and_formal_disable_guard() -> None:
    html = (ROOT / "web" / "evolution.html").read_text(encoding="utf-8")
    assert 'data-scenario-kind="real"' in html
    assert html.count('data-scenario-kind="constructed"') == 3
    assert "opt.disabled = formal && built" in html
    assert "shared_run: sharedRun" in html
    assert "renderLiveStages(run.live_stage || null, run.run_id)" in html
