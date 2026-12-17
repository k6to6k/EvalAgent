"""94895-③④：pack_runner 恢复链路补齐——完整响应恢复 + 跨任务预算累计。

restore_from_response(run_dir, spec)：调用后、候选落盘前中断的 run，若
provider_calls.jsonl 已保存**完整**响应（finish_reason/usage/raw_response 三
要素齐），则离线从该响应重建产物（走同一解析/校验/编号/去重/落盘路径），
新增 provider 调用为 0；响应不完整或无保存 → 返回 {"action": "PAUSE"}，
不盲重试。恢复完成后账本标 RESUMED_FROM_RESPONSE 并继承已消耗 usage。

run_batch 预算口径（④核实）：ledger.usage_total 为**批级累计**（落盘于
task_ledger.json），恢复重跑时 load_or_init_ledger 原样载入——已 DONE 任务
的 usage 不重置、不重复计；BUDGET_STOPPED 判定用累计值对比 cap。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config
from openkb_eval.datasets.builder.s2_generate.generate import (
    GenerationPipeline,
    build_dedup_registry,
    scan_allocated_case_ids,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (
    TaskSpec,
    _apply_settlement,
    _make_context,
    _write_ledger,
    settle_ledger_usage,
    settle_task_usage_from_disk,
)


def _load_calls(run_dir: Path) -> list[dict[str, Any]]:
    p = run_dir / "provider_calls.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _response_complete(call: dict[str, Any]) -> bool:
    """完整响应三要素：raw_response 非空 + usage 齐全 + finish_reason 已记。"""
    raw = call.get("raw_response")
    usage = call.get("usage")
    finish = call.get("finish_reason")
    return bool(isinstance(raw, str) and raw.strip()) and isinstance(usage, dict) and bool(finish)


class _ReplayProvider:
    """响应重放替身：按已保存响应顺序返回，不产生真实调用（calls 计 0 次新调用）。"""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.replayed = 0

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        raw = self._responses[self.replayed] if self.replayed < len(self._responses) else ""
        self.replayed += 1
        return raw

    last_call_report: dict[str, object] | None = None


def restore_from_response(
    spec: TaskSpec,
    *,
    output_root: Path,
    id_scan_root: Path,
) -> dict[str, Any]:
    """从已保存的完整响应重建产物（零新增 provider 调用）。

    返回 {action: RESTORED|PAUSED, reason, new_calls}；RESTORED 时同步账本
    （status=RESUMED_FROM_RESPONSE，usage 继承原记录值，不重复累计）。
    """
    run_dir = output_root / spec.run_id
    calls = _load_calls(run_dir)
    if not calls:
        return {
            "action": "PAUSE",
            "reason": "无已保存响应——调用状态不明，暂停待人工",
            "new_calls": 0,
        }
    incomplete = [i for i, c in enumerate(calls) if not _response_complete(c)]
    if incomplete:
        return {
            "action": "PAUSE",
            "reason": f"响应保存不完整（calls 索引 {incomplete[:3]} 缺 raw/usage/finish）——暂停，不盲重试",
            "new_calls": 0,
        }
    # 完整：重放重建（重命名原 run 目录留证，新目录走完整管线）
    evidence_dir = output_root / (spec.run_id + "_interrupted_evidence")
    if evidence_dir.exists():
        import shutil

        shutil.rmtree(evidence_dir)
    run_dir.rename(evidence_dir)
    # 97208-Q7：统一认定（与 settle_task_usage_from_disk 同规则）；此值仅作
    # 恢复后 memory_usage 交叉校验，权威结算见下方 _apply_settlement。
    inherited_usage = settle_task_usage_from_disk(evidence_dir)["known_usage"]
    registry_ids = sorted(scan_allocated_case_ids(id_scan_root))
    dedup_registry = build_dedup_registry(id_scan_root)
    replay = _ReplayProvider([str(c["raw_response"]) for c in calls])
    ctx = _make_context(spec)
    budget_config, budget_missing, allow_no_budget = load_budget_config()
    pipeline = GenerationPipeline(
        replay,
        batch_id=spec.task_id,
        run_id=spec.run_id,
        output_dir=run_dir,
        input_fingerprints={"pack_chunks": spec.keep_chunks, "resumed_from": evidence_dir.name},
        model_name="replayed-response",
        existing_case_ids=registry_ids,
        historical_dedup_registry=dedup_registry,
        max_calls=len(calls),
        evidence_units_mode=True,
        restriction_chunk_ids=frozenset(spec.restriction_chunks),
        contextual_chunk_ids=frozenset(spec.contextual_chunks),
        budget_config=budget_config,
        budget_missing=budget_missing,
        budget_allow_no_budget=allow_no_budget,
    )
    result = pipeline.run([ctx])
    summary = result.summary
    assert summary is not None
    # 97208-Q3/Q7/Q8：恢复结算统一入口——①原调用记录拷回新 run 目录（重放不产生
    # 新调用，原始 call 留痕不得被重放行的 usage=None 覆盖）；②任务级用
    # _apply_settlement(settle_task_usage_from_disk) 同一认定规则；③批级走
    # settle_ledger_usage 全量幂等重算（不再自算 sum/条件并入，消除第二套口径）。
    import shutil as _shutil

    _src_calls = evidence_dir / "provider_calls.jsonl"
    if _src_calls.exists():
        _shutil.copy2(_src_calls, run_dir / "provider_calls.jsonl")
    settled = settle_task_usage_from_disk(run_dir)
    ledger_path = output_root / "task_ledger.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    entry = ledger["tasks"][spec.task_id]
    entry["status"] = "RESUMED_FROM_RESPONSE"
    entry["accepted"] = summary.counts.accepted
    entry["resumed_from"] = evidence_dir.name
    _apply_settlement(entry, settled, memory_usage=inherited_usage)
    _write_ledger(ledger_path, ledger)
    settle_ledger_usage(output_root)
    return {
        "action": "RESTORED",
        "new_calls": 0,
        "replayed": replay.replayed,
        "accepted": summary.counts.accepted,
        "inherited_usage": settled["known_usage"],
        "settlement": settled,
        "evidence_dir": evidence_dir.name,
    }


__all__ = ["restore_from_response"]
