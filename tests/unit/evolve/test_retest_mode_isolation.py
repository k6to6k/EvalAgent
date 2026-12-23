import hashlib
from pathlib import Path

import pytest

from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider


def _provider(tmp_path: Path, **overrides):
    # Constructor validates that the configured local fixture paths exist.
    (tmp_path / "baseline.db").write_bytes(b"fixture")
    (tmp_path / "adapter.yaml").write_text("name: fixture\n", encoding="utf-8")
    (tmp_path / "qa.jsonl").write_text('{"case_id":"c1"}\n', encoding="utf-8")
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "metrics_run_adapter.py").write_text("# fixture\n", encoding="utf-8")
    qa_version = hashlib.sha256((tmp_path / "qa.jsonl").read_bytes()).hexdigest()[:16]
    kwargs = dict(
        baseline_store=tmp_path / "baseline.db",
        baseline_task_id="RUN-20261220-0001",
        baseline_batch_id="b" * 32,
        baseline_system_version="sha256:baseline",
        current_version=lambda: "sha256:current",
        dependency_root=tmp_path,
        adapter_config=tmp_path / "adapter.yaml",
        base_url="http://127.0.0.1:1",
        qa_path=tmp_path / "qa.jsonl",
        dataset_id="QA-D3",
        dataset_version=qa_version,
        target_id="wiki_zh",
        adapter_id="openkb-probe",
        track="PRIVATE",
        metric_ids=["recall_multi_hop"],
        retests_dir=tmp_path / "retests",
        formal=True,
        allow_unreportable=False,
    )
    kwargs.update(overrides)
    return ReportStoreRetestProvider(**kwargs)


def test_formal_mode_rejects_allow_unreportable(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="allow_unreportable"):
        _provider(tmp_path, formal=True, allow_unreportable=True)


def test_mechanism_mode_requires_explicit_formal_false(tmp_path: Path) -> None:
    provider = _provider(tmp_path, formal=False, allow_unreportable=True)
    assert provider.formal is False
    assert provider.allow_unreportable is True
    default_provider = _provider(tmp_path)
    assert default_provider.formal is True
    assert default_provider.allow_unreportable is False
