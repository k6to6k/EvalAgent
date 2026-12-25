"""P0: one five-stage Runner, online client wiring and offline batch provenance."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from types import SimpleNamespace

import pytest

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import PerceptionOutcome
from openkb_eval.evolve.demo import main, run_demo
from openkb_eval.evolve.mock_replay import MockPlanningClient
from openkb_eval.evolve.replay_input import load_replay_sample


def _batch(tmp_path: Path, status: str = "MEASURABLE") -> tuple[Path, Path]:
    q = tmp_path / "qa.jsonl"
    q.write_bytes(b'{"question":"test only"}\r\n')
    r = tmp_path / "RUN.json"
    r.write_text(json.dumps({
        "run_id": "RUN-20261207-0001", "created_at": "2026-12-07T23:50:23",
        "kb": {"name": "hnu_grad"},
        "dataset": {"sha256": hashlib.sha256(q.read_bytes()).hexdigest(), "n": 44},
        "metrics": [{"mid": "M1-02", "value": 0.7692 if status == "MEASURABLE" else None,
                     "n": 13, "status": status,
                     "na_reason": "source supplied reason" if status == "N_A" else None,
                     "ci": {"low": 0.5308, "high": 1.0} if status == "MEASURABLE" else None}],
    }), encoding="utf-8")
    return r, q


def test_replay_uses_raw_fingerprint_and_does_not_invent_version(tmp_path: Path) -> None:
    r, q = _batch(tmp_path)
    replay = load_replay_sample(r, q, "M1-02").perception_input
    sample = replay.metric_samples[0]
    assert sample.metric_id == "recall_cross_domain"
    assert sample.sample_sizes == (13,)
    assert sample.dataset_version == "UNVERIFIED" and sample.metric_version is None
    assert sample.point_computed_ats == (None,)
    assert sample.batch_ids == ("RUN-20261207-0001",)
    assert sample.point_ci_lowers == (0.5308,)
    result = run_demo(replay_input=replay, mock=True)
    assert result.log.sources is not None and result.log.sources.perception_input == "replay"
    assert result.log.perception is not None
    assert result.log.perception.outcome is PerceptionOutcome.INSUFFICIENT_SAMPLE
    assert [record.stage.value for record in result.log.stages] == ["PERCEIVING"]
    assert result.log.total_cost.llm_calls == 0 and result.context.recipe is None
    q.write_bytes(q.read_bytes().replace(b"\r\n", b"\n"))
    with pytest.raises(ConfigError, match="指纹"):
        load_replay_sample(r, q, "M1-02")


def test_replay_keeps_na_distinct_from_zero_and_exports(tmp_path: Path) -> None:
    r, q = _batch(tmp_path, "N_A")
    destination = tmp_path / "replay.json"
    result = main(["--replay-run", str(r), "--replay-questions", str(q),
                   "--replay-metric", "M1-02", "--result-json", str(destination), "--mock"])
    # This fixture intentionally has no valid observation; validation still produces a record.
    assert result == 2
    data = json.loads(destination.read_text(encoding="utf-8"))
    assert data["replay"]["value"] is None and data["replay"]["status"] == "N_A"
    assert data["replay"]["outcome"] == "RESULT_NOT_READY"
    assert data["replay"]["batch_created_at"] == "2026-12-07T23:50:23"
    assert data["replay"]["dataset_sha256"] == hashlib.sha256(q.read_bytes()).hexdigest()
    assert data["sources"]["llm"] == "not_used"
    assert data["calls"]["llm_calls"] == 0


def test_online_entry_shares_client_and_ledger_and_does_not_write_proposals(
    monkeypatch: pytest.MonkeyPatch, scenario: dict[str, Any],
) -> None:
    from openkb_eval.evolve import demo

    # This tests wiring, not network connectivity. Only the opt-in live check uses real credentials.
    monkeypatch.setattr(demo, "load_env_file", lambda *_: False)
    monkeypatch.setattr(demo, "build_llm_config", lambda _: SimpleNamespace(base_url="https://fake-wiring.local/v1"))
    client = MockPlanningClient(scenario, run_id="RUN-MIXED")
    budgets = []
    tasks = []
    closed = []

    class FakeClient:
        model_name = "fake-wiring"

        def __init__(self, _: object) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *exc: object) -> None:
            closed.append(True)

        def complete(self, request: Any, budget: Any) -> Any:
            budgets.append(budget)
            tasks.append(request.task)
            return client.complete(request, budget)

    monkeypatch.setattr("openkb_eval.evolve.llm.openai_compat.OpenAICompatClient", FakeClient)
    result = run_demo(online_model=True, run_id="RUN-MIXED")
    assert result.log.terminal_state.value == "COMPLETED"
    assert len(result.log.stages) == 5 and len(set(tasks)) == 2
    assert len(budgets) == 2 and all(b is result.context.budget for b in budgets)
    assert closed == [True]
    assert result.log.sources is not None and result.log.sources.llm == "online"
    assert result.log.sources.probe == "mock" and result.log.mock_boundary.persistence
    assert result.log.total_cost.llm_calls == 2
    assert all(p.status.value == "PENDING" for p in result.context.queued_proposals)
    with pytest.raises(ConfigError, match="内存存储"):
        run_demo(online_model=True, run_db="must-not-be-created.sqlite")


def test_online_rejects_placeholder_before_constructing_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from openkb_eval.evolve import demo

    monkeypatch.setattr(demo, "load_env_file", lambda *_: False)
    monkeypatch.setattr(demo, "build_llm_config",
                        lambda _: SimpleNamespace(base_url="https://your-model.example.com/v1"))
    with pytest.raises(ConfigError, match="示例域名"):
        run_demo(online_model=True)
