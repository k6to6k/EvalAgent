"""U6: consume plugin metric results / provenance / unavailable states offline."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from openkb_eval.eval_provider import EvalProvider, EvalProviderProfile
from openkb_eval.metrics.backend_results import ResultScope, to_backend_result
from openkb_eval.metrics.base import MetricResult


def _scope() -> ResultScope:
    return ResultScope(task_id="RUN-20261221-0013", adapter_id="fg_whitebox",
                       tested_system="fastgpt", track="PUBLIC")


def test_backend_result_preserves_plugin_provenance_and_unavailable_reason() -> None:
    provenance = {
        "plugin_id": "ragas", "plugin_kind": "metric_backend",
        "plugin_version": "0.4.4", "model": "deepseek-v4.1-flash",
        "embedding_model": "text-embedding-3-small", "config_hash": "abc",
    }
    observed = to_backend_result(
        MetricResult(
            metric_code="faithfulness", value=0.75, sample_size=220,
            detail={"plugin_provenance": provenance, "plugin_backend": "ragas",
                    "execution_profile": "semantic"},
        ),
        _scope(),
        execution_provenance={"execution_profile": "semantic",
                              "plugin_provenance": provenance},
    )
    assert observed["value"] == 0.75
    assert observed["provenance"]["plugin_provenance"]["plugin_id"] == "ragas"
    assert observed["provenance"]["execution_profile"] == "semantic"

    unavailable = to_backend_result(
        MetricResult(
            metric_code="faithfulness", value=None, sample_size=0,
            na_reason="插件加载失败（hhem）: 模型目录不存在",
            detail={"plugin_backend": "hhem", "plugin_load_failed": "model missing"},
        ),
        _scope(),
        execution_provenance={"execution_profile": "semantic"},
    )
    assert unavailable["value"] is None
    assert unavailable["status"] in {"na", "observation"}
    assert "插件加载失败" in str(unavailable["reason"])
    assert unavailable["qualification"]["reportable"] is False
    assert unavailable["record_kind"] == "diagnostic"
    assert unavailable["diagnostics"]["plugin_backend"] == "hhem"
    assert unavailable["diagnostics"]["plugin_load_failed"] == "model missing"


def test_eval_provider_returns_plugin_observation_and_na_without_zeroing(tmp_path: Path) -> None:
    dataset_dir = tmp_path / "dataset"
    dataset_dir.mkdir()
    qa = dataset_dir / "qa.jsonl"
    qa.write_text(
        json.dumps({"case_id": "c1", "dataset_id": "QA-D5", "question": "q"}) + "\n",
        encoding="utf-8",
    )
    import hashlib
    dataset_version = hashlib.sha256(qa.read_bytes()).hexdigest()[:16]
    store = tmp_path / "report_store.db"
    plugin_provenance = {
        "plugin_id": "ragas", "plugin_kind": "metric_backend",
        "plugin_version": "0.4.4", "model": "deepseek-v4.1-flash",
        "config_hash": "abc",
    }
    results = [{
        "metric_id": "answer_relevancy", "tested_system": "fastgpt",
        "adapter_id": "fg_whitebox", "track": "PUBLIC", "value": 0.75,
        "unit": "ratio", "status": "observation", "reason": "小样本观察值",
        "record_kind": "formal", "diagnostic_id": None,
        "sample": {"valid_count": 1, "total_count": 1},
        "coverage": {"complete": True},
        "datasets": [{"dataset_id": "QA-D5", "version": dataset_version,
                      "sampling_strategy": "all", "selected_count": 1}],
        "provenance": {"trigger_level": "T2", "plugin_provenance": plugin_provenance,
                       "execution_profile": "semantic"},
    }, {
        "metric_id": "faithfulness", "tested_system": "fastgpt",
        "adapter_id": "fg_whitebox", "track": "PUBLIC", "value": None,
        "unit": "ratio", "status": "na", "reason": "插件加载失败（hhem）",
        "record_kind": "formal", "diagnostic_id": None,
        "sample": {"valid_count": 0, "total_count": 0},
        "coverage": {"complete": True},
        "datasets": [{"dataset_id": "QA-D5", "version": dataset_version,
                      "sampling_strategy": "all", "selected_count": 1}],
        "provenance": {"trigger_level": "T2",
                       "plugin_provenance": {"plugin_id": "hhem", "available": False,
                                             "load_error": "missing model"}},
    }]
    payload = {
        "batch_id": "batch-plugin-1",
        "scope": {"tested_system": "fastgpt", "adapter_id": "fg_whitebox",
                  "track": "PUBLIC"},
        "status": "completed", "results": results,
    }
    with sqlite3.connect(store) as db:
        db.execute("CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT, payload TEXT)")
        db.execute("INSERT INTO eval_batches VALUES (?,?,?)", ("batch-plugin-1", "task-1", json.dumps(payload)))
        db.commit()

    provider = EvalProvider(EvalProviderProfile(
        target_id="fastgpt", adapter_id="fg_whitebox", track="PUBLIC",
        dataset_dir=dataset_dir, report_store=store,
    ))
    found = provider._find_result(
        metric_id="answer_relevancy", dataset_id="QA-D5",
        dataset_version=provider.dataset_version, trigger_level="T2",
        sampling={"strategy": "all"},
    )
    assert found is not None
    _, row = found
    assert row["value"] == 0.75
    assert row["provenance"]["plugin_provenance"]["plugin_id"] == "ragas"

    missing = provider._find_result(
        metric_id="faithfulness", dataset_id="QA-D5",
        dataset_version=provider.dataset_version, trigger_level="T2",
        sampling={"strategy": "all"},
    )
    assert missing is not None
    _, na_row = missing
    assert na_row["value"] is None and na_row["status"] == "na"
    assert "插件加载失败" in na_row["reason"]
    assert na_row["provenance"]["plugin_provenance"]["available"] is False
