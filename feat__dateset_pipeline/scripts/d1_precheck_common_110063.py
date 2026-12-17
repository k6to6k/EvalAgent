# -*- coding: utf-8 -*-
"""110063：D1 冻结预检统一口径（103909 门离线/运行时同构）。

差异根因（QAD1-0327 反例）：运行时 pack_runner 预检传入 target_view_text
（target_unit_ids 单元文本拼接），F4 档位检查按**单元级视图**计数
「数字+单位」锚；离线调用未传该参数，退化为 keep_chunks 整块文本（锚更
多）→ 判定不一致。

统一：本模块提供 runtime_precheck(spec, chunk_lookup)——与 pack_runner
完全同构（构建单元视图并传入 precheck_task_spec），供冻结构建器与执行
入口 preflight 共用。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    build_evidence_unit_index)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    _make_context)
from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import (  # noqa: E402
    precheck_task_spec)


def target_view_text(spec) -> str:
    """与 pack_runner._target_view_text 同构：单元文本拼接；零命中上抛。"""
    ctx = _make_context(spec)
    wanted = set(spec.target_unit_ids)
    idx = build_evidence_unit_index(ctx)
    parts = [u.text for i in idx.values() for u in i.units
             if u.unit_id in wanted]
    if not parts and wanted:
        raise ValueError(
            f"任务 {spec.task_id}: target_unit_ids 在证据索引中零命中"
            f"（{sorted(wanted)[:3]}…）——目标单元定位无效")
    return "\n".join(parts)


def runtime_precheck(spec, chunk_lookup: Callable[[str], str]):
    """统一预检入口：传 chunk_text + target_view_text（与运行时同参）。"""
    _tgt = target_view_text(spec) if spec.target_unit_ids else None
    return precheck_task_spec(
        task_id=spec.task_id,
        knowledge_point=spec.knowledge_point,
        angle=spec.angle,
        keep_chunks=spec.keep_chunks,
        restriction_chunks=spec.restriction_chunks,
        contextual_chunks=spec.contextual_chunks,
        target_unit_ids=spec.target_unit_ids,
        chunk_text=chunk_lookup,
        target_view_text=_tgt)
