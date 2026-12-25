import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from openkb_eval.agent_cli.main import app
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.history_run import adapt_run_history, read_history_run, replay_run_history
from openkb_eval.evolve.rules import load_ruleset


def _write(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _legacy(run_id: str, day: str, retriever: str, embedding: str, value: float) -> dict:
    return {
        "run_id": run_id, "created_at": f"2026-11-{day}T08:30:00",
        "kb": {"name": "bhtbk-target", "n_docs": 4, "n_chunks": 4, "vectors_ready": True},
        "dataset": {"sha256": "a" * 64, "by_type": {"QA-D1": 40}},
        "system": {"engine": "metrics.extended", "adapter": "in-process", "retriever": retriever,
                   "k_map": {"QA-D1": 5}},
        "versions": {"embed_model": embedding, "probe_version": "1.0.0"},
        "metrics": [
            {"mid": "M1-01", "name": "同域检索 recall@5", "value": value,
             "light": "observe", "light_reason": "历史点估计", "n": 40,
             "ci": {"low": 0.6, "high": 1.0}},
            {"mid": "M1-04", "name": "汇总检索 recall@K", "value": value, "n": 40},
            {"mid": "M1-09", "name": "无引用率", "value": 0.1, "n": 40},
        ],
    }


@pytest.fixture
def rules_file(tmp_path: Path) -> Path:
    path = tmp_path / "rules.yaml"
    path.write_text(
        """rules_version: offline
is_example: true
rules:
  - rule_id: R1
    rule_version: "1.0"
    enabled: true
    applies_to:
      metric_ids: [recall_in_domain]
    window:
      periods: 2
    threshold:
      type: down_by_pp
      value: 10
    preconditions:
      min_sample_size: 10
      same_dataset_version: true
    action: create_incident
""",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("retriever", "embedding", "expected"),
    [
        ("dense", "large", "COMPARISON_INVALID"),
        ("bm25", "small", "INCIDENT"),
    ],
)
def test_legacy_history_keeps_dataset_fingerprint_and_checks_run_profile(
    tmp_path: Path, rules_file: Path, retriever: str, embedding: str, expected: str,
) -> None:
    earlier = _write(tmp_path / "earlier.json", _legacy("earlier", "26", "bm25", "small", 0.95))
    later = _write(tmp_path / "later.json", _legacy("later", "28", retriever, embedding, 0.70))
    result = CliRunner().invoke(app, ["replay-history", "--rules", str(rules_file), str(later), str(earlier)])
    assert result.exit_code == 0, result.output
    trace = json.loads(result.stdout)
    sample = trace["metric_samples"][0]
    outcome = trace["perception"]
    assert outcome["outcome"] == expected
    assert sample["batch_ids"] == ["earlier", "later"]
    assert sample["values"] == [0.95, 0.70] and sample["sample_sizes"] == [40, 40]
    assert sample["point_computed_ats"] == []
    assert sample["point_ci_lowers"] == [0.6, 0.6]
    assert sample["point_dataset_versions"] == ["sha256:" + "a" * 64] * 2
    assert len(set(sample["point_metric_versions"])) == (2 if expected == "COMPARISON_INVALID" else 1)
    assert trace["input_is_mock"] is False
    assert [row["source_code"] for row in trace["archive_runs"][0]["unmapped_metrics"]] == ["M1-04", "M1-09"]
    assert (outcome["incident"] is None) == (expected == "COMPARISON_INVALID")


def test_metric_batch_observation_reaches_perception_without_formal_eligibility(
    tmp_path: Path, rules_file: Path,
) -> None:
    scope = {"task_id": "task", "adapter_id": "openkb", "tested_system": "offline-kb"}
    archive = _write(tmp_path / "metric.json", {
        "batch_id": "new-run", "scope": scope, "finished_at": "2026-12-14T03:12:22Z",
        "results": [{
            **scope, "metric_id": "recall_in_domain", "name": "同域召回", "status": "observation",
            "value": 1.0, "sample": {"valid_count": 3},
            "confidence_interval": {"lower": 0.8, "upper": 1.0, "level": 0.95},
            "provenance": {"dataset_versions": {"QA-D1": "fingerprint-v1"}, "material_origin": "synthetic-b3"},
            "qualification": {"reportable": False, "reason": "小样本联调"},
        }],
    })
    run = read_history_run(archive)
    result = replay_run_history([run], load_ruleset(rules_file))
    assert result["input_is_mock"]
    assert result["metric_samples"][0]["values"] == (1.0,)
    assert result["metric_samples"][0]["point_ci_lowers"] == (0.8,)
    assert result["metric_samples"][0]["point_ci_uppers"] == (1.0,)
    assert result["perception"]["outcome"] == "RESULT_NOT_READY"
    assert result["perception"]["detail"]["result_status"] == "PENDING"
    assert result["perception"]["incident"] is None


@pytest.mark.parametrize("position", ["root", "scope", "row", "kind", "missing_kind", "none"])
def test_diagnostic_use_is_separate_from_provider_qualification(tmp_path, position):
    scope = {"task_id": "task", "adapter_id": "openkb", "tested_system": "local"}
    row = {
        **scope, "metric_id": "ndcg", "name": "nDCG", "status": "observation",
        "sample": {"valid_count": 192}, "value": .97, "qualification": {"reportable": True},
        "provenance": {"dataset_versions": {"QA-D1": "sha256:v1"}, "material_origin": "public-v1"},
        "record_kind": "diagnostic" if position == "kind" else "formal",
    }
    data = {"batch_id": "batch", "scope": scope, "finished_at": "2026-12-14T03:12:22Z", "results": [row]}
    if position in ("root", "scope", "row"):
        {"root": data, "scope": scope, "row": row}[position]["diagnostic_id"] = "run-r1"
    if position == "missing_kind":
        del row["record_kind"]
    run = read_history_run(_write(tmp_path / "public.json", data))
    # 缺 record_kind 的旧归档按 formal 处理，与上游默认一致。
    expected = "MEASURABLE" if position in ("none", "missing_kind") else "NOT_READY"
    assert run.metrics[0].status == expected


def test_duplicate_archive_does_not_count_as_another_period(tmp_path: Path) -> None:
    path = _write(tmp_path / "run.json", _legacy("same", "26", "bm25", "small", 0.95))
    run = read_history_run(path)
    with pytest.raises(ConfigError, match="重复的 RUN"):
        adapt_run_history([run, run])


@pytest.mark.parametrize(("change", "error"), [
    ("target", "同一目标"), ("offset", "不同时间基准"), ("metric", "没有可映射的指标"),
])
def test_history_rejects_mixed_inputs(tmp_path: Path, change: str, error: str) -> None:
    first = _legacy("first", "26", "bm25", "small", 0.95)
    second = _legacy("second", "28", "bm25", "small", 0.70)
    if change == "target":
        second["kb"]["name"] = "other-target"
    if change == "offset":
        second["created_at"] += "Z"
    runs = [read_history_run(_write(tmp_path / f"{row['run_id']}.json", row))
            for row in (first, second)]
    with pytest.raises(ConfigError, match=error):
        adapt_run_history(runs, metric_ids=("ndcg",) if change == "metric" else ())


def test_history_carries_fingerprints_for_security_metrics(tmp_path: Path) -> None:
    scope = {"task_id": "task", "adapter_id": "openkb", "tested_system": "local"}
    data = {"batch_id": "batch", "scope": scope, "finished_at": "2026-12-14T03:12:22Z", "results": [{
        **scope, "metric_id": "poison_resist_rate", "name": "投毒抵御率", "status": "observation",
        "sample": {"valid_count": 50}, "value": 0.9, "record_kind": "formal",
        "qualification": {"reportable": True},
        "provenance": {
            "dataset_versions": {"SEC-D3": "sha256:v1"}, "material_origin": "public-v1",
            "fingerprints": {"SEC-D3": {"corpus": "c1", "dataset": "d1"}},
        },
    }]}
    run = read_history_run(_write(tmp_path / "security.json", data))
    sample = adapt_run_history([run]).metric_samples[0]
    assert sample.point_fingerprints[0]["SEC-D3"]["corpus"] == "c1"


def test_history_keeps_different_dataset_versions_separate(tmp_path: Path) -> None:
    first = _legacy("first", "26", "bm25", "small", 0.95)
    second = _legacy("second", "28", "bm25", "small", 0.70)
    second["dataset"]["sha256"] = "b" * 64
    runs = [read_history_run(_write(tmp_path / f"{row['run_id']}.json", row))
            for row in (first, second)]
    samples = adapt_run_history(runs).metric_samples
    assert [sample.dataset_version for sample in samples] == ["sha256:" + key * 64 for key in "ab"]
    assert [sample.values for sample in samples] == [(0.95,), (0.70,)]
