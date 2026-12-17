"""97660-③：配置 restriction/contextual chunk 实际可见性预检回归。

- 97562 实例形态：contextual_chunks 配置存在但未列入 keep_chunks——
  [BROUGHT-IN CONTEXT] 段未生成、文本未进入 prompt，此前被静默忽略；
- 预检（构造期，零调用）：配置存在但 chunk 不在 keep → ValueError（显式移除
  或入 keep，不得静默视为已提供）；
- chunk 同时在 keep → 正常渲染并通过（正确用法——B22-N1 先例形态）；
- 复用既有构造期断言入口（_assert_task_target_in_prompt 同层），不另建框架。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402
from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    build_evidence_unit_index,
)
from openkb_eval.datasets.builder.s2_generate.generate import (  # noqa: E402
    render_units_prompt_with_map,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import TaskSpec, _make_context  # noqa: E402


def _spec(contextual: list[str]) -> TaskSpec:
    return TaskSpec(
        task_id="T97660",
        batch_dir=_BATCH,
        seed_id="SEED-000001",
        run_id="run-97660-vis",
        keep_chunks=["ins-prodA-terms-v1#c1"],
        contextual_chunks=contextual,
        knowledge_point="kp",
        angle="a",
    )


_BATCH = None


def _setup(tmp_path: Path) -> Path:
    global _BATCH
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    _BATCH = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    return _BATCH


def test_contextual_configured_but_not_in_keep_rejected(tmp_path) -> None:
    """97562 形态：contextual 不在 keep——构造期拒绝（零调用）。"""
    batch = _setup(tmp_path)
    spec = TaskSpec(
        task_id="T97660",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id="run-97660-vis",
        keep_chunks=["ins-prodA-terms-v1#c1"],
        contextual_chunks=["ins-prodA-terms-v1#c2"],
        knowledge_point="kp",
        angle="a",
    )
    with _trial_env():
        ctx = _make_context(spec)
        indexes = build_evidence_unit_index(ctx)
        with pytest.raises(ValueError, match="配置存在但未进入 prompt"):
            render_units_prompt_with_map(
                ctx,
                indexes,
                frozenset(spec.restriction_chunks),
                frozenset(spec.contextual_chunks),
                spec.knowledge_point or None,
                spec.angle or None,
                frozenset(spec.target_unit_ids) or None,
            )


def test_contextual_in_keep_passes(tmp_path) -> None:
    """正确用法（B22-N1 先例形态）：contextual 同时入 keep——正常渲染。"""
    batch = _setup(tmp_path)
    spec = TaskSpec(
        task_id="T97660",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id="run-97660-vis",
        keep_chunks=["ins-prodA-terms-v1#c1"],
        contextual_chunks=["ins-prodA-terms-v1#c1"],
        knowledge_point="kp",
        angle="a",
    )
    with _trial_env():
        ctx = _make_context(spec)
        indexes = build_evidence_unit_index(ctx)
        prompt = render_units_prompt_with_map(
            ctx,
            indexes,
            frozenset(spec.restriction_chunks),
            frozenset(spec.contextual_chunks),
            spec.knowledge_point or None,
            spec.angle or None,
            frozenset(spec.target_unit_ids) or None,
        )
    assert "kp" in prompt  # 目标可见（既有断言覆盖，此处引用不重测）


def test_no_config_no_error(tmp_path) -> None:
    """无 restriction/contextual 配置——预检零干扰（既有任务路径不变）。"""
    batch = _setup(tmp_path)
    spec = TaskSpec(
        task_id="T97660",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id="run-97660-vis",
        keep_chunks=["ins-prodA-terms-v1#c1"],
        knowledge_point="kp",
        angle="a",
    )
    with _trial_env():
        ctx = _make_context(spec)
        indexes = build_evidence_unit_index(ctx)
        prompt = render_units_prompt_with_map(
            ctx,
            indexes,
            frozenset(spec.restriction_chunks),
            frozenset(spec.contextual_chunks),
            spec.knowledge_point or None,
            spec.angle or None,
            frozenset(spec.target_unit_ids) or None,
        )
    assert prompt


def test_restriction_not_in_keep_rejected(tmp_path) -> None:
    """restriction 配置同样适用：不在 keep 即拒绝。"""
    batch = _setup(tmp_path)
    spec = TaskSpec(
        task_id="T97660",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id="run-97660-vis",
        keep_chunks=["ins-prodA-terms-v1#c1"],
        restriction_chunks=["ins-prodA-terms-v1#c2"],
        knowledge_point="kp",
        angle="a",
    )
    with _trial_env():
        ctx = _make_context(spec)
        indexes = build_evidence_unit_index(ctx)
        with pytest.raises(ValueError, match="restriction_chunk"):
            render_units_prompt_with_map(
                ctx,
                indexes,
                frozenset(spec.restriction_chunks),
                frozenset(spec.contextual_chunks),
                spec.knowledge_point or None,
                spec.angle or None,
                frozenset(spec.target_unit_ids) or None,
            )
