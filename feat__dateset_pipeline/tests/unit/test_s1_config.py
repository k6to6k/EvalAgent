"""S1 YAML 配置加载测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.datasets.builder.errors import ConfigurationError
from openkb_eval.datasets.builder.s1_corpus.config import load_pipeline_config

VALID = """
schema_version: "1.0"
batch_id: B-2026-10-26
data_root: data
scenario_mix:
  same_domain: 1.0
seed_quota: 10
chunk_tokens: 32
overlap_tokens: 8
min_quality: 0.5
operator: 陈宇
"""


def test_load_config_resolves_repo_relative_data_root_and_batch_override(tmp_path: Path) -> None:
    path = tmp_path / "scenario.yaml"
    path.write_text(VALID, encoding="utf-8")
    config = load_pipeline_config(path, tmp_path, "B-2026-10-27")
    assert config.batch_id == "B-2026-10-27"
    assert config.data_root == tmp_path / "data"
    assert config.scenario_mix == {"same_domain": 1.0}
    assert config.seed_quota == 10
    assert config.tokenizer == "whitespace.v1"


@pytest.mark.parametrize(
    "content",
    [
        "- not-a-mapping\n",
        "batch_id: B-2026-10-26\nunknown: true\n",
        "scenario_mix: {same_domain: 0.5, cross_domain: 0.4}\n",
        "batch_id: ../escape\n",
        "scenario_mix: {same_domain: 1.0}\nchunk_tokens: 8\noverlap_tokens: 8\n",
        "scenario_mix: {same_domain: 1.0}\npii_enabled: false\n",
        "scenario_mix: {same_domain: 1.0}\ntokenizer: unregistered-model\n",
        "batch_id: [\n",
    ],
)
def test_invalid_config_is_rejected(tmp_path: Path, content: str) -> None:
    path = tmp_path / "invalid.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigurationError):
        load_pipeline_config(path, tmp_path)


def test_missing_config_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        load_pipeline_config(tmp_path / "missing.yaml", tmp_path)
