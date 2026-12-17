"""紧凑证据包批处理入口（需求 94893）：任务清单驱动 + 调用记账 + 中断恢复。

复用现有能力（不新建框架）：GenerationPipeline（预算/编号/去重/交付/五类留痕）、
build_evidence_unit_index（来源定位/表格配套/预检拒绝）、trial 的 provider 构造。

任务状态机（task_ledger.json，逐任务原子写）：
  PENDING → CALLING → DONE | FAILED
  恢复规则：DONE 跳过（不重复调用）；FAILED 保留（不自动重试）；
  CALLING 残留 = 调用状态不明 → UNKNOWN 单独登记并暂停该任务（不盲目重试；
  若 provider_calls.jsonl 已有完整响应可人工裁决后标记 RESUMED_FROM_RESPONSE，
  不重新付费生成）。

预算停止：累计实际 usage ≥ pre_call_cap → 后续任务记 BUDGET_STOPPED 不发起。

任务 spec（每任务）：task_id / batch_dir / seed_id / keep_chunks /
restriction_chunks / contextual_chunks / knowledge_point / angle / manual /
manual_reason——keep/roles 知识点角度均为构造输入；automatic 无法确认的项
（身份块/限制章节归属）在 suggest_pack 输出中列 needs_review，人工确认后
方可入任务（manual=true + 原因登记，统计人工介入量）。

离线质量检查（deterministic vs needs_semantic_review 分层，不冒充语义验收）：
  确定性：要点精确重复、要点为空、gold_spans 缺失；
  提示层（交人工/S3）：无明确产品指代、数值单位/时间词缺失、题面与知识库
  主题不一致、近重复提示（字符 Jaccard ≥0.85 仅提示不删题，阈值未校准）。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config, margin_tokens_for
from openkb_eval.datasets.builder.s2_generate.evidence_units import (
    build_evidence_unit_index,
)
from openkb_eval.datasets.builder.s2_generate.generate import (
    CANDIDATES_FILENAME,
    GenerationPipeline,
    build_dedup_registry,
    scan_allocated_case_ids,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import (
    S1BatchReader,
    SeedContext,
)
from openkb_eval.datasets.builder.s2_generate.provider import (
    LLMProvider,
    OpenAICompatProvider,
    resolve_model_name,
)

LEDGER_FILENAME = "task_ledger.json"
#: 单请求输出上限缺省回退值（预算配置缺失时使用；正常路径以
#: budget_config.request_max_tokens 为准——97387：不得残留硬编码 4096）
REQUEST_OUTPUT_CAP = 4096
STATUS_ORDER = ("PENDING", "CALLING", "DONE", "FAILED", "UNKNOWN", "BUDGET_STOPPED")
#: 97200-Q3：账本任务状态**合法枚举全集**（实际会写入的每一值）——写入前校验，
#: 防漂移值静默入库。BUDGET_STOPPED_LOOKAHEAD（前瞻停止）、INFRA_HOLD（恢复期
#: 基础设施暂停）、RESUMED_FROM_RESPONSE（pack_recover 完整响应恢复终态）此前
#: 已实际写入但不在任何枚举声明中——本集合为唯一权威。
TASK_LEDGER_STATUSES = frozenset(
    {
        "PENDING",
        "CALLING",
        "DONE",
        "FAILED",
        "UNKNOWN",
        "BUDGET_STOPPED",
        "BUDGET_STOPPED_LOOKAHEAD",
        "INFRA_HOLD",
        "RESUMED_FROM_RESPONSE",
        # 98704-③：身份守卫持久化暂停（候选隔离+pause_state）与被跳过任务
        "PAUSED_MODEL_IDENTITY_MISMATCH",
        "PAUSED_MODEL_IDENTITY_UNCONFIRMED",
        "SKIPPED_PAUSED",
        # 103909：冻结预检退回（题目范围/必要证据/边界冲突未过——未调用模型）
        "SKIPPED_PRECHECK_RETURN",
    }
)
#: 近重复提示线（仅提示不删题；未校准，不作语义验收依据）
NEAR_DUP_JACCARD = 0.85


@dataclass
class TaskSpec:
    task_id: str
    batch_dir: Path
    seed_id: str
    run_id: str
    keep_chunks: list[str]
    restriction_chunks: list[str] = field(default_factory=list)
    contextual_chunks: list[str] = field(default_factory=list)
    knowledge_point: str = ""
    angle: str = ""
    manual: bool = True
    manual_reason: str = ""
    #: 95921-②：任务预估输入 tokens（调用前控制）——cap 前瞻性检查用
    est_input_tokens: int = 0
    #: 96283-②：出题目标单元（稳定 unit_id）——同 chunk 多对象时仅这些单元可
    #: 作为题目对象；空=未定位（单一对象任务缺目标时转人工确认，不猜测）。
    target_unit_ids: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TaskSpec:
        return cls(
            task_id=str(d["task_id"]),
            batch_dir=Path(d["batch_dir"]),
            seed_id=str(d["seed_id"]),
            run_id=str(d["run_id"]),
            keep_chunks=list(d["keep_chunks"]),
            restriction_chunks=list(d.get("restriction_chunks") or []),
            contextual_chunks=list(d.get("contextual_chunks") or []),
            knowledge_point=str(d.get("knowledge_point") or ""),
            angle=str(d.get("angle") or ""),
            manual=bool(d.get("manual", True)),
            manual_reason=str(d.get("manual_reason") or ""),
            est_input_tokens=int(d.get("est_input_tokens") or 0),
            target_unit_ids=list(d.get("target_unit_ids") or []),
        )


_INFRA_ERROR_MARKERS = (
    "401",
    "403",
    "authentication",
    "auth",
    "unauthorized",
    "404",
    "notfound",
    "not found",
    "不存在",
    "connection",
    "route",
    "invalid_request_error",
    "model_not_found",
    "providernotconfigured",
)

#: 97724-②：共性质量停止门计入的失败码（模型输出/校验层质量码）——
#: 传输类（PROVIDER_ERROR）与请求前置阻断（预算/存档）不触发，沿用单任务隔离口径。
_COMMON_QUALITY_CODES = frozenset(
    {
        "PARSE_INVALID_JSON",
        "PARSE_INVALID_STRUCTURE",
        "PARSE_UNKNOWN_STATUS",
        "CASE_VALIDATION_FAILED",
        "REFERENCE_VALIDATION_FAILED",
        "THEME_VALIDATION_FAILED",
        "FACTS_VALIDATION_FAILED",
    }
)


def _common_quality_stop(ledger: dict[str, Any]) -> dict[str, str] | None:
    """最近两个已调用任务均零候选且共享同一质量失败码 → 返回触发信息。

    判定对象=账本内已实际消耗请求（requests_made≥1）且终态（DONE/FAILED）的任务，
    按账本插入序取最后两个；任一有 accepted>0 不触发（成功产出说明非共性阻断）。
    显式放行后的同一模式不重触发（common_quality_ack：code+末任务一致即视为已确认）。
    """
    called = [
        e
        for e in ledger["tasks"].values()
        if e.get("requests_made") and e.get("status") in ("DONE", "FAILED")
    ]
    if len(called) < 2:
        return None
    a, b = called[-2], called[-1]
    if a.get("accepted") or b.get("accepted"):
        return None
    shared = {
        c
        for c in set(a.get("failures_by_code") or {}) & set(b.get("failures_by_code") or {})
        if c in _COMMON_QUALITY_CODES
    }
    if not shared:
        return None
    code = sorted(shared)[0]
    tasks = [
        str(a.get("attempt_id") or a.get("run_id")),
        str(b.get("attempt_id") or b.get("run_id")),
    ]
    ack = ledger.get("common_quality_ack") or {}
    if ack.get("code") == code and ack.get("last_attempt") == tasks[-1]:
        return None  # 已显式放行的同一模式——不重触发
    return {"code": code, "tasks": tasks}


def _is_infra_failure(error_text: str) -> bool:
    """95966-③：基础设施故障判定——认证/路由或模型不存在/调用配置错误。

    与单题生成质量问题（解析失败/结构拒收/去重）分开：仅基础设施类错误
    触发剩余任务暂停（保留 PENDING），不因单题错误整批停。
    """
    lowered = error_text.lower()
    return any(m in lowered for m in _INFRA_ERROR_MARKERS)


def _render_prompt_for_est(spec: TaskSpec) -> str:
    """97914-①：est 核对用真实渲染（与执行路径同一渲染入口，不重写模板）。

    渲染失败（预检拒绝等）上抛——此时无 prompt 可比，est 核对不适用
    （预检本身已在调用前拒绝该任务）。"""
    from openkb_eval.datasets.builder.s2_generate.generate import (
        render_units_prompt_with_map,
    )

    ctx = _make_context(spec)
    idx = build_evidence_unit_index(ctx)
    return render_units_prompt_with_map(
        ctx,
        idx,
        frozenset(spec.restriction_chunks),
        frozenset(spec.contextual_chunks),
        spec.knowledge_point or None,
        spec.angle or None,
        frozenset(spec.target_unit_ids) or None,
    )


def _write_ledger(path: Path, data: dict[str, Any]) -> None:
    # 97200-Q3：写入前校验任务状态全部落在合法枚举（TASK_LEDGER_STATUSES）——
    # 任何漂移值立即失败，不静默入库（历史账本只读不校验，不回写）。
    for tid, e in data.get("tasks", {}).items():
        st = e.get("status")
        if st is not None and st not in TASK_LEDGER_STATUSES:
            raise ValueError(
                f"账本状态非法：task={tid} status={st!r}——合法集={sorted(TASK_LEDGER_STATUSES)}"
            )
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )


def _usage_total_value(rec: dict[str, Any]) -> tuple[int | None, str | None]:
    """97208-Q7：单条调用记录的 usage 认定（唯一规则，结算/DONE/批级索引共用）。

    返回 (total_tokens 或 None, 推导来源标记)。规则：
    - total_tokens 为非负数值（int/float，bool 排除）→ 直接采信（合法 0 也入账）；
    - total_tokens 缺失/为 None/非法（负数、字符串、bool）——若 prompt_tokens 与
      completion_tokens 均为合法数值则**推导** total=prompt+completion，来源标记
      derived_from_prompt_plus_completion；
    - 其余（usage 非 dict、两分量不可得）→ None=保守 unknown（不伪造 0）。"""
    usage = rec.get("usage")
    if not isinstance(usage, dict):
        return None, None
    total = usage.get("total_tokens")

    def _num(v: object) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0

    if _num(total):
        return int(float(total)), None  # type: ignore[arg-type]  # _num 已排除 None/bool
    pt, ct = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if _num(pt) and _num(ct):
        # 97208-Q7+97213：推导仅在 prompt/completion 均为合法非负数值时成立
        return int(float(pt)) + int(float(ct)), "derived_from_prompt_plus_completion"  # type: ignore[arg-type]
    # 97213：非法 total（负数/字符串/bool/缺失且两分量不可得）→ 保守 unknown；
    # 返回异常标记（含原值 repr，截断），结算侧保留留痕——不静默修正历史。
    if total is not None or (pt is not None and ct is not None):
        return None, f"invalid_total:{total!r:.60}"
    return None, None


def settle_task_usage_from_disk(run_dir: Path) -> dict[str, Any]:
    """97200-Q1/97208-Q7：按持久化调用记录结算单个 run 的用量（稳定 call 身份=
    provider_calls.jsonl 行，每行自带 run_id/seed_id/prompt_fingerprint 三键身份）。

    返回 {calls_total, known_usage, calls_unknown, calls_derived, settled_at}——
    known_usage 按唯一认定规则（见 _usage_total_value：直接采信/prompt+completion
    推导并计数 calls_derived/其余保守 unknown）；重算不吞 unknown 标记（盘面行
    usage 缺失即 unknown，重复执行同值）。"""
    calls_total = 0
    known_usage = 0
    calls_unknown = 0
    calls_derived = 0
    invalid_samples: list[str] = []
    pc = Path(run_dir) / "provider_calls.jsonl"
    if pc.exists():
        for line in pc.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            calls_total += 1
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                calls_unknown += 1
                continue
            total, source = _usage_total_value(rec)
            if total is not None:
                known_usage += total
                if source == "derived_from_prompt_plus_completion":
                    calls_derived += 1
            else:
                calls_unknown += 1
                if source and source.startswith("invalid_total:"):
                    invalid_samples.append(source)  # 97213：非法值原样留痕（不修正）
    return {
        "calls_total": calls_total,
        "known_usage": known_usage,
        "calls_unknown": calls_unknown,
        "calls_derived": calls_derived,
        "usage_invalid_calls": len(invalid_samples),
        "usage_invalid_samples": invalid_samples[:5],
        "settled_at": _now_utc(),
    }


def _apply_settlement(
    entry: dict[str, Any],
    settled: dict[str, Any],
    *,
    memory_usage: int | None = None,
) -> int:
    """把盘面结算写入任务账目，返回本任务已结算 known usage。

    97200-Q1：统一结算面——known 逐调用入账；calls_unknown>0 时**不释放**
    est_reserved（不能因任一 known>0 就释放其它未知调用的预留）；全 known 且
    usage>0 才对账释放（released 留痕，防双计）。memory_usage 仅作交叉校验
    （与盘面不一致记 usage_source_warning，以盘面为准）。"""
    known = int(settled["known_usage"])
    unknown = int(settled["calls_unknown"])
    entry["usage"] = known
    entry["usage_known_total"] = known
    entry["calls_total"] = int(settled["calls_total"])
    entry["calls_usage_unknown"] = unknown
    entry["requests_usage_unknown"] = unknown  # 兼容既有字段名（96474 口径）
    if int(settled.get("calls_derived", 0)):
        # 97208-Q7：推导来源留痕（total 缺失、由 prompt+completion 推导的调用数）
        entry["usage_derived_calls"] = int(settled["calls_derived"])
    if int(settled.get("usage_invalid_calls", 0)):
        # 97213：非法 total 保留原值与异常标记（entry 计数+盘面 samples 原值）
        entry["usage_invalid_calls"] = int(settled["usage_invalid_calls"])
        entry["usage_invalid_samples"] = list(settled.get("usage_invalid_samples", []))
    if memory_usage is not None and memory_usage != known:
        entry["usage_source_warning"] = (
            f"内存 provider_call_log 用量 {memory_usage} ≠ 盘面 provider_calls.jsonl {known}"
            "——以盘面为准（97200-Q1）"
        )
    if known > 0 and unknown == 0 and entry.get("est_reserved"):
        entry["est_reserved_released"] = entry.pop("est_reserved")
    elif unknown > 0 and entry.get("est_reserved"):
        entry["est_reserved_held_for_unknown"] = entry["est_reserved"]
    return known


def settle_ledger_usage(
    output_root: Path,
    *,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """97200-Q1：账本用量幂等重结算（异常重启 / 重复恢复 / 混合场景共用）。

    全量重算（非增量）：usage_total = Σ 各任务盘面 known usage；est_reserved
    仅在对应任务全 known 时释放。重复调用任意次结果一致；不新增任何模型调用；
    不改任务终态（终态变更只能经 resolve_unknown_task 或重新 run_batch）。"""
    root = Path(output_root)
    lp = ledger_path or (root / LEDGER_FILENAME)
    if not lp.exists():
        return {"settled": False, "reason": f"账本不存在：{lp}"}
    ledger = json.loads(lp.read_text(encoding="utf-8"))
    usage_total = 0
    per_task: dict[str, dict[str, Any]] = {}
    for tid, entry in ledger.get("tasks", {}).items():
        run_id = entry.get("run_id")
        if not run_id:
            continue
        settled = settle_task_usage_from_disk(root / str(run_id))
        known = _apply_settlement(entry, settled)
        usage_total += known
        per_task[tid] = {
            "known_usage": known,
            "calls_usage_unknown": settled["calls_unknown"],
            "calls_total": settled["calls_total"],
        }
    ledger["usage_total"] = usage_total
    ledger["usage_settled_at"] = _now_utc()
    ledger["usage_settlement_note"] = (
        "97200-Q1 幂等对账：usage_total=Σ盘面 known；未知调用保留 est_reserved；"
        "重复执行同值；不自动重发、不改终态"
    )
    _write_ledger(lp, ledger)
    return {"settled": True, "usage_total": usage_total, "per_task": per_task}


def resolve_unknown_task(
    output_root: Path,
    task_id: str,
    decision: str,
    *,
    ledger_path: Path | None = None,
    note: str = "",
) -> dict[str, Any]:
    """97200-Q4：UNKNOWN/CALLING 任务的显式处置入口（不自动恢复、不重发）。

    decision：
    - keep_paused：仅留痕（不完整响应/取证未齐时维持暂停）；
    - complete_from_disk：要求 candidates.jsonl 在位（完整响应恢复已重建产物）才可
      转 DONE，并同步盘面用量结算；
    - fail：人工确认放弃 → FAILED（用量照常结算，不吞账）。
    禁止从 PENDING 直改（不许绕过调用流程改状态）；禁止 UNKNOWN 之外终态乱转。"""
    root = Path(output_root)
    lp = ledger_path or (root / LEDGER_FILENAME)
    ledger = json.loads(lp.read_text(encoding="utf-8"))
    entry = ledger["tasks"].get(task_id)
    if entry is None:
        return {"resolved": False, "reason": f"任务不存在：{task_id}"}
    st = entry.get("status")
    if st not in ("UNKNOWN", "CALLING"):
        return {
            "resolved": False,
            "reason": f"仅 UNKNOWN/CALLING 可处置（当前 {st}）——PENDING 不允许人工直改绕过",
        }
    if decision == "keep_paused":
        entry["recovery_note"] = note or "取证未齐，保持暂停（97200-Q4）"
        _write_ledger(lp, ledger)
        return {"resolved": True, "status": st, "decision": decision}
    if decision == "fail":
        entry["status"] = "FAILED"
        entry["ended_at"] = _now_utc()
        entry["recovery_note"] = note or "人工确认放弃（97200-Q4）"
        _write_ledger(lp, ledger)
        settle_ledger_usage(root, ledger_path=lp)  # 幂等全量重结算（含本任务与其它任务）
        return {"resolved": True, "status": "FAILED", "decision": decision}
    if decision == "complete_from_disk":
        run_dir = root / str(entry.get("run_id", ""))
        if not (run_dir / "candidates.jsonl").exists():
            return {
                "resolved": False,
                "reason": "candidates.jsonl 不在位——产物未重建完整，继续暂停（不许改 PENDING 绕过）",
            }
        settled = settle_task_usage_from_disk(run_dir)
        if settled["calls_unknown"]:
            entry["recovery_note"] = "产物在位但有未知用量调用——结算入账，终态维持待审"
        entry["status"] = "DONE"
        entry["ended_at"] = _now_utc()
        entry["recovery_note"] = note or "完整响应恢复产物在位，转 DONE（97200-Q4，零新增调用）"
        _write_ledger(lp, ledger)
        # 97208-Q8：恢复后全账本统一幂等结算（settle_ledger_usage 重算全部任务，
        # 不只累加已有 entry 值；recovery_note/crash_recovery_note 等恢复留痕字段
        # 不被覆盖——settle 只写 usage/calls_* 数值字段）
        settle_ledger_usage(root, ledger_path=lp)
        return {
            "resolved": True,
            "status": "DONE",
            "decision": decision,
            "settlement": settle_task_usage_from_disk(run_dir),
        }
    return {"resolved": False, "reason": f"未知 decision：{decision!r}"}


def _now_utc() -> str:
    """96257：账本时间戳（UTC ISO-8601）。历史条目缺失时间不回填补造。"""
    return datetime.now(timezone.utc).isoformat()


#: 96257：时间留痕口径——仅自本修复起新记；历史条目（如 95959 两次 404）
#: 无时间字段，不补造；诊断文档叙述的时间与产物 generated_at 的差异继续留档。
TIME_RECORDS_POLICY = (
    "started_at/ended_at/infra_paused_at/infra_resume_record.resumed_at 自 96257 起新记"
    "（UTC ISO-8601）；历史条目缺失时间不补造"
)


def load_or_init_ledger(ledger_path: Path, specs: list[TaskSpec]) -> dict[str, Any]:
    """载入或初始化账本：新任务入 PENDING；已有状态保留（恢复语义）。"""
    if ledger_path.exists():
        loaded: dict[str, Any] = json.loads(ledger_path.read_text(encoding="utf-8"))
        return loaded
    tasks = {
        s.task_id: {
            "status": "PENDING",
            "run_id": s.run_id,
            "usage_total": 0,
            "knowledge_point": s.knowledge_point,
            "angle": s.angle,
            "manual": s.manual,
            "manual_reason": s.manual_reason,
        }
        for s in specs
    }
    data = {"tasks": tasks, "usage_total": 0}
    _write_ledger(ledger_path, data)
    return data


def _make_context(spec: TaskSpec) -> SeedContext:
    """由 spec 构造紧凑包 SeedContext（keep_chunks 有序子集，形态与 C1 相同）。

    98807-②：撤『无 seed 统一阻塞』——keep_chunks 超出 seed 范围时改从**同批次
    受控语料**（corpus.jsonl，授权边界不变）精确关联构造上下文（98727 口径：
    seed=材料入口非边界，不要求 S1 为每个新知识点补 seed）；批次语料外的 chunk
    仍拒绝。domain/track 沿用 seed 声明（评测域口径）。
    """
    reader = S1BatchReader(
        batch_dir=spec.batch_dir, dataset_id="QA-D1", max_seeds=10, batch_id=None
    )
    selected = {c.seed.seed_id: c for c in reader.check().selected}
    if spec.seed_id not in selected:
        raise ValueError(f"任务 {spec.task_id}: seed {spec.seed_id} 不在批次适用列表")
    base = selected[spec.seed_id]
    by_id = {c.chunk_id: c for c in base.chunks}
    missing = [c for c in spec.keep_chunks if c not in by_id]
    if missing:
        corpus, _dup = reader.load_corpus([])
        outside = [c for c in missing if c not in corpus]
        if outside:
            raise ValueError(
                f"任务 {spec.task_id}: keep_chunks 既不属于 seed 也不在批次受控语料: {outside[:3]}"
            )
        by_id.update({c: corpus[c] for c in missing})
    from openkb_eval.datasets.builder.s2_generate.s1_contract import S1SeedRecord

    seed = S1SeedRecord(
        seed_id=spec.seed_id,
        chunk_ids=spec.keep_chunks,
        domain=base.seed.domain,
        track=base.seed.track,
        target_datasets=base.seed.target_datasets,
        scenario=base.seed.scenario,
        quality_score=base.seed.quality_score,
        sampled_at=base.seed.sampled_at,
    )
    chunks = [by_id[c] for c in spec.keep_chunks]
    doc_ids = list(dict.fromkeys(c.doc_id for c in chunks))
    return SeedContext(seed=seed, chunks=chunks, doc_ids=doc_ids)


def run_batch(
    specs: list[TaskSpec],
    *,
    output_root: Path,
    id_scan_root: Path,
    provider: LLMProvider | None = None,
    pre_call_cap: int,
    max_calls_per_task: int = 1,
    resume_infra_paused: str | None = None,
    resume_gate_key: str | None = None,
    gate_resume_basis: str | None = None,
    declare_new_registry: str | None = None,
    est_verify: bool = True,
    freeze_precheck: bool = False,
) -> dict[str, Any]:
    """执行任务批：逐任务独立 run（复用 GenerationPipeline），账本驱动恢复与预算停止。

    provider 缺省构造真实 OpenAICompatProvider（SDK 重试 0）；测试可注入替身。
    97217-③：阶段暂停显式放行门——账本存在 pause_gate（重大未决风险登记）时，
    仅当 resume_gate_key 与 pause_gate.resume_gate_key 完全一致才继续执行；否则
    本启动零调用并留 gate_hold 记录后返回。剩余请求额度**不等于**自动解除暂停
    （97216 教训：凭需求文字"按执行单继续"继续执行已登记暂停的批，未重新核对
    暂停条件是否解除）。gate 解除须同时显式提供依据（gate_resume_note）留痕。
    """
    output_root.mkdir(parents=True, exist_ok=True)
    # 97218-②：编号入口约束——新批目录不得兼作全局登记根。id_scan_root 与
    # output_root 相同、或登记根下不存在任何历史 candidates.jsonl（无法确认
    # 登记范围）时，调用前零调用拒绝：防止 allocator 从 QAD1-0001 重起与历史
    # 同号（97217 编号回归教训）。统一入口=load_existing_case_ids（调用方不得
    # 另建第二套扫描）。
    if (
        id_scan_root.resolve() == output_root.resolve()
        or output_root.resolve() in id_scan_root.resolve().parents
    ):
        # 拒绝形态：output_root 是登记根本身或其**祖先**（即登记根位于输出目录
        # 内部）——本次输出会进入登记范围、登记树被运行产物污染，且下一次运行
        # 会把新编号误当已占用（97218-②）。
        # 合法形态：id_scan_root 为 output_root 的父级或旁路树（单树内兄弟 run
        # 自收集既有编号，94895-④ 恢复语义）。
        raise ValueError(
            "id_scan_root 不得等于或包含 output_root——新批目录不是全局登记根；"
            "请指向含历史 candidates.jsonl 的统一登记树（97218-②，调用前零调用拒绝）"
        )
    _registry_has_history = any(id_scan_root.rglob(CANDIDATES_FILENAME))
    _recover_inplace = any(output_root.rglob(CANDIDATES_FILENAME))
    if not _registry_has_history and not _recover_inplace and declare_new_registry is None:
        # 非（恢复）场景：登记根无历史编号且输出目录也无本批登记 → allocator
        # 必然从 QAD1-0001 重起（97217 事故形态）→ 零调用拒绝；确为全新登记树
        # 时显式 declare_new_registry=<依据> 留痕，无静默旁路。
        raise ValueError(
            f"登记根 {id_scan_root} 下无任何历史 candidates.jsonl，且输出目录无本批"
            "登记（非恢复场景）——编号起始无法确认，调用前拒绝（97218-②）；"
            "确为全新登记树须显式传 declare_new_registry=<依据>（留痕 registry_declaration）"
        )
    ledger_path = output_root / LEDGER_FILENAME
    # 98704-③：身份守卫持久化暂停——pause_state.json 未被人工按恢复依据清除前
    # 拒绝再次执行（与 run_d5_gen 同口径；不自动续跑）
    _d1_pause_state = output_root / "pause_state.json"
    if _d1_pause_state.exists():
        raise ValueError(
            f"存在持久化暂停状态，拒绝执行（需人工确认恢复依据后清除）：{_d1_pause_state}"
        )
    ledger = load_or_init_ledger(ledger_path, specs)
    ledger.setdefault("time_records_policy", TIME_RECORDS_POLICY)
    # 97217-③：显式放行门（在任何任务执行前检查；不含 infra_paused——那是既有
    # 独立机制 resume_infra_paused）
    gate = ledger.get("pause_gate")
    if gate and resume_gate_key != gate.get("resume_gate_key"):
        ledger["gate_hold"] = {
            "held_at": _now_utc(),
            "attempted_resume_gate_key": resume_gate_key,
            "expected": gate.get("resume_gate_key"),
            "reason": gate.get("reason", ""),
            "note": "阶段暂停未显式解除——剩余请求额度不构成自动放行（97217-③）",
        }
        _write_ledger(ledger_path, ledger)
        return ledger
    if gate and resume_gate_key == gate.get("resume_gate_key"):
        # 97316-③：技术 key 匹配但缺明确放行依据 → 零调用拒绝（不得仅记录
        # "缺依据"后继续）；依据须非空字符串，与批次/任务/暂停原因一并留痕。
        if not (gate_resume_basis and gate_resume_basis.strip()):
            ledger["gate_hold"] = {
                "held_at": _now_utc(),
                "attempted_resume_gate_key": resume_gate_key,
                "reason": gate.get("reason", ""),
                "note": "key 匹配但未提供放行依据——零调用拒绝（97316-③：技术放行不等于授权）",
            }
            _write_ledger(ledger_path, ledger)
            return ledger
        ledger["pause_gate_released"] = {
            "released_at": _now_utc(),
            "gate_key": resume_gate_key,
            "batch": str(output_root),
            "tasks": [s.task_id for s in specs],
            "original_reason": gate.get("reason", ""),
            "release_basis": gate_resume_basis,
            "release_note": "显式放行门解除（97217-③；97218-③ 记录增强；97316-③ 依据必填）",
        }
        # 97724-②：共性质量停止门放行后抑制同一模式重触发（不抑制新出现的其他模式）
        gate_prefix = "common_quality_stop_"
        if resume_gate_key is not None and resume_gate_key.startswith(gate_prefix):
            ledger["common_quality_ack"] = {
                "code": resume_gate_key[len(gate_prefix) :],
                "last_attempt": (gate.get("triggered_by") or [""])[-1],
            }
        ledger.pop("pause_gate", None)
        _write_ledger(ledger_path, ledger)
    # 批次扩容（同目录追加新任务）：已有状态保留，新任务入 PENDING（需求 94895-④）
    for s in specs:
        if s.task_id not in ledger["tasks"]:
            ledger["tasks"][s.task_id] = {
                "status": "PENDING",
                "run_id": s.run_id,
                "usage_total": 0,
                "knowledge_point": s.knowledge_point,
                "angle": s.angle,
                "manual": s.manual,
                "manual_reason": s.manual_reason,
            }
    # 95971-②：infra_paused 跨进程重启保持——再次启动默认不调用剩余 PENDING
    # 任务（防反复启动变成隐式探测）；仅显式 resume_infra_paused=<依据说明>
    # 解除并留痕。已在批内 break 的本次运行不受影响（同进程内存已停）。
    if ledger.get("infra_paused") and resume_infra_paused is None:
        for s in specs:
            entry = ledger["tasks"].get(s.task_id)
            if entry and entry.get("status") == "PENDING":
                entry["status"] = "INFRA_HOLD"
                entry["held_at"] = _now_utc()  # 96257：因批暂停被搁置的时间
                entry["note"] = (
                    "批账本 infra_paused=True（跨重启保持）——本启动未调用；"
                    f"解除须显式 resume_infra_paused=<依据>（原暂停原因：{ledger.get('infra_pause_reason', '')[:100]}）"
                )
        _write_ledger(ledger_path, ledger)
        return ledger
    if ledger.get("infra_paused") and resume_infra_paused is not None:
        ledger["infra_resume_record"] = {
            "resumed_at": _now_utc(),
            "basis": resume_infra_paused,
        }
        ledger["infra_paused"] = False
        _write_ledger(ledger_path, ledger)
    elif resume_infra_paused is not None and not ledger.get("infra_paused"):
        # 96257：账本无暂停标记（暂停字段晚于历史 run 引入）时，显式声明的
        # 解除依据同样留痕——不虚构暂停时间，仅记录解除声明与依据。
        ledger["infra_resume_record"] = {
            "resumed_at": _now_utc(),
            "basis": resume_infra_paused,
            "note": "账本无 infra_paused 标记（历史 run 时点字段尚不存在）——显式解除声明留痕，不补造暂停时间",
        }
        _write_ledger(ledger_path, ledger)
    # 96230-①：最终 model 必须来自执行配置——移除
    # getattr(effective_provider, "model_name", "provider") 缺省字面量
    # （历史缺陷 95959：OpenAICompatProvider 无 model_name 属性 → 字面量
    #  "provider" 作为模型名发到网关 → 404 model route not found）。
    # resolve_model_name 执行前检查：缺失/占位值/配置字段名一律抛错，不发起调用。
    execution_model_name = resolve_model_name()
    budget_config, budget_missing, allow_no_budget = load_budget_config()
    # 96230-③：Provider 构造与 trial 入口对齐——输出上限参数来自同一预算配置
    # （修复前 pack_runner 未传两参数，B22 请求未携带 max_tokens，与成功 trial 不一致）。
    effective_provider = provider or OpenAICompatProvider(
        max_retries=0,
        output_limit_param=getattr(budget_config, "output_limit_param", None),
        request_max_tokens=getattr(budget_config, "request_max_tokens", None),
    )
    # 97387-①：单请求输出上限以预算配置为准（无硬编码 4096 残留）——
    # 前瞻与未知预留均用同一值；缺失时回退缺省 4,096。
    output_cap = (
        int(getattr(budget_config, "request_max_tokens", None) or REQUEST_OUTPUT_CAP)
        if budget_config is not None
        else REQUEST_OUTPUT_CAP
    )
    registry_ids = sorted(scan_allocated_case_ids(id_scan_root))
    dedup_registry = build_dedup_registry(id_scan_root)

    # 103909：冻结预检前置门——TaskSpec 题目范围（比较题逐版本必答/穷举题完整
    # 名单结构/档位题单位与端点）与必要证据核对；退回任务记 SKIPPED_PRECHECK_RETURN
    # （不调用模型、不消耗请求额度），调整后重新冻结。历史批次已终态任务不重检。
    # 显式开关（freeze_precheck=True，默认关闭）：保持既有入口默认行为不变——
    # 新批次冻结清单经 task_freeze_precheck 预检后由驱动显式启用。
    from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import (
        precheck_task_spec,
    )

    if freeze_precheck:
        _corpus_cache: dict[Path, dict[str, str]] = {}

        def _chunk_text_lookup(chunk_id: str) -> str:
            for rows in _corpus_cache.values():
                if chunk_id in rows:
                    return rows[chunk_id]
            return ""

        def _target_view_text(spec: TaskSpec) -> str:
            """单元级目标视图（103948）：target_unit_ids 对应单元文本拼接。

            索引构建失败（如表格可解释性门 94865-③）上抛由调用方按预检失败退回。
            """
            from openkb_eval.datasets.builder.s2_generate.evidence_units import (
                build_evidence_unit_index,
            )

            ctx = _make_context(spec)
            wanted = set(spec.target_unit_ids)
            idx = build_evidence_unit_index(ctx)
            parts = [
                u.text
                for i in idx.values()
                for u in i.units
                if u.unit_id in wanted
            ]
            if not parts and wanted:
                raise ValueError(
                    f"任务 {spec.task_id}: target_unit_ids 在证据索引中零命中"
                    f"（{sorted(wanted)[:3]}…）——目标单元定位无效"
                )
            return "\n".join(parts)

        _precheck_returned = 0
        for spec in specs:
            _entry = ledger["tasks"].get(spec.task_id)
            if _entry is None or _entry.get("status") != "PENDING":
                continue
            if spec.batch_dir not in _corpus_cache:
                _rows: dict[str, str] = {}
                _corpus_p = spec.batch_dir / "corpus.jsonl"
                if _corpus_p.exists():
                    for _line in _corpus_p.read_text(encoding="utf-8").splitlines():
                        if _line.strip():
                            _r = json.loads(_line)
                            _rows[str(_r.get("chunk_id"))] = str(_r.get("text") or "")
                _corpus_cache[spec.batch_dir] = _rows
            try:
                _tgt_view = (
                    _target_view_text(spec) if spec.target_unit_ids else None
                )
            except Exception as exc:  # noqa: BLE001 —— 索引/视图构建失败=冻结无效，调用前退回
                _entry["status"] = "SKIPPED_PRECHECK_RETURN"
                _entry["precheck_findings"] = [
                    {"code": "TARGET_VIEW_BUILD_FAILED", "detail": str(exc)[:200]}
                ]
                _entry["note"] = (
                    "103909 冻结预检退回——目标单元视图构建失败，调整后重新冻结"
                    "（未调用模型、未消耗请求额度）"
                )
                _precheck_returned += 1
                continue
            _pre = precheck_task_spec(
                task_id=spec.task_id,
                knowledge_point=spec.knowledge_point,
                angle=spec.angle,
                keep_chunks=spec.keep_chunks,
                restriction_chunks=spec.restriction_chunks,
                contextual_chunks=spec.contextual_chunks,
                target_unit_ids=spec.target_unit_ids,
                chunk_text=_chunk_text_lookup,
                target_view_text=_tgt_view,
            )
            if not _pre.ok:
                _entry["status"] = "SKIPPED_PRECHECK_RETURN"
                _entry["precheck_findings"] = _pre.findings
                _entry["note"] = (
                    "103909 冻结预检退回——题目范围/必要证据/边界冲突未过，"
                    "调整后重新冻结（未调用模型、未消耗请求额度）"
                )
                _precheck_returned += 1
        if _precheck_returned:
            ledger["freeze_precheck_summary"] = {
                "returned": _precheck_returned,
                "checked_at": _now_utc(),
                "rule_source": "task_freeze_precheck（103909）",
            }
            _write_ledger(ledger_path, ledger)

    for spec in specs:
        entry = ledger["tasks"][spec.task_id]
        status = entry["status"]
        # 97724-②：共性质量停止门——连续 ≥2 个已调用任务以同一质量失败码终态且零候选
        # 时，剩余任务停止调用（97714 批次 ECN4 第二次 length 后 HCN3 仍启动的教训：
        # 该停止此前只存在于需求文字，无机制载体，暂停判断落在批后人工）。
        # 跨重启经既有 pause_gate 保持（97217-③）；恢复须显式 resume_gate_key+放行依据
        # （97316-③），不靠剩余额度自动放行。transport 码（PROVIDER_ERROR 等）不触发——
        # 与单任务传输失败隔离口径（96230/95966）一致。
        gate_hit = _common_quality_stop(ledger)
        # 98704-③：连续两个已调用任务未形成候选即暂停（不要求同码）——仅在
        # 同码门未触发时兜底（同码场景由 COMMON_QUALITY_HOLD 优先处置，避免
        # 双重计数）；显式放行（common_quality_ack 尾任务匹配）后同模式不重触发；
        # 与 infra/UNKNOWN 协调（任务已按其终态记账，本门只停批不重记）。
        if not gate_hit:
            _called = [
                {"task_id": tid, **e}
                for tid, e in ledger["tasks"].items()
                if e.get("requests_made") and e.get("status") in ("DONE", "FAILED")
            ]
            _last2 = _called[-2:]
            _ack = ledger.get("common_quality_ack") or {}
            _released_same_tail = bool(_ack) and _ack.get("last_attempt") == str(
                _last2[-1].get("attempt_id") or _last2[-1].get("run_id")
            )
            if (
                len(_last2) == 2
                and not any(e.get("accepted") for e in _last2)
                and not _released_same_tail
            ):
                ledger["no_candidate_hold"] = True
                ledger["no_candidate_hold_at"] = _now_utc()
                ledger["no_candidate_hold_tasks"] = [e.get("task_id") for e in _last2]
                ledger["pause_gate"] = {
                    "reason": "NO_CANDIDATE_STOP：连续 2 个已调用任务未形成候选（不要求同码，98704-③）",
                    "resume_gate_key": "no_candidate_stop",
                    "registered_at": _now_utc(),
                    "triggered_by": ledger["no_candidate_hold_tasks"],
                }
                for s_pending in specs:
                    pe = ledger["tasks"].get(s_pending.task_id)
                    if pe is not None and pe["status"] == "PENDING":
                        pe["note"] = (
                            "NO_CANDIDATE_HOLD（98704-③）：连续两个已调用任务未形成"
                            "候选（不要求同码）——恢复须显式 resume_gate_key 与放行依据"
                        )
                _write_ledger(ledger_path, ledger)
                break
        if gate_hit and not ledger.get("pause_gate"):
            ledger["pause_gate"] = {
                "reason": (
                    f"COMMON_QUALITY_STOP：连续 2 个已调用任务以同一质量失败码 "
                    f"{gate_hit['code']} 终态且零候选（97724-②）"
                ),
                "resume_gate_key": f"common_quality_stop_{gate_hit['code']}",
                "registered_at": _now_utc(),
                "triggered_by": gate_hit["tasks"],
            }
            for s_pending in specs:
                pe = ledger["tasks"].get(s_pending.task_id)
                if pe is not None and pe["status"] == "PENDING":
                    pe["note"] = (
                        "COMMON_QUALITY_HOLD（97724-②）：连续同码质量失败停止——"
                        "恢复须显式 resume_gate_key 与放行依据"
                    )
            _write_ledger(ledger_path, ledger)
            break
        if status == "DONE":
            continue  # 恢复：已完成不重复调用
        if status == "FAILED":
            continue  # 单任务失败隔离：保留，不自动重试
        if status == "UNKNOWN":
            continue  # 调用状态不明：暂停待人工，不盲目重试
        if status == "SKIPPED_PRECHECK_RETURN":
            continue  # 103909 冻结预检退回：不调用模型，调整后重新冻结
        if status == "CALLING":
            # 97208-Q6：CALLING 残留=进程在落账 CALLING 后被强制终止（未走 except）——
            # 上次调用可能已发出。重启先持久化转 UNKNOWN 并结算已有调用证据；
            # 已发送未返回的请求保留未知用量占用（est+输出上限+5%）；本次不重发
            # （provider 新增调用 0），处置仅经 resolve_unknown_task / restore_from_response。
            settled_crash = settle_task_usage_from_disk(output_root / spec.run_id)
            _apply_settlement(entry, settled_crash)
            entry["status"] = "UNKNOWN"
            entry["ended_at"] = _now_utc()
            entry["crash_recovery_note"] = (
                "CALLING 残留转 UNKNOWN（97208-Q6）：进程强制终止后重启——"
                f"盘面结算 calls={settled_crash['calls_total']} known={settled_crash['known_usage']}"
                f" unknown={settled_crash['calls_unknown']}；未返回请求保留未知用量占用；不重发"
            )
            if (
                settled_crash["calls_unknown"] > 0 or settled_crash["calls_total"] == 0
            ) and not entry.get("est_reserved"):
                # 有未知行、或盘面无证据（无法排除"已发送未落盘"）——保守占用
                entry["est_reserved"] = (
                    spec.est_input_tokens + output_cap + margin_tokens_for(spec.est_input_tokens)
                )
            ledger["usage_total"] += int(settled_crash["known_usage"])
            _write_ledger(ledger_path, ledger)
            continue
        if ledger["usage_total"] >= pre_call_cap:
            entry["status"] = "BUDGET_STOPPED"
            entry["note"] = f"累计 usage {ledger['usage_total']} ≥ 控制上限 {pre_call_cap}"
            _write_ledger(ledger_path, ledger)
            continue
        # 97200-Q3：有预算上限而 est 缺失/为 0 → 调用前明确拒绝（不静默绕过）：
        # 前瞻判定依赖预估输入，est=0 会让 projected 失去输入分量而低估消耗。
        if budget_config is not None and spec.est_input_tokens <= 0:
            entry["status"] = "FAILED"
            entry["ended_at"] = _now_utc()
            entry["note"] = (
                "EST_INPUT_TOKENS_MISSING：已配置预算上限但任务 est_input_tokens 缺失/为 0——"
                "调用前拒绝，要求补估算后重提任务（不静默绕过）；本任务零调用"
            )
            entry["fail_reason"] = "EST_INPUT_TOKENS_MISSING"
            _write_ledger(ledger_path, ledger)
            continue
        # 97945-①②：est 真实渲染核对（默认生效，有预算上限即校验——离线替身
        # 可显式传 est_verify=False 退出，真实执行默认保护）。由统一入口从实际
        # 渲染计算 est 作为预算依据，与冻结值精确匹配；输入/公式/配置变化导致
        # 不一致即调用前报差异并停止（不默许低估几十倍，外层脚本不再维护估算公式）。
        if budget_config is not None and spec.est_input_tokens > 0:
            chars_per_token = float(getattr(budget_config, "chars_per_token", None) or 1.633)
            actual_prompt = _render_prompt_for_est(spec)
            expected_est = math.ceil(len(actual_prompt) / chars_per_token)
            if est_verify and spec.est_input_tokens != expected_est:
                entry["status"] = "FAILED"
                entry["ended_at"] = _now_utc()
                entry["fail_reason"] = "EST_INPUT_TOKENS_MISMATCH"
                entry["note"] = (
                    f"EST_INPUT_TOKENS_MISMATCH（97945-②）：冻结 est={spec.est_input_tokens}，"
                    f"实际渲染按 chars_per_token={chars_per_token} 复算={expected_est}"
                    f"（渲染 {len(actual_prompt)} 字符）——不一致即停止，不默许偏差；"
                    "以本入口计算值为准，外层脚本不再维护另一套估算公式"
                )
                _write_ledger(ledger_path, ledger)
                continue
        # 95921-②/95938-③ 前瞻性检查：请求前把下一请求**全部预计消耗**纳入判定
        # ——预计输入 + 单请求输出上限 + 余量（5%）；任一使累计触顶即停。
        # 预估缺省（0）时仅按累计判定（不阻塞未配置预估的既有任务）。
        margin = margin_tokens_for(spec.est_input_tokens)
        # 96462-③：超时（usage unknown）任务的 est 估算占用不从预算释放——
        # 累计进 projected，防止把超时当作释放全部预算导致低估
        est_reserved_total = sum(e.get("est_reserved", 0) for e in ledger["tasks"].values())
        projected = (
            ledger["usage_total"] + est_reserved_total + spec.est_input_tokens + output_cap + margin
        )
        if spec.est_input_tokens > 0 and projected >= pre_call_cap:
            entry["status"] = "BUDGET_STOPPED_LOOKAHEAD"
            est_reserved_total = sum(e.get("est_reserved", 0) for e in ledger["tasks"].values())
            entry["note"] = (
                f"前瞻停止：累计 {ledger['usage_total']} + 保留估算占用 {est_reserved_total}"
                f" + 预估输入 {spec.est_input_tokens}"
                f" + 输出上限 {output_cap} + 余量 {margin}"
                f" = {projected} ≥ 控制上限 {pre_call_cap}（请求前判定，未发起调用）"
            )
            _write_ledger(ledger_path, ledger)
            continue
        # PENDING → CALLING（先记账后调用：中断残留即 UNKNOWN）
        # 96283-②：单一对象任务未定位目标单元 → 转人工确认（不猜测），零调用
        task_text = f"{spec.knowledge_point}{spec.angle}"
        if any(m in task_text for m in _SINGLE_OBJECT_MARKERS) and not spec.target_unit_ids:
            entry["status"] = "FAILED"
            entry["ended_at"] = _now_utc()
            entry["note"] = (
                "单一对象任务未定位出题目标单元（target_unit_ids 为空）——"
                "转人工确认目标后重提任务，不猜测；本任务零调用"
            )
            _write_ledger(ledger_path, ledger)
            continue
        entry["status"] = "CALLING"
        entry["attempt_id"] = f"{spec.task_id}@{spec.run_id}"
        entry["started_at"] = _now_utc()  # 96257：真实开始时间
        _write_ledger(ledger_path, ledger)
        out_dir = output_root / spec.run_id
        try:
            ctx = _make_context(spec)  # 预检在渲染期抛错=输入拒绝

            pipeline = GenerationPipeline(
                effective_provider,
                batch_id=ctx.seed.seed_id.split("-")[0] + "-pack",
                run_id=spec.run_id,
                output_dir=out_dir,
                input_fingerprints={"pack_chunks": spec.keep_chunks},
                model_name=execution_model_name,
                task_knowledge_point=spec.knowledge_point or None,
                task_angle=spec.angle or None,
                target_unit_ids=frozenset(spec.target_unit_ids) or None,
                attempt_id=f"{spec.task_id}@{spec.run_id}",  # 96730：请求档案关联
                existing_case_ids=registry_ids,
                historical_dedup_registry=dedup_registry,
                max_calls=max_calls_per_task,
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
            _mem_usage = 0
            for call_entry in result.provider_call_log:
                if isinstance(call_entry, dict):
                    usage_record = call_entry.get("usage")
                    if isinstance(usage_record, dict):
                        _mem_usage += int(usage_record.get("total_tokens") or 0)
            # 97200-Q1：正常完成也走盘面统一结算（与异常/恢复同一逻辑；
            # 内存值仅交叉校验——不一致以盘面为准并留 usage_source_warning）
            settled = settle_task_usage_from_disk(out_dir)
            usage = _apply_settlement(entry, settled, memory_usage=_mem_usage)
            entry.update(
                {
                    "status": "DONE",
                    "accepted": summary.counts.accepted,
                    "failures_by_code": summary.failures_by_code,
                    "ended_at": _now_utc(),  # 96257：真实结束时间
                }
            )
            ledger["usage_total"] += usage
            # 96474+97200-Q1：实际 usage 到账且该任务无未知用量调用——释放保留
            # 占用（防双计；存在 unknown 调用时不释放，est_reserved_held 留痕）
            if usage > 0 and entry.get("est_reserved") and settled["calls_unknown"] == 0:
                entry["est_reserved_released"] = entry.pop("est_reserved")
            elif usage > 0 and entry.get("est_reserved"):
                entry["est_reserved_held_for_unknown"] = entry["est_reserved"]
            # 95938-①：结构通过≠合格——离线提示层（题外/条件缺失/主体歧义）
            # 命中的候选标记 pending_semantic_review（语义判定交 S3/人工）；
            # 词/bigram 锚定仅辅助筛查，span 精确匹配已由管线硬校验独立保证。
            # 97214-①：删除 95938/96474 遗留重计段——此前在 _apply_settlement 之后
            # 用 isinstance(usage, dict) 重新计数并覆盖 requests_usage_unknown/
            # usage_known_total（与唯一认定规则冲突：usage 只有 prompt_tokens、
            # 缺 total/completion 时结算判 unknown，旧段误判 known）。现统一以
            # settled 为准；未知调用保守预留唯一入口（est+输出上限+5%），账本/
            # 批级索引/预留三方同源。恢复留痕（recovery_note/crash_recovery_note/
            # usage_source_warning）为独立键，普通 note 不覆盖（同处收口声明）。
            if settled["calls_unknown"] > 0:
                entry["est_reserved"] = (
                    spec.est_input_tokens + output_cap + margin_tokens_for(spec.est_input_tokens)
                )
            entry["requests_made"] = int(settled["calls_total"])
            # 98704-③：D1 生产入口模型身份守卫（与 run_d5_gen 同口径）——响应
            # model_reported≠model_configured 或缺失即：候选目录隔离改名（不作为
            # 正常候选）、账本记 PAUSED_MODEL_IDENTITY_*、持久化 pause_state.json、
            # break 不继续后续任务（不重试、不切模型；剩余任务 SKIPPED_PAUSED）
            _identity_fail = None
            # 仅对真实 OpenAICompatProvider 通道的**已完成响应**核对身份（生产
            # 入口）；离线替身（stub 占位值）与异常路径（无 last_call_report，如
            # 404/超时——由 PROVIDER_ERROR/infra/UNKNOWN 既有规则处置，不双计）
            # 不参与本核对
            if settled["calls_total"] > 0 and isinstance(effective_provider, OpenAICompatProvider):
                _last_report = getattr(effective_provider, "last_call_report", None) or {}
                _model_reported = (
                    _last_report.get("model_reported")
                    if "model_configured" in _last_report
                    else None
                )
                if _model_reported is None and "model_configured" not in _last_report:
                    _last_report = {}
                if not _last_report:
                    _model_reported = "__skip__"
                if _model_reported == "__skip__":
                    pass
                elif _model_reported is None:
                    _identity_fail = "MODEL_IDENTITY_UNCONFIRMED"
                elif (
                    _model_reported.strip().lower()
                    != str(_last_report.get("model_configured")).strip().lower()
                ):
                    # 已确认的名称规范化：大小写（历史批次回显 glm-5.3 vs 配置
                    # GLM-5.3 为同一模型）；仅此一项，不做其它别名映射
                    _identity_fail = "MODEL_IDENTITY_MISMATCH"
            if _identity_fail is not None:
                _qdir = out_dir.parent / (out_dir.name + "__quarantined_identity")
                if out_dir.exists():
                    out_dir.rename(_qdir)
                entry["status"] = (
                    "PAUSED_MODEL_IDENTITY_MISMATCH"
                    if _identity_fail == "MODEL_IDENTITY_MISMATCH"
                    else "PAUSED_MODEL_IDENTITY_UNCONFIRMED"
                )
                entry["fail_reason"] = _identity_fail
                entry["identity_quarantined_dir"] = str(_qdir)
                entry["note"] = (
                    f"配置 model={_last_report.get('model_configured')!r}，"
                    f"服务端回显 model_reported={_model_reported!r}——候选隔离不组装、"
                    "暂停持久化，不重试不切模型"
                )
                with open(
                    output_root / "pause_state.json", "w", encoding="utf-8", newline="\n"
                ) as f:
                    json.dump(
                        {
                            "paused": True,
                            "reason": _identity_fail,
                            "task_id": spec.task_id,
                            "model_configured": _last_report.get("model_configured"),
                            "model_reported": _model_reported,
                            "resume_rule": "人工按恢复依据清除后方可继续；不自动重试",
                            "paused_at": _now_utc(),
                        },
                        f,
                        ensure_ascii=False,
                        indent=2,
                    )
                    f.write("\n")
                for _sp in specs:
                    _pe = ledger["tasks"].get(_sp.task_id)
                    if _pe is None:
                        ledger["tasks"][_sp.task_id] = {
                            "status": "SKIPPED_PAUSED",
                            "note": "身份暂停持久化后未执行",
                        }
                    elif _pe.get("status") == "PENDING":
                        _pe["status"] = "SKIPPED_PAUSED"
                        _pe["note"] = "身份暂停持久化后未执行（98704-③）"
                _write_ledger(ledger_path, ledger)
                return ledger
            infra_msgs = []
            if (out_dir / "generation_failures.jsonl").exists():
                for x in (
                    (out_dir / "generation_failures.jsonl").read_text(encoding="utf-8").splitlines()
                ):
                    f = json.loads(x)
                    if f.get("code") == "PROVIDER_ERROR" and _is_infra_failure(
                        str(f.get("message", ""))
                    ):
                        infra_msgs.append(str(f.get("message", ""))[:120])
            if infra_msgs:
                ledger["infra_paused"] = True
                ledger["infra_paused_at"] = _now_utc()  # 96257：真实暂停时间
                ledger["infra_pause_reason"] = (
                    f"基础设施故障（{infra_msgs[0]}）——剩余任务保持 PENDING，"
                    "待网关/配置修复后恢复；本任务失败已如实留痕"
                )
                _write_ledger(ledger_path, ledger)
                break
            if summary.counts.accepted > 0:
                # 96278-④/96283-③：任务目标与出题目标单元传入范围分层
                qr = quality_report(
                    out_dir,
                    task={
                        "knowledge_point": spec.knowledge_point,
                        "angle": spec.angle,
                        "target_unit_ids": spec.target_unit_ids,
                    },
                )
                pending = [i for i in qr.get("needs_semantic_review", [])]
                if pending:
                    entry["semantic_review"] = "pending"
                    entry["semantic_review_items"] = pending
                else:
                    entry["semantic_review"] = "no_program_flags"
                det = qr.get("deterministic", [])
                entry["deterministic_issues"] = det if det else []
                scope = qr.get("scope_failed", [])
                entry["scope_failed"] = scope
                entry["quality_stats"] = qr.get("quality_stats")
            _write_ledger(ledger_path, ledger)
            registry_ids = sorted(set(registry_ids) | {c.case_id for c in result.cases})
        except Exception as exc:  # noqa: BLE001
            # 区分：调用已发生但产物未落完 → 检查 provider_calls 残迹
            pc = out_dir / "provider_calls.jsonl"
            if pc.exists() and pc.read_text(encoding="utf-8").strip():
                entry["status"] = "UNKNOWN"
                entry["ended_at"] = _now_utc()
                entry["note"] = (
                    f"调用后异常（可能已有完整响应未落完产物）：{type(exc).__name__}: {exc}"
                    "——按完整响应恢复，不重新付费生成"
                )
            else:
                entry["status"] = "FAILED"
                entry["ended_at"] = _now_utc()
                entry["note"] = f"{type(exc).__name__}: {exc}"
            # 95966-② + 97200-Q1：异常路径与正常路径同一结算——按持久化调用
            # 记录（provider_calls.jsonl）结算 known usage 并计入 usage_total；
            # 响应及 usage 已保存而后续落盘异常时不再漏计（此前 entry["usage"]
            # 从未置值恒 0，已知用量全被误记 unknown）；未知调用保留预留。
            settled_exc = settle_task_usage_from_disk(out_dir)
            entry["requests_made"] = int(settled_exc["calls_total"])
            _exc_known = _apply_settlement(entry, settled_exc)
            ledger["usage_total"] += _exc_known
            # 95966-③：基础设施故障（认证/路由/模型不存在/配置错误）→ 暂停剩余
            # 任务（保持 PENDING），不连续消耗批准请求；单题质量问题不整批停。
            if _is_infra_failure(f"{type(exc).__name__}: {exc}"):
                ledger["infra_paused"] = True
                ledger["infra_paused_at"] = _now_utc()
                ledger["infra_pause_reason"] = (
                    f"基础设施故障（{type(exc).__name__}: {str(exc)[:120]}）——剩余任务保持 PENDING，"
                    "待网关/配置修复后恢复；已调用任务如实留痕"
                )
                _write_ledger(ledger_path, ledger)
                break
            _write_ledger(ledger_path, ledger)
    _write_ledger(ledger_path, ledger)
    return ledger


# ----------------------------------------------------------------------
# 构造规则建议（94893-补①：可复现规则 + 人工待审登记）
# ----------------------------------------------------------------------

_IDENTITY_HINT = re.compile(r"产品唯一标识|产品全称|承保公司|保险公司\s*[:：]")
_RESTRICTION_HINT = re.compile(r"责任免除|免责条款|事先授权|除外责任")


def suggest_pack(batch_dir: Path, seed_id: str) -> dict[str, Any]:
    """对 seed 全文档给出构造建议：身份块/限制章节/表格配套候选 + 待审项。

    规则可复现：①身份上下文=含身份提示行的 chunk；②适用限制=含责任免除/
    事先授权标题的 chunk（候选，需人工确认章节归属）；③表格=预检自动配套。
    自动无法确认（缺身份块、限制候选为空或多义、主题边界）→ needs_review
    （人工确认后方可成任务，manual=true 记录原因）——不默认完整。
    """
    reader = S1BatchReader(batch_dir=batch_dir, dataset_id="QA-D1", max_seeds=10, batch_id=None)
    selected = {c.seed.seed_id: c for c in reader.check().selected}
    if seed_id not in selected:
        return {"seed_id": seed_id, "error": "seed 不在批次适用列表"}
    ctx = selected[seed_id]
    try:
        idx = build_evidence_unit_index(ctx)
        preflight = "pass"
        tables = sum(1 for i in idx.values() for u in i.units if u.is_table)
        companions = sum(1 for i in idx.values() for u in i.units if u.companion_unit_ids)
    except ValueError as exc:
        return {"seed_id": seed_id, "preflight": "rejected", "reason": str(exc)[:200]}
    identity = [c.chunk_id for c in ctx.chunks if _IDENTITY_HINT.search(c.text)]
    restrictions = [c.chunk_id for c in ctx.chunks if _RESTRICTION_HINT.search(c.text)]
    needs_review: list[dict[str, str]] = []
    if not identity:
        needs_review.append(
            {
                "item": "identity",
                "reason": "未检出身份提示行（产品标识/全称/承保公司）——主题上下文是否足够需人工确认",
            }
        )
    if not restrictions:
        needs_review.append(
            {
                "item": "restriction",
                "reason": "未检出责任免除/事先授权章节——是否存在约束本主题的全局限制需人工确认",
            }
        )
    elif len(restrictions) > 3:
        needs_review.append(
            {
                "item": "restriction",
                "reason": f"限制候选 {len(restrictions)} 个偏多——章节归属需人工逐个确认",
            }
        )
    needs_review.append(
        {
            "item": "theme_boundary",
            "reason": "主题边界（目标知识点 chunk 范围）须人工指定——自动不默认完整",
        }
    )
    return {
        "seed_id": seed_id,
        "preflight": preflight,
        "identity_chunks": identity,
        "restriction_candidates": restrictions,
        "table_units": tables,
        "table_companions": companions,
        "keep_suggestion": "整文档（紧凑缩减前基线）",
        "needs_review": needs_review,
        "manual_required": True,
    }


# ----------------------------------------------------------------------
# 离线质量检查（94893-补③：确定性 vs 语义判断分层；96278：范围违例分层）
# ----------------------------------------------------------------------

_PRODUCT_HINT = re.compile(r"本产品|该产品|这款|[保险]{0,2}产品|计划[A-C]")
_NUM_NO_UNIT = re.compile(r"\d+(?:[,，]\d+)*(?:\.\d+)?(?![%岁天日月年万元次份])")
#: 96278-④：任务文本中的"单一对象"标记（任务侧显式限定才启用范围检查——
#: 不从证据内容猜测任务意图；"单一服务要点"等多要点表述不在标记内）
_SINGLE_OBJECT_MARKERS = ("单一例外", "单一对象", "单一事实", "单问", "固定一个", "不要求列举")
#: 96278-④：开放列举指示词（题面层面）
_ENUMERATIVE_WORDS = ("哪些", "分别", "列举")


def _cited_unit_ids(run_dir: Path) -> list[str]:
    """从 provider_calls 原始响应提取被引用的证据单元 ID（短 ID 或稳定 ID；确定性）。"""
    ids: list[str] = []
    pc = run_dir / "provider_calls.jsonl"
    if not pc.exists():
        return ids
    for line in pc.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        raw = str(json.loads(line).get("raw_response") or "")
        ids.extend(re.findall(r'"unit_id"\s*:\s*"([^"]+)"', raw))
    return list(dict.fromkeys(ids))


def quality_report(
    run_dir: Path,
    *,
    task: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """对单个 run 产物做离线质量检查（不调用模型；不替代 S3 语义验收）。

    96283-③ 范围分层（修正 96278 初版规则）：
    - 删除"单一对象且要点>1 即失败"（会误拒合法多条件答案——同一对象的
      多个条件本就可分别成条要点）；开放列举词仅作提示（open_enumeration_hint）；
    - 确定性隔离仅限"明确违反任务对象/可验证证据范围"：指定 target_unit_ids
      而候选引用的证据单元与目标集合零交集 → non_target_question（用非目标
      单元另起题目）；
    - contextual/同块参考单元可辅助解释：与目标单元并存引用 → 提示
      auxiliary_reference_hint，不判失败（区别"辅助引用"与"另起题目"）。
    仅覆盖可程序确定的违例；知识对象类别漂移等语义问题仍归
    needs_semantic_review——不宣称能自动解决全部语义问题。
    统计：结构接收与范围状态分开；未执行完整范围判断（无任务目标或未指定
    出题目标单元）→ scope_status=unverified，不默认 scope_ok；内部修订可用
    由人工修订记录另行维护（与模型首试成功分开）。
    """
    cands_path = run_dir / "candidates.jsonl"
    if not cands_path.exists():
        return {"run": run_dir.name, "error": "无 candidates.jsonl"}
    out: dict[str, Any] = {
        "run": run_dir.name,
        "deterministic": [],
        "needs_semantic_review": [],
        "scope_failed": [],
    }
    # 任务侧信息（显式限定才启用；不从内容猜测意图）
    task_text = ""
    single_object_task = False
    target_ids: set[str] = set()
    if task is not None:
        task_text = f"{task.get('knowledge_point') or ''}{task.get('angle') or ''}"
        single_object_task = any(m in task_text for m in _SINGLE_OBJECT_MARKERS)
        target_ids = set(task.get("target_unit_ids") or [])
    # 被引用单元 → 角色/稳定 ID（short_id 与 stable_unit_id 双映射；目标集合
    # 匹配统一在稳定 ID 空间进行——短 ID 为 run 级标识不可跨 run 比较）
    unit_roles: dict[str, str] = {}
    short_to_stable: dict[str, str] = {}
    uids_path = run_dir / "evidence_unit_short_ids.json"
    if uids_path.exists():
        for u in json.loads(uids_path.read_text(encoding="utf-8")):
            role = u.get("role") or ""
            unit_roles[u.get("short_id")] = role
            if u.get("stable_unit_id"):
                unit_roles[u["stable_unit_id"]] = role
                short_to_stable[u.get("short_id")] = u["stable_unit_id"]
    cited = _cited_unit_ids(run_dir)
    cited_stable = {short_to_stable.get(u, u) for u in cited}
    case_ids: list[str] = []
    structural = 0
    for line in cands_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        case = rec["case"]
        cid = case["case_id"]
        case_ids.append(cid)
        structural += 1
        facts = json.loads((run_dir / "verification_facts.json").read_text(encoding="utf-8")).get(
            case["case_id"], []
        )
        # 确定性：要点精确重复 / 空
        if len(facts) != len(set(facts)):
            out["deterministic"].append(
                {"case": cid, "issue": "duplicate_points_exact", "detail": "同题要点精确重复"}
            )
        if not all(str(f).strip() for f in facts):
            out["deterministic"].append({"case": cid, "issue": "empty_point"})
        # 96283-③：确定性范围隔离——仅"明确违反任务对象"（目标集合零交集，
        # 匹配在稳定 unit_id 空间）
        if target_ids and cited and not (cited_stable & target_ids):
            out["scope_failed"].append(
                {
                    "case": cid,
                    "issue": "non_target_question",
                    "detail": f"候选引用的证据单元（{sorted(cited)[:6]}）与出题目标集合零交集——用非目标单元另起题目，隔离",
                }
            )
        # 提示层（需语义判断，关键词规则不作验收）
        q = case["question"]
        if single_object_task and any(w in q for w in _ENUMERATIVE_WORDS):
            out["needs_semantic_review"].append(
                {
                    "case": cid,
                    "issue": "open_enumeration_hint",
                    "detail": "单一对象任务而题面含开放列举指示词——是否越出任务对象由人工/S3 判断（仅提示，不隔离）",
                }
            )
        # 96642-④：复合 fact 与原子 fact 并存（0014 模式——重复计分风险）。
        # 确定性判定：某要点是另一要点的连续子串（复合句⊃子句）且两者并存。
        norm_facts = [str(f).strip() for f in facts if str(f).strip()]
        for i2, fa in enumerate(norm_facts):
            for j2, fb in enumerate(norm_facts):
                if i2 != j2 and len(fb) < len(fa) and fb in fa:
                    out["needs_semantic_review"].append(
                        {
                            "case": cid,
                            "issue": "compound_fact_redundancy_hint",
                            "detail": f"要点 {j2 + 1} 为要点 {i2 + 1} 的连续子串（复合句与原子要点并存）——重复计分风险，建议仅保留原子要点（0014 模式）",
                        }
                    )
                    break
        # 96642-④：历史文件改写注入『现行』（0014 模式）——题面/任务含
        # 令号/文号/年份等历史锚，而题面或改写出现『现行』：提示（无独立
        # 有效性证据不得声明现行有效）。
        task_has_historical_anchor = bool(
            re.search(
                r"令第?\d+号|教高〔?\d{4}〕?\d+号|教学\[\d{4}\]\d+号|\d{4}年.*号|据.*文件",
                task_text,
            )
        )
        all_wording = q + "".join(str(p) for p in (case.get("paraphrases") or []))
        if task_has_historical_anchor and "现行" in all_wording:
            out["needs_semantic_review"].append(
                {
                    "case": cid,
                    "issue": "paraphrase_current_wording_hint",
                    "detail": "历史文件（令号/文号锚定）的题面或改写出现『现行』——无独立有效性证据不得声明现行有效，建议改写为原文件版本+施行日期（0014 模式）",
                }
            )
        aux = sorted(u for u in cited if unit_roles.get(u) == "contextual")
        if aux and (not target_ids or (cited_stable & target_ids)):
            out["needs_semantic_review"].append(
                {
                    "case": cid,
                    "issue": "auxiliary_reference_hint",
                    "detail": f"候选辅助引用了上下文单元（{aux[:4]}）——辅助解释可接受，是否越出任务对象由人工/S3 判断（仅提示）",
                }
            )
        if not _PRODUCT_HINT.search(q):
            out["needs_semantic_review"].append(
                {
                    "case": cid,
                    "issue": "no_product_reference_hint",
                    "detail": "题面无明确产品指代提示——是否影响独立可理解性由人工/S3 判断",
                }
            )
        if _NUM_NO_UNIT.search("".join(facts)):
            out["needs_semantic_review"].append(
                {
                    "case": cid,
                    "issue": "numeric_unit_missing_hint",
                    "detail": "要点含数字未检出门单位词——单位是否必要由人工判断",
                }
            )
    failed_cases = {i["case"] for i in out["scope_failed"]}
    # 96283-③：范围状态——未执行完整范围判断不得默认 ok
    if task is None or not target_ids:
        scope_status = "unverified"
    elif failed_cases:
        scope_status = "failed"
    else:
        scope_status = "verified_ok"
    out["quality_stats"] = {
        "structural_accepted": structural,
        "scope_status": scope_status,
        "note": "scope_status=unverified：未指定出题目标单元（或未提供任务目标），完整范围判断未执行，不默认 ok；内部修订可用由人工修订记录维护，与模型首试成功分开统计；语义类漂移归 needs_semantic_review（不宣称自动解决全部语义问题）",
    }
    return out


def knowledge_coverage(ledger: dict[str, Any]) -> dict[str, Any]:
    """知识点覆盖与近重复提示（离线；Jaccard 仅提示不删题）。"""
    kps = [
        t.get("knowledge_point", "") for t in ledger["tasks"].values() if t.get("knowledge_point")
    ]
    dup = len(kps) - len(set(kps))
    hints: list[dict[str, object]] = []
    uniq = list(dict.fromkeys(kps))
    for i in range(len(uniq)):
        for j in range(i + 1, len(uniq)):
            a, b = set(uniq[i]), set(uniq[j])
            if not a or not b:
                continue
            jac = len(a & b) / len(a | b)
            if jac >= NEAR_DUP_JACCARD:
                hints.append(
                    {
                        "pair": [uniq[i][:40], uniq[j][:40]],
                        "jaccard": round(jac, 3),
                        "note": "字符级提示，未校准阈值，不自动删题",
                    }
                )
    return {"knowledge_points_total": len(kps), "exact_duplicates": dup, "near_dup_hints": hints}


# ----------------------------------------------------------------------
# 95938-④：批级接收索引 + 自动交接包（覆盖全部任务/请求/失败/重试）
# ----------------------------------------------------------------------


def batch_intake_index(output_root: Path) -> dict[str, Any]:
    """批级接收索引：ledger 全部任务 + 各 run 请求级明细（含失败/恢复现场）。

    usage_total 以 ledger 为准——单目录 summary.provider.calls_total 是目录级，
    不冒充全批。
    """
    ledger = json.loads((output_root / LEDGER_FILENAME).read_text(encoding="utf-8"))
    runs: list[dict[str, Any]] = []
    for d in sorted(output_root.iterdir()):
        if not d.is_dir() or d.name.endswith("_interrupted_evidence"):
            continue
        calls_p = d / "provider_calls.jsonl"
        calls = []
        if calls_p.exists():
            calls = [
                json.loads(x) for x in calls_p.read_text(encoding="utf-8").splitlines() if x.strip()
            ]
        fails_p = d / "generation_failures.jsonl"
        fails = []
        if fails_p.exists():
            fails = [
                json.loads(x) for x in fails_p.read_text(encoding="utf-8").splitlines() if x.strip()
            ]
        # 97208-Q7：批级索引与结算/DONE 分支同一认定规则（唯一入口
        # settle_task_usage_from_disk/_usage_total_value——推导/非法/合法0/缺失
        # 行为一致，重算不吞 unknown 标记）
        _settled = settle_task_usage_from_disk(d)
        usage_known = _settled["known_usage"]
        usage_unknown_calls = _settled["calls_unknown"]
        runs.append(
            {
                "run_id": d.name,
                "requests": [
                    {
                        "seed": c.get("seed_id"),
                        "usage": c.get("usage"),
                        "finish": c.get("finish_reason"),
                        "prompt_fingerprint": c.get("prompt_fingerprint"),
                    }
                    for c in calls
                ],
                "failures": [
                    {
                        "seed": f.get("seed_id"),
                        "code": f.get("code"),
                        "attempt": f.get("attempt_no"),
                    }
                    for f in fails
                ],
                "retry_evidence": (output_root / (d.name + "_interrupted_evidence")).is_dir(),
                "usage_known_sum": usage_known,
                "requests_usage_unknown": usage_unknown_calls,
                "usage_note": (
                    f"{usage_unknown_calls} 个请求 usage 不可得（unknown/null）——不宣称其 tokens 或计费为 0"
                    if usage_unknown_calls
                    else None
                ),
            }
        )
    return {
        "batch_scope": "task_ledger 全部任务（含失败/停止/恢复）+ 各 run 请求级明细",
        "tasks": ledger["tasks"],
        "usage_total_batch": ledger["usage_total"],
        "usage_total_batch_note": "仅累计**已知** usage；unknown usage 请求数见各 run requests_usage_unknown，不计 0 计费",
        "runs": runs,
        "note": "目录级 summary 不冒充全批——全批以本索引 usage_total_batch 为准",
    }


#: 97463-①：包内容级别合法枚举——仅 public/controlled，非法值在创建/覆盖
#: 任何目标产物之前拒绝（不产生伪标 public 的包；已有文件不误删）
CONTENT_LEVELS = ("public", "controlled")


def _validate_content_level(content_level: str) -> None:
    if content_level not in CONTENT_LEVELS:
        raise ValueError(
            f"content_level 非法：{content_level!r}——仅接受 "
            f"{list(CONTENT_LEVELS)}（97463-①：非法值在创建产物前拒绝）"
        )


def build_handover_package(
    output_root: Path,
    *,
    dest_dir: Path,
    name: str = "batch_handover",
    content_level: str = "public",
) -> dict[str, Any]:
    _validate_content_level(content_level)
    """自动交接包：批级索引 + 各 run 产物 + 范围清单 + SHA256SUMS（打包前复验）。

    97388-①/②：**内容级别与请求正文开关分离**——
    - content_level（"public" 默认 / "controlled"）控制**整个包的内容级别**；
    - include_request_bodies 已被 content_level 取代：public 模式请求正文一律
      不入包（仅存档索引）；controlled 模式正文入包且 MANIFEST 标 level；
    - 公开模式 provider_calls.jsonl **白名单化**——保留关联键（batch/run/seed/
      指纹/call_status/response_id）与状态/用量/长度/sha，剥离 raw_response、
      message_extra_fields（reasoning/tool 内容）及任何正文预览；候选/facts/
      源 chunk 引用仍默认受控（公开包仍可能含语料引用，对外分发须另行审批）；
    - **不得宣称剥一个字段整包即公开**——MANIFEST 标明 content_level。
    """
    import hashlib
    import shutil
    import zipfile

    stage = dest_dir / f"{name}_stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    idx = batch_intake_index(output_root)
    if content_level == "public":
        # 97463-②：批级索引最小指标投影——不直接复制完整任务条目
        # （note/kp/angle/fail_reason 等自由文本不入公开面）
        tasks_proj = {}
        for tid, e in idx.get("tasks", {}).items():
            tasks_proj[tid] = {
                "status": e.get("status"),
                "accepted": e.get("accepted"),
                "usage": e.get("usage"),
                "run_id": e.get("run_id"),
            }
        idx_public = {
            "schema_version": idx.get("schema_version"),
            "batch": idx.get("batch"),
            "usage_total": idx.get("usage_total"),
            "tasks_projection": tasks_proj,
            "runs": idx.get("runs"),  # run 级请求明细已白名单化/仅含 metrics
        }
        (stage / "batch_intake_index.json").write_text(
            json.dumps(idx_public, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    else:
        (stage / "batch_intake_index.json").write_text(
            json.dumps(idx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    included: list[str] = []
    # 97463-②：公开导出改为**明确允许的文件与字段**——不再"其余 json/jsonl 原样复制"。
    # 白名单文件：provider_calls.jsonl（字段投影）、generation_summary.json（最小指标）、
    # evidence_unit_short_ids.json（短 ID 映射，无私有正文）；其余仅 controlled。
    _PC_PUBLIC_KEYS = (
        "batch_id",
        "run_id",
        "seed_id",
        "prompt_fingerprint",
        "call_status",
        "attempted_at",
        "target_model",
        "http_status",
        "error_type",
        "server_request_id",
        "usage_available",
        "model_configured",
        "model_reported",
        "finish_reason",
        "latency_ms",
        "response_id",
        "tool_calls_present",
        "call_ref",
        "request_params",
    )
    _FAILURE_PUBLIC_KEYS = (
        "batch_id",
        "seed_id",
        "code",
        "attempt_no",
        "prompt_fingerprint",
        "call_attempted",
        "call_ref",
        "run_id",
    )

    def _sanitize_provider_call(rec: dict[str, Any]) -> dict[str, Any]:
        # 97463-③：字段投影按明确类型——数值/布尔直通；自由文本不凭名称放行
        out: dict[str, Any] = {}
        for k in _PC_PUBLIC_KEYS:
            if k not in rec:
                continue
            v: Any = rec[k]
            if k in (
                "batch_id",
                "run_id",
                "seed_id",
                "prompt_fingerprint",
                "call_status",
                "attempted_at",
                "response_id",
                "target_model",
                "model_configured",
                "model_reported",
                "finish_reason",
                "error_type",
            ):
                out[k] = v if isinstance(v, (str, int, float, bool)) else repr(v)[:60]
            elif k in ("http_status", "latency_ms", "call_ref", "usage_available"):
                out[k] = v if isinstance(v, (int, float, bool)) else None
            elif k == "request_params":
                out[k] = (
                    {kk: vv for kk, vv in (v or {}).items() if isinstance(vv, (int, float, bool))}
                    if isinstance(v, dict)
                    else None
                )
        usage = rec.get("usage")
        if isinstance(usage, dict):
            out["usage"] = {
                kk: usage.get(kk)
                for kk in (
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "completion_tokens_details",
                )
                if kk in usage
            }
        mef = rec.get("message_extra_fields")
        if isinstance(mef, dict):
            out["message_extra_fields"] = {
                k: {kk: v.get(kk) for kk in ("present", "len", "sha256") if kk in v}
                for k, v in mef.items()
                if isinstance(v, dict)
            }
        return out

    def _project_failure(rec: dict[str, Any]) -> dict[str, Any]:
        # 97463-②：failures 白名单——身份/失败码/调用关联/状态；自由文本不入公开面
        return {k: rec[k] for k in _FAILURE_PUBLIC_KEYS if k in rec}

    def _project_summary(s: dict[str, Any]) -> dict[str, Any]:
        # 97463-②：批级索引最小指标投影——不直接复制完整任务条目
        tasks_proj: dict[str, Any] = {}
        for tid, e in s.get("tasks", {}).items():
            tasks_proj[tid] = {
                "status": e.get("status"),
                "accepted": e.get("accepted"),
                "usage": e.get("usage"),
                "run_id": e.get("run_id"),
                "unit_revision": e.get("unit_revision"),
            }
        return {
            k: s.get(k)
            for k in (
                "schema_version",
                "batch_id",
                "run_id",
                "dataset_id",
                "generated_at",
                "pipeline_version",
                "provider",
                "template",
                "counts",
                "failures_by_code",
                "provider_calls",
                "relevance_grade_review",
                "terminal_state_closure",
                "pending_items",
            )
        } | {"tasks_projection": tasks_proj}

    controlled_paths: list[str] = []
    for d in sorted(output_root.iterdir()):
        if not d.is_dir():
            continue
        run_rel = f"runs/{d.name}"
        for f in sorted(d.iterdir()):
            if not (
                f.is_file() and (f.suffix in (".jsonl", ".json") or f.name.endswith("_console.log"))
            ):
                continue
            if content_level == "public":
                if f.name == "provider_calls.jsonl":
                    sanitized = []
                    for line in f.read_text(encoding="utf-8").splitlines():
                        if not line.strip():
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        sanitized.append(
                            json.dumps(_sanitize_provider_call(rec), ensure_ascii=False)
                        )
                    target = stage / run_rel / f.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("\n".join(sanitized) + "\n", encoding="utf-8", newline="\n")
                    included.append(f"{run_rel}/{f.name}(sanitized)")
                    continue
                if f.name == "generation_summary.json":
                    try:
                        s_full = json.loads(f.read_text(encoding="utf-8"))
                    except json.JSONDecodeError:
                        continue
                    target = stage / run_rel / f.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(
                        json.dumps(_project_summary(s_full), ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                        newline="\n",
                    )
                    included.append(f"{run_rel}/{f.name}(projected)")
                    continue
                if f.name == "generation_failures.jsonl":
                    proj = []
                    for line in f.read_text(encoding="utf-8").splitlines():
                        if not line.strip():
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        proj.append(json.dumps(_project_failure(rec), ensure_ascii=False))
                    target = stage / run_rel / f.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("\n".join(proj) + "\n", encoding="utf-8", newline="\n")
                    included.append(f"{run_rel}/{f.name}(projected)")
                    continue
                if f.name == "evidence_unit_short_ids.json":
                    target = stage / run_rel / f.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(f.read_bytes())
                    included.append(f"{run_rel}/{f.name}")
                    continue
                controlled_paths.append(f"{run_rel}/{f.name}")
                continue
            target = stage / run_rel / f.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(f.read_bytes())
            included.append(f"{run_rel}/{f.name}")
    # 97463-②：task_ledger.json 位于 output_root 顶层（非 run 子目录）——controlled 复制
    ledger_file = output_root / LEDGER_FILENAME
    if ledger_file.exists() and content_level == "controlled":
        (stage / LEDGER_FILENAME).write_bytes(ledger_file.read_bytes())
        included.append(LEDGER_FILENAME)
    manifest = {
        "scope": "task_ledger + run 产物。公开模式=白名单文件投影（provider_calls 摘要化/summary 投影/failures 投影/短 ID 映射）；"
        "candidates/facts/源 chunk/完整调用档案仅 controlled（相对引用见 controlled_only_paths）。",
        "diagnostic_status": "测试态（is_test_output=true）；无正式 S3 报告——如实缺失不补造",
        "semantic_review": {t: e.get("semantic_review", "n/a") for t, e in idx["tasks"].items()},
        # 97463-②：包内容级别——public=白名单文件投影（candidates/facts/源 chunk/
        # 完整调用档案仅 controlled，相对引用见 controlled_only_paths）
        "content_level": (
            "controlled_audit_package" if content_level == "controlled" else "public"
        ),
        # 97463-②：public 包未含的受控文件相对引用清单（不暴露本机绝对目录）
        "controlled_only_paths": (
            sorted(set(controlled_paths)) if content_level == "public" else []
        ),
    }
    # 97200-Q2：请求存档索引（公开包仅索引/指纹/脱敏元数据；正文只入受控审计包）
    archive_index: dict[str, Any] = {"policy": manifest["content_level"], "runs": {}}
    for d in sorted(output_root.iterdir()):
        if not d.is_dir():
            continue
        arc = d / "request_archive"
        if not arc.exists():
            continue
        run_entries: list[dict[str, Any]] = []
        for f in sorted(arc.iterdir()):
            if not f.is_file():
                continue
            h = hashlib.sha256(f.read_bytes()).hexdigest()
            item: dict[str, Any] = {
                "file": f.name,
                "sha256": h,
                "bytes": f.stat().st_size,
                # 97463-③：受控路径以相对引用表示，不暴露本机绝对目录
                "controlled_archive_ref": f"gen_run/{output_root.name}/{d.name}/request_archive/{f.name}",
            }
            if f.name.endswith("_request_meta.json"):
                try:
                    meta = json.loads(f.read_text(encoding="utf-8"))
                    item["prompt_fingerprint"] = meta.get("prompt_fingerprint")
                    item["attempt_id"] = meta.get("attempt_id")
                except json.JSONDecodeError:
                    pass
            body = content_level == "controlled" or not f.name.endswith("_request_body.txt")
            item["included_in_package"] = body
            run_entries.append(item)
            if body:
                target = stage / "runs" / d.name / "request_archive" / f.name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(f.read_bytes())
                included.append(f"runs/{d.name}/request_archive/{f.name}")
        if run_entries:
            archive_index["runs"][d.name] = run_entries
    (stage / "request_archive_index.json").write_text(
        json.dumps(archive_index, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (stage / "MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )

    def _sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    sums = [
        f"{_sha(p)}  {p.relative_to(stage).as_posix()}"
        for p in sorted(stage.rglob("*"))
        if p.is_file() and p.name != "SHA256SUMS.txt"
    ]
    (stage / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8", newline="\n")
    for line in (stage / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        h, n = line.split("  ", 1)
        assert _sha(stage / n) == h, f"打包前复验失败：{n}"
    zpath = dest_dir / f"{name}.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(stage.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(stage))
    shutil.rmtree(stage)
    return {"package": str(zpath), "sha256": _sha(zpath), "files": len(included) + 3}


__all__ = [
    "LEDGER_FILENAME",
    "NEAR_DUP_JACCARD",
    "TaskSpec",
    "batch_intake_index",
    "build_handover_package",
    "knowledge_coverage",
    "load_or_init_ledger",
    "quality_report",
    "run_batch",
    "suggest_pack",
]
