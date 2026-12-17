"""S1 CLI 与 Makefile 集成验证；不访问网络或真实系统。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from openkb_eval.datasets.builder.errors import QualityGateError
from openkb_eval.datasets.builder.io import read_json
from openkb_eval.datasets.builder.s1_corpus.cli import _verify_or_mark_failed, main
from openkb_eval.datasets.builder.s1_corpus.config import load_pipeline_config
from openkb_eval.datasets.builder.s1_corpus.tatqa_adapter import convert_file
from tests.helpers.synthetic_s1 import write_demo_documents


def _prepare_repo(tmp_path: Path, repo_root: Path) -> None:
    source_root = Path(__file__).resolve().parents[2]
    repo_root.mkdir()
    shutil.copytree(source_root / "configs", repo_root / "configs")
    shutil.copy(source_root / "Makefile", repo_root / "Makefile")
    config_path = repo_root / "configs/scenario_mix.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["data_root"] = str(repo_root / "run")
    config_path.write_text(
        yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (repo_root / "benchmarks/corpus/synthetic").mkdir(parents=True, exist_ok=True)
    write_demo_documents(repo_root / "benchmarks/corpus/synthetic/synthetic_s1_demo.jsonl")


def test_cli_returns_success_and_writes_four_artifacts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _prepare_repo(tmp_path, repo)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "openkb_eval.datasets.builder.s1_corpus.cli",
            "--repo-root",
            str(repo),
            "--run",
            "B-2026-10-27",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "batch=B-2026-10-27" in result.stdout
    assert "seeds=10" in result.stdout
    assert (repo / "run/corpus_pool/B-2026-10-27/s1_report.json").is_file()
    state = read_json(repo / "run/_meta/batch_state.json")
    assert state["batches"]["B-2026-10-27"]["status"] == "s1_completed"


def test_cli_tatqa_paragraph_markers_pass_readback(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _prepare_repo(tmp_path, repo)
    source = Path(__file__).resolve().parents[2] / "benchmarks/tatqa_raw/tatqa_dataset_train.json"
    if not source.is_file():
        pytest.skip("官方 TAT-QA 固定快照未随开源代码仓分发")
    input_path = repo / "benchmarks/corpus/public/tatqa_full_50_fixed.jsonl"
    convert_file(source, input_path, limit=50, snapshot_at=datetime(2026, 10, 30, tzinfo=UTC))
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "openkb_eval.datasets.builder.s1_corpus.cli",
            "--repo-root",
            str(repo),
            "--config",
            "configs/tatqa_real_s1.yaml",
            "--input",
            "benchmarks/corpus/public/tatqa_full_50_fixed.jsonl",
            "--run",
            "B-2026-11-20",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    state = read_json(repo / "run/_meta/batch_state.json")
    assert state["batches"]["B-2026-11-20"]["status"] == "s1_completed"


def test_cli_invalid_batch_returns_nonzero(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _prepare_repo(tmp_path, repo)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "openkb_eval.datasets.builder.s1_corpus.cli",
            "--repo-root",
            str(repo),
            "--run",
            "not-a-batch",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "S1 失败" in result.stderr
    assert not (repo / "run/_meta/batch_state.json").exists()


def test_make_s1_runs_from_repository_root(tmp_path: Path) -> None:
    make_executable = shutil.which("make")
    if make_executable is None:
        candidate = Path(sys.executable).parent.parent / "tools/gnu-make/bin/make"
        if candidate.is_file():
            make_executable = str(candidate)
    if make_executable is None:
        pytest.skip("当前环境没有 GNU Make；安装态 CLI 已由其他集成用例覆盖")
    repo = tmp_path / "repo"
    _prepare_repo(tmp_path, repo)
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [make_executable, "-C", str(repo), "s1", "RUN=B-2026-10-28", f"PYTHON={sys.executable}"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "batch=B-2026-10-28" in result.stdout
    assert (repo / "run/corpus_pool/B-2026-10-28/seed_queue.jsonl").is_file()


def test_cli_readback_error_marks_batch_failed_without_masking_cause(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _prepare_repo(tmp_path, repo)
    input_path = repo / "benchmarks/corpus/synthetic/synthetic_s1_demo.jsonl"
    with patch(
        "openkb_eval.datasets.builder.s1_corpus.cli.verify_s1_outputs",
        side_effect=ValueError("injected_readback_failure"),
    ):
        result = main(
            [
                "--repo-root",
                str(repo),
                "--input",
                str(input_path),
                "--run",
                "B-2026-11-21",
            ]
        )
    assert result == 2
    state = read_json(repo / "run/_meta/batch_state.json")
    record = state["batches"]["B-2026-11-21"]
    assert record["status"] == "s1_failed"
    assert record["stages"]["S1"]["failure_code"] == "S1_READBACK_REJECTED"
    assert [event["to_status"] for event in record["history"]][-2:] == [
        "s1_completed",
        "s1_failed",
    ]


def test_cli_readback_error_preserves_original_exception_as_cause(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _prepare_repo(tmp_path, repo)
    input_path = repo / "benchmarks/corpus/synthetic/synthetic_s1_demo.jsonl"
    with patch(
        "openkb_eval.datasets.builder.s1_corpus.cli.verify_s1_outputs",
        side_effect=ValueError("injected_readback_failure"),
    ):
        config = load_pipeline_config(repo / "configs/scenario_mix.yaml", repo, "B-2026-11-21")
        with pytest.raises(QualityGateError, match="回读校验") as caught:
            _verify_or_mark_failed(config, input_path)
    assert isinstance(caught.value.__cause__, ValueError)
    assert str(caught.value.__cause__) == "injected_readback_failure"
    state = read_json(repo / "run/_meta/batch_state.json")
    assert state["batches"]["B-2026-11-21"]["status"] == "s1_failed"
