"""S1 报告 mode 口径单测：真实来源不得被标注为合成输入。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from openkb_eval.datasets.builder.s1_corpus.models import PipelineConfig
from openkb_eval.datasets.builder.s1_corpus.pipeline import run_s1, verify_s1_outputs
from tests.helpers.synthetic_s1 import write_demo_documents

NOW = datetime(2026, 10, 28, tzinfo=UTC)


def _config(root: Path, **overrides: object) -> PipelineConfig:
    payload: dict[str, object] = {
        "batch_id": "B-2026-10-28",
        "data_root": root,
        "scenario_mix": {"same_domain": 1.0},
        "seed_quota": 5,
        "chunk_tokens": 32,
        "overlap_tokens": 8,
        "min_quality": 0.5,
        "operator": "陈宇",
    }
    payload.update(overrides)
    return PipelineConfig.model_validate(payload)


def _write_input(path: Path) -> None:
    write_demo_documents(path)


class TestModeDefault:
    def test_default_mode_is_synthetic_local(self, tmp_path: Path) -> None:
        config = _config(tmp_path)

        assert config.mode == "synthetic_local"

    def test_default_mode_report_unchanged(self, tmp_path: Path) -> None:
        """不传 mode 时，报告措辞与历史行为完全一致（向后兼容）。"""
        input_path = tmp_path / "input.jsonl"
        _write_input(input_path)
        config = _config(tmp_path)

        artifacts = run_s1(config, input_path, now=NOW)

        assert artifacts.report.mode == "synthetic_local"
        assert artifacts.report.limitations[0] == (
            "本次仅验证本地授权合成输入，不代表真实 audit 或 BEIR 联调完成"
        )

    def test_empty_mode_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="mode 不能为空"):
            _config(tmp_path, mode="   ")


class TestRealSourceMode:
    def test_real_mode_report_marks_real_source(self, tmp_path: Path) -> None:
        input_path = tmp_path / "input.jsonl"
        _write_input(input_path)
        config = _config(tmp_path, mode="beir_public")

        artifacts = run_s1(config, input_path, now=NOW)

        assert artifacts.report.mode == "beir_public"
        first = artifacts.report.limitations[0]
        assert "真实来源" in first
        assert "beir_public" in first
        assert "合成" not in first
        # 真实批次不得沿用合成措辞
        assert "仅验证本地授权合成输入" not in first

    def test_real_mode_keeps_other_limitations(self, tmp_path: Path) -> None:
        """只改来源描述，其余能力限制必须保留，不得借机宣称达标。"""
        input_path = tmp_path / "input.jsonl"
        _write_input(input_path)
        config = _config(tmp_path, mode="beir_public")

        report = run_s1(config, input_path, now=NOW).report
        joined = "\n".join(report.limitations)

        assert "whitespace.v1" in joined
        assert "未实现 NER" in joined
        assert "未接入困惑度模型" in joined
        assert "近重复算法未实施" in joined

    def test_real_mode_outputs_pass_verify(self, tmp_path: Path) -> None:
        input_path = tmp_path / "input.jsonl"
        _write_input(input_path)
        config = _config(tmp_path, mode="beir_public")

        artifacts = run_s1(config, input_path, now=NOW)

        verify_s1_outputs(artifacts.batch_dir, config.seed_quota)
        on_disk = json.loads(
            (artifacts.batch_dir / "s1_report.json").read_text(encoding="utf-8")
        )
        assert on_disk["mode"] == "beir_public"
        assert on_disk["config_snapshot"]["mode"] == "beir_public"

    def test_mode_recorded_in_config_snapshot(self, tmp_path: Path) -> None:
        """默认值也必须进入 config_snapshot，保证下游可见该字段。"""
        input_path = tmp_path / "input.jsonl"
        _write_input(input_path)
        config = _config(tmp_path)

        report = run_s1(config, input_path, now=NOW).report

        assert report.config_snapshot.mode == "synthetic_local"
