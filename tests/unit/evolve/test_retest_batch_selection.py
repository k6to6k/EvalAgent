"""T2: real batch selection / identity / timeout-recovery behaviour.

Covers the two failure classes observed with the real 2026-12-23 tool runner:
* a T2 RUN writes the PUBLIC target batch and a later PRIVATE safety batch, so
  "last row" is not the target batch and a partial target metric was missed;
* tool-runner batches can carry ``tested_system=unknown`` and must be rejected
  by the repo-runner contract (or normalized only through the audited
  backfill path for an explicitly selected tool runner).
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from openkb_eval.agent_core.agent_settings import load_agent_settings
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
from openkb_eval.evolve.report_store_retest import (
    ReportStoreRetestProvider, build_report_store_retest_coordinator,
    resolve_retest_config_paths, validate_scoped_retest_config,
    validate_linked_test_profile,
)
from openkb_eval.evolve.verification_metric import (
    RetestBinding, VerificationCycle, VerificationRequest,
)

ROOT = Path(__file__).resolve().parents[3]
QA = ROOT / "eval" / "datasets" / "LOCAL-2026-EXPANDED" / "qa.jsonl"
SNAP = "snapshot:c6390efdbf7851de"
BASE_RUN = "RUN-20261220-0002"
BASE_BATCH = "baseline-batch-t2"


def _record(value: float = 0.8, *, reportable: bool = True, complete: bool = True,
            system_version: str | None = SNAP) -> dict:
    provenance = {"registry_version": "registry-v1", "scoring_version": "policy-v1",
                  "trigger_level": "T2", "material_origin": None}
    if system_version is not None:
        provenance["system_version"] = system_version
    return {
        "metric_id": "recall_in_domain", "metric_run_id": "recall_in_domain:QA-D1",
        "task_id": "fastgpt", "adapter_id": "fg_whitebox", "tested_system": "fastgpt",
        "track": "PUBLIC", "value": value, "unit": "ratio", "status": "red",
        "reason": None, "diagnostic_id": None, "record_kind": "formal",
        "confidence_interval": {"lower": value - 0.01, "upper": value + 0.01},
        "sample": {"valid_count": 220, "total_count": 220},
        "coverage": {"complete": complete, "selected_count": 220},
        "qualification": {"reportable": reportable, "reason": None},
        "datasets": [{"dataset_id": "QA-D1", "version": "ed723a175597a21a",
                      "sampling_strategy": "all", "selected_count": 220}],
        "provenance": provenance,
    }


def _payload(run_id: str, batch_id: str, *, status: str = "partial", track: str = "PUBLIC",
             tested_system: str = "fastgpt", value: float = 0.8,
             finished: str | None = None, complete: bool = True,
             system_version: str | None = SNAP) -> dict:
    # Must stay inside the request/cycle window regardless of wall-clock time:
    # tests run both early and late on the same machine day.
    if finished is None:
        finished = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    result = _record(value, complete=complete, system_version=system_version)
    result.update(track=track, tested_system=tested_system)
    return {
        "batch_id": batch_id, "scope": {"task_id": "openkb-eval", "adapter_id": "fg_whitebox",
                                        "tested_system": tested_system, "track": track},
        "status": status, "finished_at": finished, "started_at": finished,
        "results": [result],
    }


def _store(path: Path, batches: list[tuple[str, str, dict]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL)")
    conn.execute("CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
    for run_id, batch_id, payload in batches:
        conn.execute("INSERT INTO eval_batches VALUES (?,?,?)", (batch_id, "openkb-eval", json.dumps(payload)))
        conn.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (batch_id, run_id))
    conn.commit()
    conn.close()


def _request(provider: ReportStoreRetestProvider, request_id: str = "retest:t2:test") -> VerificationRequest:
    now = datetime.now(timezone.utc)
    return VerificationRequest(
        binding=RetestBinding(proposal_ref="proposal:t2-test", cycle_id="cycle:t2-test", request_id=request_id),
        cycle=VerificationCycle(cycle_id="cycle:t2-test", starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1)),
        requested_at=now - timedelta(minutes=30), scope=provider.scope, system_version=SNAP,
        source_task_id=provider.baseline_task_id, source_batch_id=provider.baseline_batch_id,
        metric_versions={"recall_in_domain": "registry-v1:policy-v1"}, is_mock=False,
    )


def _provider(tmp_path: Path, *, formal: bool = True, runner_identity: str = "flags",
              runner_script: Path | None = None, **overrides) -> ReportStoreRetestProvider:
    baseline = tmp_path / "baseline.db"
    _store(baseline, [(BASE_RUN, BASE_BATCH, _payload(BASE_RUN, BASE_BATCH, finished="2026-12-20T12:00:00+00:00"))])
    if runner_script is None:
        runner_script = tmp_path / "scripts" / "metrics_run_adapter.py"
        runner_script.parent.mkdir(parents=True, exist_ok=True)
        runner_script.write_text(
            "# fixture runner: --adapter fg_whitebox --adapter-id --target-id --base-url "
            "OPENKB_EVAL_PROBE_SERVICE_URL --metric-ids\n",
            encoding="utf-8",
        )
    kwargs = dict(
        baseline_store=baseline, baseline_task_id=BASE_RUN, baseline_batch_id=BASE_BATCH,
        baseline_system_version=SNAP, current_version=lambda: SNAP, dependency_root=tmp_path,
        adapter_config=tmp_path / "adapter.yaml", base_url="http://127.0.0.1:18110",
        qa_path=QA, dataset_id="QA-D1", dataset_version="ed723a175597a21a",
        target_id="fastgpt", adapter_id="fg_whitebox", track="PUBLIC",
        metric_ids=["recall_in_domain"], retests_dir=tmp_path / "retests",
        token_env="OPENKB_EVALAGENT_PROBE_TOKEN", runner_script=runner_script,
        runner_identity=runner_identity, formal=formal, transport="fg_whitebox",
        timeout_s=60, prefix="fastgpt",
    )
    kwargs.update(overrides)
    return ReportStoreRetestProvider(**kwargs)


def test_selects_public_partial_target_batch_over_later_private_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path)
    out = tmp_path / "out"
    public = _payload("RUN-20261223-0001", "public-batch", status="partial", value=0.3227)
    private = _payload("RUN-20261223-0001", "private-batch", status="partial", track="PRIVATE", value=0.1)
    # PUBLIC inserted first; PRIVATE is the later row and must not win.
    _store(out / "report_store.db", [("RUN-20261223-0001", "public-batch", public),
                                     ("RUN-20261223-0001", "private-batch", private)])
    req = _request(provider)
    selected, reasons = provider._select_completed(out, req, task_id="RETEST-" + "a" * 20)
    assert selected is not None, reasons
    run_id, batch_id, payload = selected
    assert (run_id, batch_id) == ("RUN-20261223-0001", "public-batch")
    assert payload["status"] == "partial"
    batch = provider._load_completed(out, request=req, task_id="RETEST-" + "a" * 20)
    assert batch is not None and batch[1] == "public-batch"


def test_incomplete_partial_target_is_rejected_with_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path)
    out = tmp_path / "out"
    payload = _payload("RUN-20261223-0001", "incomplete-batch", value=0.1, complete=False)
    _store(out / "report_store.db", [("RUN-20261223-0001", "incomplete-batch", payload)])
    req = _request(provider)
    selected, reasons = provider._select_completed(out, req, task_id="RETEST-" + "b" * 20)
    assert selected is None
    assert any("incomplete-batch" in reason for reason in reasons)


def test_unknown_identity_is_rejected_for_repo_runner_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path)
    out = tmp_path / "out"
    payload = _payload("RUN-20261223-0001", "unknown-batch", tested_system="unknown")
    payload["results"][0]["tested_system"] = "unknown"
    _store(out / "report_store.db", [("RUN-20261223-0001", "unknown-batch", payload)])
    req = _request(provider)
    selected, reasons = provider._select_completed(out, req, task_id="RETEST-" + "c" * 20)
    assert selected is None
    assert any("unknown" in reason or "目标" in reason for reason in reasons)


def test_baseline_batch_is_never_selected_as_fresh_measurement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path)
    out = tmp_path / "out"
    payload = _payload(BASE_RUN, BASE_BATCH, value=0.8)
    _store(out / "report_store.db", [(BASE_RUN, BASE_BATCH, payload)])
    req = _request(provider)
    selected, reasons = provider._select_completed(out, req, task_id="RETEST-" + "d" * 20)
    assert selected is None
    assert any("基线" in reason or "复用" in reason for reason in reasons)


def test_repo_runner_command_carries_identity_and_live_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path)
    captured: dict = {}

    def fake_run(command, **kwargs):
        captured["command"] = list(command)
        captured["env"] = dict(kwargs["env"])
        Path(command[command.index("--store") + 1]).write_bytes(b"")
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr("openkb_eval.evolve.report_store_retest.subprocess.run", fake_run)
    provider._run_metrics_runner(tmp_path / "run")
    cmd = captured["command"]
    assert cmd[cmd.index("--adapter") + 1] == "fg_whitebox"
    assert cmd[cmd.index("--adapter-id") + 1] == "fg_whitebox"
    assert cmd[cmd.index("--target-id") + 1] == "fastgpt"
    assert captured["env"]["OPENKB_EVAL_PROBE_SERVICE_URL"] == "http://127.0.0.1:18110"
    assert captured["env"]["OPENKB_EVAL_PROBE_TOKEN"] == "test-secret"
    assert captured["env"]["OPENKB_EVAL_TARGET_VERSION"] == SNAP
    assert captured["env"]["OPENKB_EVAL_AGENT_AUTO"] == "0"


def test_missing_ledger_recovers_completed_artifact_without_rerun(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path, formal=False)
    req = _request(provider, request_id="retest:t2:recover")
    # A crash after runner commit but before the ledger write leaves only the
    # deterministic request directory + real report store.
    out_dir = provider._out_dir(req.binding.request_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    _store(out_dir / "report_store.db", [
        ("RUN-20261223-0001", "recovered-batch", _payload("RUN-20261223-0001", "recovered-batch", status="partial")),
    ])
    monkeypatch.setattr(provider, "_run_metrics_runner", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not rerun")))
    task_id = provider.submit(req)
    assert task_id.startswith("RETEST-")
    batch = provider.lookup(req)
    assert batch is not None and batch.batch_id == "recovered-batch"
    row = sqlite3.connect(provider.retests_dir / "retest_ledger.sqlite3")
    row.row_factory = sqlite3.Row
    ledger = row.execute("SELECT * FROM retest_requests WHERE request_id=?", (req.binding.request_id,)).fetchone()
    assert ledger["status"] == "completed" and ledger["run_id"] == "RUN-20261223-0001"
    assert ledger["batch_id"] == "recovered-batch" and ledger["recovery_count"] == 1
    row.close()


def test_portable_config_expands_env_and_declares_version_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    tool = tmp_path / "tool"
    (tool / "eval").mkdir(parents=True)
    (tool / "eval" / "datasets").mkdir()
    shutil.copy2(QA, tool / "eval" / "datasets" / "qa.jsonl")
    _store(tool / "eval" / "report_store.db", [
        (BASE_RUN, BASE_BATCH, _payload(BASE_RUN, BASE_BATCH, finished="2026-12-20T12:00:00+00:00")),
    ])
    (tool / "scripts").mkdir()
    (tool / "scripts" / "metrics_run_adapter.py").write_text("# fixture\n", encoding="utf-8")
    # The portable config anchors repo-relative runner_script at the project
    # root (the parent of config/), so provide the repo-local runner as well.
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "metrics_run_adapter.py").write_text("# fixture\n", encoding="utf-8")
    (tool / "adapters").mkdir()
    (tool / "adapters" / "adapter.yaml").write_text("name: fixture\n", encoding="utf-8")
    monkeypatch.setenv("OPENKB_EVAL_MAIN_ROOT", str(tool))
    cfg = {
        "kind": "report_store_runner", "baseline_store": "${OPENKB_EVAL_MAIN_ROOT}/eval/report_store.db",
        "baseline_task_id": BASE_RUN, "baseline_batch_id": BASE_BATCH,
        "baseline_system_version": "unverified:fastgpt-effective-version-unavailable",
        "current_version": {"kind": "unavailable", "target_id": "fastgpt", "reason": "no controlled version read"},
        "dependency_root": "${OPENKB_EVAL_MAIN_ROOT}",
        "adapter_config": "${OPENKB_EVAL_MAIN_ROOT}/adapters/adapter.yaml",
        "qa_path": "${OPENKB_EVAL_MAIN_ROOT}/eval/datasets/qa.jsonl",
        "runner_script": "scripts/metrics_run_adapter.py", "python_executable": "",
        "retests_dir": "results/retests", "base_url": "http://127.0.0.1:18110",
        "dataset_id": "QA-D1", "target_id": "fastgpt", "adapter_id": "fg_whitebox",
        "transport": "fg_whitebox", "track": "PUBLIC", "metric_ids": ["recall_in_domain"],
        "token_env": "OPENKB_EVALAGENT_PROBE_TOKEN", "level": "T2", "formal": True,
    }
    cfg_path = tmp_path / "config" / "retest.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    resolved = resolve_retest_config_paths(cfg, config_path=cfg_path)
    assert resolved["baseline_store"].startswith(str(tool))
    assert resolved["retests_dir"].endswith("results\\retests") or resolved["retests_dir"].endswith("results/retests")
    coord = build_report_store_retest_coordinator(None, cfg_path)
    provider = coord.provider
    assert provider.current_version_is_live is False
    with pytest.raises(Exception) as exc:
        provider.current_version()
    assert "真实版本不可用" in str(exc.value)
    monkeypatch.delenv("OPENKB_EVAL_MAIN_ROOT")
    with pytest.raises(ValueError, match="OPENKB_EVAL_MAIN_ROOT"):
        build_report_store_retest_coordinator(None, cfg_path)


def _append_batch(path: Path, run_id: str, batch_id: str, payload: dict) -> None:
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO eval_batches VALUES (?,?,?)", (batch_id, "openkb-eval", json.dumps(payload)))
    conn.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (batch_id, run_id))
    conn.commit()
    conn.close()


def test_completed_request_reads_exact_ledger_batch_after_newer_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path, formal=False)
    req = _request(provider, request_id="retest:t2:exact-append")
    out_dir = provider._out_dir(req.binding.request_id)
    out_dir.mkdir(parents=True)
    original = _payload("RUN-20261223-0001", "original-batch", status="completed")
    _store(out_dir / "report_store.db", [("RUN-20261223-0001", "original-batch", original)])
    # Empty ledger -> recovery binds original-batch.
    assert provider.submit(req).startswith("RETEST-")
    conn = sqlite3.connect(provider.ledger_path)
    before = conn.execute("SELECT run_id, batch_id FROM retest_requests WHERE request_id=?", (req.binding.request_id,)).fetchone()
    conn.close()
    assert tuple(before) == ("RUN-20261223-0001", "original-batch")
    # A later, valid, same-scope batch is appended after completion.
    newer = _payload("RUN-20261223-0002", "newer-batch", status="completed", value=0.9)
    _append_batch(out_dir / "report_store.db", "RUN-20261223-0002", "newer-batch", newer)
    batch = provider.lookup(req)
    assert batch is not None and batch.batch_id == "original-batch"
    assert provider.submit(req).startswith("RETEST-")  # replay still uses exact batch, no rerun
    batch2 = provider.lookup(req)
    assert batch2 is not None and batch2.batch_id == "original-batch"
    conn = sqlite3.connect(provider.ledger_path)
    after = conn.execute("SELECT run_id, batch_id FROM retest_requests WHERE request_id=?", (req.binding.request_id,)).fetchone()
    conn.close()
    assert tuple(after) == ("RUN-20261223-0001", "original-batch")


def test_completed_ledger_with_original_batch_removed_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path, formal=False)
    req = _request(provider, request_id="retest:t2:exact-missing")
    out_dir = provider._out_dir(req.binding.request_id)
    out_dir.mkdir(parents=True)
    _store(out_dir / "report_store.db", [
        ("RUN-20261223-0001", "original-batch", _payload("RUN-20261223-0001", "original-batch", status="completed")),
    ])
    assert provider.submit(req).startswith("RETEST-")
    conn = sqlite3.connect(out_dir / "report_store.db")
    conn.execute("DELETE FROM eval_batches WHERE batch_id='original-batch'")
    conn.execute("DELETE FROM eval_batch_runs WHERE batch_id='original-batch'")
    conn.commit()
    conn.close()
    _append_batch(
        out_dir / "report_store.db", "RUN-20261223-0002", "newer-batch",
        _payload("RUN-20261223-0002", "newer-batch", status="completed", value=0.9),
    )
    with pytest.raises(ProposalLifecycleError, match="RUN/批次不一致"):
        provider.lookup(req)


def _write_invocations(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )


def test_multiple_usable_batches_resolved_by_runner_invocation_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ledger lost its identity: two completed batches, one request run log.

    The newest batch belongs to the newest successful runner invocation; the
    request's own invocation evidence identifies it without running again.
    """
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path, formal=False)
    req = _request(provider, request_id="retest:t2:ambiguous-evidence")
    out_dir = provider._out_dir(req.binding.request_id)
    out_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc)
    old_finished = now - timedelta(minutes=12)
    new_finished = now - timedelta(minutes=5)
    _store(out_dir / "report_store.db", [
        ("RUN-20261223-0001", "older-batch",
         _payload("RUN-20261223-0001", "older-batch", status="completed",
                  finished=old_finished.isoformat())),
        ("RUN-20261223-0002", "newer-batch",
         _payload("RUN-20261223-0002", "newer-batch", status="completed",
                  value=0.9, finished=new_finished.isoformat())),
    ])
    _write_invocations(out_dir / "runner_invocations.jsonl", [
        {"seq": 1, "at": (old_finished - timedelta(minutes=3)).isoformat(),
         "duration_s": 120, "returncode": 0, "timed_out": False, "store_exists": True},
        {"seq": 2, "at": (new_finished - timedelta(minutes=3)).isoformat(),
         "duration_s": 120, "returncode": 0, "timed_out": False, "store_exists": True},
    ])
    monkeypatch.setattr(
        provider, "_run_metrics_runner",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not rerun")),
    )
    assert provider.submit(req).startswith("RETEST-")
    batch = provider.lookup(req)
    assert batch is not None
    assert batch.batch_id == "newer-batch"
    assert batch.task_id == provider._task_id(req.binding.request_id)
    conn = sqlite3.connect(provider.ledger_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM retest_requests WHERE request_id=?", (req.binding.request_id,),
    ).fetchone()
    conn.close()
    assert row is not None
    assert (row["status"], row["run_id"], row["batch_id"]) == (
        "completed", "RUN-20261223-0002", "newer-batch",
    )
    assert row["recovery_count"] == 1 and row["recovered_from"] == "missing_ledger"


def test_multiple_usable_batches_without_request_evidence_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No invocation log: never guess the newest batch and never re-run."""
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path, formal=False)
    req = _request(provider, request_id="retest:t2:ambiguous-no-evidence")
    out_dir = provider._out_dir(req.binding.request_id)
    out_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc)
    _store(out_dir / "report_store.db", [
        ("RUN-20261223-0001", "older-batch",
         _payload("RUN-20261223-0001", "older-batch", status="completed",
                  finished=(now - timedelta(minutes=12)).isoformat())),
        ("RUN-20261223-0002", "newer-batch",
         _payload("RUN-20261223-0002", "newer-batch", status="completed",
                  value=0.9, finished=(now - timedelta(minutes=5)).isoformat())),
    ])
    monkeypatch.setattr(
        provider, "_run_metrics_runner",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not rerun")),
    )
    with pytest.raises(ProposalLifecycleError) as caught:
        provider.submit(req)
    assert caught.value.error_code == "RETEST_RECOVERY_AMBIGUOUS"
    assert "恢复歧义" in str(caught.value)
    assert "older-batch" in str(caught.value) and "newer-batch" in str(caught.value)
    # Fail-closed: no completed row was invented and no runner was launched.
    conn = sqlite3.connect(provider.ledger_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM retest_requests WHERE request_id=?", (req.binding.request_id,),
    ).fetchone()
    conn.close()
    assert row is None


def test_multiple_usable_batches_matching_one_invocation_are_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One invocation window containing two usable batches is still ambiguity."""
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path, formal=False)
    req = _request(provider, request_id="retest:t2:ambiguous-same-window")
    out_dir = provider._out_dir(req.binding.request_id)
    out_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc)
    first = now - timedelta(minutes=6)
    second = now - timedelta(minutes=4)
    _store(out_dir / "report_store.db", [
        ("RUN-20261223-0001", "first-batch",
         _payload("RUN-20261223-0001", "first-batch", status="completed",
                  finished=first.isoformat())),
        ("RUN-20261223-0002", "second-batch",
         _payload("RUN-20261223-0002", "second-batch", status="completed",
                  value=0.9, finished=second.isoformat())),
    ])
    _write_invocations(out_dir / "runner_invocations.jsonl", [
        {"seq": 1, "at": (now - timedelta(minutes=10)).isoformat(),
         "duration_s": 600, "returncode": 0, "timed_out": False, "store_exists": True},
    ])
    monkeypatch.setattr(
        provider, "_run_metrics_runner",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not rerun")),
    )
    task_id = "RETEST-" + "e" * 20
    selected, reasons = provider._select_completed(out_dir, req, task_id=task_id)
    assert selected is None, selected
    assert any("恢复歧义" in reason and "同时匹配多个候选" in reason for reason in reasons), reasons
    with pytest.raises(ProposalLifecycleError) as caught:
        provider.submit(req)
    assert caught.value.error_code == "RETEST_RECOVERY_AMBIGUOUS"
    assert "同时匹配多个候选" in str(caught.value)


def test_runner_command_passes_locked_metric_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path, formal=False, runner_metric_ids=("recall_in_domain",))
    captured: dict = {}

    def fake_run(command, **kwargs):
        captured["command"] = list(command)
        Path(command[command.index("--store") + 1]).write_bytes(b"")
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr("openkb_eval.evolve.report_store_retest.subprocess.run", fake_run)
    provider._run_metrics_runner(tmp_path / "run")
    cmd = captured["command"]
    assert cmd[cmd.index("--metric-ids") + 1] == "recall_in_domain"
    assert cmd[cmd.index("--adapter-id") + 1] == "fg_whitebox"


def test_runner_without_metric_filter_support_is_rejected_before_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    legacy = tmp_path / "legacy_runner.py"
    legacy.write_text(
        "# legacy: --adapter fg_whitebox --adapter-id --target-id OPENKB_EVAL_PROBE_SERVICE_URL\n",
        encoding="utf-8",
    )
    provider = _provider(
        tmp_path, formal=False, runner_script=legacy, runner_metric_ids=("recall_in_domain",),
    )
    with pytest.raises(ProposalLifecycleError, match="不支持 --metric-ids"):
        provider._run_metrics_runner(tmp_path / "run")


def test_scoped_retest_scheme_two_is_opt_in_until_authorized() -> None:
    # Default / whole-batch config is allowed.
    validate_scoped_retest_config({})
    validate_scoped_retest_config({"runner_metric_ids": []})
    # Scheme 2 (locked-scope real completed) must not silently become policy.
    # A's 2026-12-24 reply confirms dev/merge/linked-test; formal production
    # enablement still needs separate authorization (approved=true).
    with pytest.raises(ValueError, match="方案二.*正式启用未获独立授权"):
        validate_scoped_retest_config({"runner_metric_ids": ["recall_in_domain"]})
    with pytest.raises(ValueError, match="方案二.*正式启用未获独立授权"):
        validate_scoped_retest_config({
            "runner_metric_ids": ["recall_in_domain"],
            "scoped_retest_authorization": {"approved": False},
        })
    # Explicit linked-test approval (approved=true) opens only the scoped retest
    # path; it does not itself grant formal production enablement.
    validate_scoped_retest_config({
        "runner_metric_ids": ["recall_in_domain"],
        "scoped_retest_authorization": {"approved": True, "approved_by": "A-side-linked-test"},
    })


def test_retest_config_default_and_linked_test_files_are_consistent() -> None:
    # Production default must stay whole-batch / not-approved; the linked-test
    # variant must be genuinely loadable (approved=true, locked first-round
    # scope, and clearly marked linked-test-only, never a forged approver).
    default = json.loads((ROOT / "config" / "retest.json").read_text(encoding="utf-8-sig"))
    linked = json.loads((ROOT / "config" / "retest.linked_test.json").read_text(encoding="utf-8-sig"))

    assert default["runner_metric_ids"] == []
    assert default["scoped_retest_mode"] == "whole_batch"
    assert default["scoped_retest_authorization"]["approved"] is False
    assert default["scoped_retest_authorization"]["approved_by"] is None

    assert linked["runner_metric_ids"] == ["recall_in_domain"]
    auth = linked["scoped_retest_authorization"]
    assert auth["approved"] is True
    assert auth.get("linked_test_only") is True
    # approved_by must cite the real authorization source, not a fabricated person.
    assert "受控联调" in str(auth["approved_by"])
    validate_scoped_retest_config(linked)

    # 2026-12-25 baseline switch: the linked-test config now targets the new
    # fresh-package company baseline (RUN-20261224-0001 / company QA-D1 119),
    # not the deprecated HNU/old-QA-D1 220 path.  k=5 and the observation-only
    # scope live in baseline_acceptance.json.
    assert linked["target_id"] == "fastgpt_company_insurance"
    assert linked["adapter_id"] == "fg_whitebox_company"
    assert linked["dataset_id"] == "QA-D1"
    assert linked["dataset_version"] == "7096430d542668be"
    assert linked["metric_ids"] == ["recall_in_domain"]
    assert linked["baseline_task_id"] == "RUN-20261224-0001"
    assert linked["baseline_batch_id"] == "11dadfa2a1324bb387b3d7be9dad9dea"


def test_linked_test_config_is_isolated_to_controlled_profile() -> None:
    """linked_test_only approval must not open the formal production profile."""
    linked = json.loads((ROOT / "config" / "retest.linked_test.json").read_text(encoding="utf-8-sig"))
    validate_scoped_retest_config(linked)
    validate_linked_test_profile(linked, profile="isolated")
    with pytest.raises(ValueError, match="仅限受控联调"):
        validate_linked_test_profile(linked, profile="formal")


def test_linked_test_marker_requires_scoped_linked_mode() -> None:
    linked = json.loads((ROOT / "config" / "retest.linked_test.json").read_text(encoding="utf-8-sig"))
    wrong = dict(linked)
    wrong["scoped_retest_mode"] = "whole_batch"
    with pytest.raises(ValueError, match="scoped_linked_test"):
        validate_scoped_retest_config(wrong)


@pytest.mark.parametrize("case", [
    "wrong_dataset_version", "wrong_dataset_id", "wrong_track", "wrong_target",
    "wrong_adapter", "wrong_system_version",
])
def test_wrong_scope_candidates_are_rejected_with_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")
    provider = _provider(tmp_path, formal=True)
    req = _request(provider, request_id=f"retest:t2:{case}")
    payload = _payload("RUN-20261223-0001", f"batch-{case}", status="completed", value=0.9)
    record = payload["results"][0]
    if case == "wrong_dataset_version":
        record["datasets"][0]["version"] = "0000000000000000"
    elif case == "wrong_dataset_id":
        record["datasets"][0]["dataset_id"] = "QA-D3"
    elif case == "wrong_track":
        payload["scope"]["track"] = record["track"] = "PRIVATE"
    elif case == "wrong_target":
        payload["scope"]["tested_system"] = record["tested_system"] = "other_system"
    elif case == "wrong_adapter":
        payload["scope"]["adapter_id"] = record["adapter_id"] = "httpjson"
    elif case == "wrong_system_version":
        record["provenance"]["system_version"] = "snapshot:other-version"
    out = tmp_path / "cases" / case
    _store(out / "report_store.db", [("RUN-20261223-0001", f"batch-{case}", payload)])
    selected, reasons = provider._select_completed(out, req, task_id=req.task_id)
    assert selected is None and reasons, f"{case} unexpectedly selected: {selected}"
