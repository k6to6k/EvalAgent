"""Gain-observation configuration contract (no network; builder only)."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from openkb_eval.evolve.rollback_retest import parse_gain_settings
from openkb_eval.evolve.tools.metric_http import build_http_retest_coordinator


BASE_HTTP_CONFIG = {
    "kind": "http",
    "base_url": "http://127.0.0.1:8782/api/v1",
    "target_id": "wiki_zh",
    "adapter_id": "openkb-probe",
    "track": "PRIVATE",
    "dataset_id": "QA-D3",
    "dataset_version": "wiki-v1",
    "metric_ids": ["recall_multi_hop"],
    "baseline_task_id": "task_522374089eba4844a5d4c59cb83b9495",
    "baseline_batch_id": "43c1f5dd774c4f76a8bcbc6a24541b15",
    "baseline_version": "sha256:before",
    "current_version": {"kind": "retrieval_config", "path": "results/wiki_retrieval_config.json",
                        "target_id": "wiki_zh"},
}


def _gain_policy() -> dict:
    return {
        "thresholds": [{"metric_id": "recall_multi_hop", "direction": "increase", "min_delta": 0.05}],
        "observation_periods": 2,
        "on_gain_missed": "mark_ineffective",
        "auto_rollback": False,
    }


def _write_target(root: Path) -> None:
    target = root / "results" / "wiki_retrieval_config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({
        "multi_hop_mode": "single_shot", "per_doc_dedup": False,
        "query_decomposition": False, "rerank_enabled": False, "retrieve_top_k": 5,
    }), encoding="utf-8")


def test_parse_gain_settings_valid_and_defaults() -> None:
    policy, period, actor = parse_gain_settings({
        "gain_policy": _gain_policy(), "gain_period_s": 12, "gain_actor_id": "scheduler",
    })
    assert policy is not None
    assert policy.observation_periods == 2
    assert policy.thresholds[0].metric_id == "recall_multi_hop"
    assert policy.thresholds[0].min_delta == 0.05
    assert period == timedelta(seconds=12)
    assert actor == "scheduler"

    no_gain, default_period, default_actor = parse_gain_settings({"window_s": 30})
    assert no_gain is None
    assert default_period == timedelta(seconds=30)
    assert default_actor == "scheduler"
    with pytest.raises(ValueError):
        parse_gain_settings({"gain_policy": _gain_policy(), "gain_period_s": 0})
    with pytest.raises(ValueError):
        parse_gain_settings({"gain_policy": {"thresholds": []}, "gain_period_s": 5})


def test_http_builder_attaches_gain_policy_and_period(tmp_path: Path) -> None:
    _write_target(tmp_path)
    path = tmp_path / "retest.json"
    path.write_text(json.dumps({
        **BASE_HTTP_CONFIG, "gain_policy": _gain_policy(),
        "gain_period_s": 7.5, "gain_actor_id": "scheduler",
    }), encoding="utf-8")
    coordinator = build_http_retest_coordinator(object(), path)
    try:
        assert coordinator.gain_policy is not None
        assert coordinator.gain_policy.thresholds[0].min_delta == 0.05
        assert coordinator.gain_period == timedelta(seconds=7.5)
        assert coordinator.gain_actor_id == "scheduler"
        assert coordinator.actor_id == "executor"
    finally:
        coordinator.provider.metric.transport.client.close()


def test_http_builder_without_gain_policy_remains_rollback_only(tmp_path: Path) -> None:
    _write_target(tmp_path)
    path = tmp_path / "retest.json"
    path.write_text(json.dumps(BASE_HTTP_CONFIG), encoding="utf-8")
    coordinator = build_http_retest_coordinator(object(), path)
    try:
        assert coordinator.gain_policy is None
        assert coordinator.gain_period == timedelta(seconds=3600)
        assert coordinator.gain_actor_id == "scheduler"
    finally:
        coordinator.provider.metric.transport.client.close()
