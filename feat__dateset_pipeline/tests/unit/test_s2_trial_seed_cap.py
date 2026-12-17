"""trial 显式种子数参数化测试（需求 87751）：默认 3 条不变；显式 N 条→上限 N。

零模型调用：build 阶段不发起任何 Provider 请求。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate import trial
from tests.unit.test_s2_generation import FIXED_TS
from tests.unit.test_s2_input_adapter import make_chunk, make_seed, write_batch

LLM_ENV = {
    "OPENKB_S2_LLM_BASE_URL": "https://x.example/v1",
    "OPENKB_S2_LLM_API_KEY": "k",
    "OPENKB_S2_LLM_MODEL": "m",
}


@pytest.fixture
def env_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in LLM_ENV.items():
        monkeypatch.setenv(name, value)


def _build(tmp_path: Path, batch: Path, seed_ids=None):
    return trial.build_trial_pipeline(
        batch_dir=batch,
        output_dir=tmp_path / "out",
        existing_dirs=[tmp_path],
        seed_ids=seed_ids,
        checked_at=FIXED_TS,
    )


def test_default_remains_three(tmp_path: Path, env_llm) -> None:
    batch = write_batch(
        tmp_path,
        [make_seed(f"SEED-{i:06d}", [f"doc-{chr(97 + i)}#c1"]) for i in range(5)],
        [make_chunk(f"doc-{chr(97 + i)}#c1", f"doc-{chr(97 + i)}") for i in range(5)],
    )
    hist = tmp_path / "hist"
    hist.mkdir()
    pipeline, selected = trial.build_trial_pipeline(
        batch_dir=batch, output_dir=tmp_path / "o", existing_dirs=[hist], checked_at=FIXED_TS
    )
    assert len(selected) == trial.TRIAL_SEED_COUNT == 3  # 默认仍 3 条
    assert pipeline.max_calls == 3


def test_explicit_four_seeds_cap_four(tmp_path: Path, env_llm) -> None:
    ids = [f"SEED-{i:06d}" for i in range(1, 5)]
    batch = write_batch(
        tmp_path,
        [make_seed(s, [f"doc-{chr(97 + i)}#c1"]) for i, s in enumerate(ids)],
        [make_chunk(f"doc-{chr(97 + i)}#c1", f"doc-{chr(97 + i)}") for i in range(4)],
    )
    hist = tmp_path / "hist"
    hist.mkdir()
    pipeline, selected = trial.build_trial_pipeline(
        batch_dir=batch,
        output_dir=tmp_path / "o",
        existing_dirs=[hist],
        seed_ids=ids,
        checked_at=FIXED_TS,
    )
    assert [c.seed.seed_id for c in selected] == ids  # 4 条不被截断
    assert pipeline.max_calls == 4  # 请求上限=种子数（每种子恰 1 次）


def test_explicit_over_ten_rejected(tmp_path: Path, env_llm) -> None:
    ids = [f"SEED-{i:06d}" for i in range(1, 12)]
    batch = write_batch(
        tmp_path,
        [make_seed(s, ["doc-a#c1"]) for s in ids],
        [make_chunk("doc-a#c1", "doc-a")],
    )
    hist = tmp_path / "hist"
    hist.mkdir()
    with pytest.raises(ValueError, match="超上限"):
        trial.build_trial_pipeline(
            batch_dir=batch,
            output_dir=tmp_path / "o",
            existing_dirs=[hist],
            seed_ids=ids,
            checked_at=FIXED_TS,
        )
