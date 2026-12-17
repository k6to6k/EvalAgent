"""QA-D5 生成执行入口（需求 97945-⑤）：独立 D5 模板，零调用计划 + 真实执行路径。

**与 D1 生成入口的关系**：本模块是 QA-D5 的独立执行入口——不把 QA-D1 的
units prompt 模板直接拿来当 D5 模板（D1 判分是 gold_doc_ids 命中，D5 判分
是 answer 文本的 faithfulness / correctness，两者 Case Schema 与判分口径
不同，见 qad5.py 模块说明）。模板独立版本号，D5 prompt 结构为：
有序上下文快照（chunk_id + 原文逐字）→ 任务意图 → **人工登记的参考事实**
（服务×维度表格 / 条款分列，每条附逐字 evidence_span）→ 输出 JSON 要求
（question/paraphrases/gold_answer/key_facts/required_citations）。

**复用既有路径**：
- 预算公式与 pack_runner 同源：est = ceil(len(prompt) / chars_per_token)
  （budget_config.chars_per_token），执行前瞻 = est + 输出上限 + 5% 余量；
- provider 复用 OpenAICompatProvider（reasoning_effort / 输出上限随既有链路）；
- 候选结构复用 qad5.D5Case（§3.3 独立建模），写盘复用 qad3.write_case
  （candidates.jsonl + summary.json + LF 落盘）；
- 编号复用 qad5.build_qad5_allocator。

**预算保护默认生效（97945-①同口径）**：run_d5_gen 的 est_verify 默认
True——冻结 est 与实际渲染复算精确匹配，不一致即调用前拒绝（0 调用）；
参考事实 evidence_span 必须逐字命中上下文快照，否则计划阶段即拒绝。

**本轮（97945）交付**：plan_d5_gen（零调用计划——逐任务 prompt 指纹/
上下文快照指纹/est/输出上限/总预算）+ run_d5_gen（真实执行入口，本轮
不调用；调用须另行批准）。参考事实是**人工登记的任务规格**，不是模型
输出，不冒充候选。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from openkb_eval.datasets.builder.s2_generate.budget import margin_tokens_for
from openkb_eval.datasets.builder.s2_generate.qad5 import (
    OPEN_QUESTIONS,
    QAD5_DATASET_ID,
    QAD5_PIPELINE_VERSION,
)

QAD5_GEN_TEMPLATE_VERSION = "s2-qad5-gen/0.2.0-draft"
#: 拟用模型（沿用既有网关授权）；实际调用前须按当前口径确认配置
QAD5_GEN_MODEL_PROPOSED = "GLM-5.3"
#: 103983 核正：最终请求参数绑定（已验证 D5 配置）——固定 seed=20261029，不再按
#: 任务 id CRC32 派生。历史 crc32(task_id) 口径的执行与对账（97979/98141）留档
#: 不改；本变更为 103983 指令的参数统一，随冻结清单同步登记。
QAD5_GEN_TEMPERATURE = 0.2
QAD5_GEN_SEED = 20261029

D5_GEN_DEFAULT_OUTPUT_TOKENS = 8192

#: 默认 chars_per_token 与 pack_runner 同源（budget 显式配置缺失时计划阶段
#: 也要求显式给出——不编造默认）
D5_GEN_FALLBACK_CHARS_PER_TOKEN = 1.633


class D5GenTaskSpec(BaseModel):
    """D5 生成任务规格：有序上下文快照 + 参考事实 + 逐任务预算字段。"""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    doc_id: str = Field(min_length=1)
    question_intent: str = Field(min_length=1)
    # 有序上下文快照：[{chunk_id, text}]——按实际喂给模型的顺序登记
    context_chunks: list[dict[str, str]] = Field(min_length=1)
    # 参考事实（人工登记，非模型输出）：[{group, facet, fact, evidence_span}]
    # T1 形态：group=服务名 facet=比较维度；T2 形态：group=条款 facet=主体/行为/后果/例外
    reference_facts: list[dict[str, str]] = Field(min_length=1)
    # 冻结输入估算：0=未冻结（计划阶段由实际渲染复算填入；执行阶段 0≠复算值
    # 会触发 est 核对拒绝，不会静默放行）
    est_input_tokens: int = Field(default=0, ge=0)
    max_output_tokens: int = Field(default=D5_GEN_DEFAULT_OUTPUT_TOKENS, gt=0)
    batch_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)

    @field_validator("context_chunks")
    @classmethod
    def _check_chunks(cls, v: list[dict[str, str]]) -> list[dict[str, str]]:
        for i, c in enumerate(v):
            if not c.get("chunk_id") or not c.get("text"):
                raise ValueError(f"context_chunks[{i}] 缺 chunk_id/text")
        ids = [c["chunk_id"] for c in v]
        if len(set(ids)) != len(ids):
            raise ValueError(f"context_chunks chunk_id 重复：{ids}")
        return v


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def snapshot_text(spec: D5GenTaskSpec) -> str:
    """有序上下文快照（与 prompt 内嵌块逐字节一致）。

    计划与执行共用同一函数——快照指纹 sha256 是按该块实际文本计算，
    不用整个语料库代替（草案：faithfulness context=实际输入有序快照）。
    """
    return "\n\n".join(f"[{c['chunk_id']}]\n{c['text']}" for c in spec.context_chunks)


def facts_block(spec: D5GenTaskSpec) -> str:
    """参考事实块（人工登记规格）——每条=原子事实+逐字证据 span。"""
    lines = []
    for i, f in enumerate(spec.reference_facts):
        lines.append(f"{i}. [{f['group']}|{f['facet']}] {f['fact']}（依据：{f['evidence_span']}）")
    return "\n".join(lines)


def render_d5_gen_prompt(spec: D5GenTaskSpec) -> str:
    """D5 独立模板渲染（版本号 QAD5_GEN_TEMPLATE_VERSION）——非 D1 模板。

    输入只含：有序上下文快照、任务意图、人工登记参考事实池、输出 JSON 要求；
    不含 D1 的 evidence units / answer_points 判分结构。
    97979-②③口径：参考事实=**池**（仅取题面所问范围，不机械全塞；
    缺失值/条件/例外不靠常识补齐）；evidence_span 逐字复制快照原文
    （保留 OCR 原始形态）；要点与 gold_answer 允许正常概括（不要求为
    原文连续子串）。
    """
    snap = snapshot_text(spec)
    facts = facts_block(spec)
    return (
        "你是评测数据集 QA-D5（端到端问答诊断题）的出题助手。请基于给定的"
        "上下文快照与参考事实池，产出 1 道诊断题候选（JSON）。\n\n"
        f"[模板版本] {QAD5_GEN_TEMPLATE_VERSION}\n"
        "[上下文快照（有序，chunk_id 标记位置；判分按此快照核对忠实性）]\n"
        f"{snap}\n\n"
        "[任务意图]\n"
        f"{spec.question_intent}\n\n"
        "[参考事实池（人工登记，逐字依据已附；仅取实际题面所问范围）]\n"
        f"{facts}\n\n"
        "[输出 JSON 要求]\n"
        '{"status": "generated", "question": "...", "paraphrases": ["...", "..."], '
        '"gold_answer": "...", "key_facts": [{"fact": "...", "evidence_span": "..."}], '
        '"difficulty": "medium"}\n'
        "约束：1) key_facts 仅覆盖实际题面所问范围（从池中选择，不机械全塞）；"
        "2) evidence_span 须逐字复制快照原文（保留 OCR 原始形态含空格/异体字，"
        "不得静默改写或规范化）；fact 与 gold_answer 允许正常概括表述，"
        "不要求是原文连续子串；3) 快照未提供的取值、条件、例外一律不写，"
        "不靠常识补齐；4) gold_answer 覆盖全部 key_facts 且不得引入快照外事实；"
        "5) 只输出 JSON。"
    )


def _render_prompt_for_est(spec: D5GenTaskSpec) -> str:
    """est 复算统一入口——与执行渲染同一函数（pack_runner 同口径）。"""
    return render_d5_gen_prompt(spec)


def _check_reference_facts(spec: D5GenTaskSpec) -> list[str]:
    """参考事实逐字核对：evidence_span 必须命中有序上下文快照。"""
    snap = snapshot_text(spec)
    issues = []
    for i, f in enumerate(spec.reference_facts):
        span = f.get("evidence_span", "")
        if not span:
            issues.append(f"[{spec.task_id}] reference_facts[{i}] 缺 evidence_span")
        elif span not in snap:
            issues.append(f"[{spec.task_id}] reference_facts[{i}] evidence_span 不在上下文快照内")
    return issues


def plan_d5_gen(
    specs: list[D5GenTaskSpec],
    *,
    chars_per_token: float,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """D5 零调用计划：逐任务 prompt/快照指纹 + est + 输出上限 + 总预算。

    - est 与 pack_runner 同源：ceil(len(prompt)/chars_per_token)；
    - 总预算口径与执行前瞻同源：est + 输出上限 + 5% 余量（逐任务求和）；
    - 参考事实 span 不命中即拒绝计划（规格不完整不进入执行）；
    - 不发起任何模型调用。
    """
    if chars_per_token <= 0:
        raise ValueError(f"chars_per_token 必须为正数，得到 {chars_per_token}")
    issues: list[str] = []
    for spec in specs:
        issues.extend(_check_reference_facts(spec))
    if issues:
        raise ValueError("D5 计划校验未通过：" + " | ".join(issues)[:600])

    tasks: list[dict[str, Any]] = []
    est_total = 0
    out_total = 0
    projected_total = 0
    for spec in specs:
        prompt = _render_prompt_for_est(spec)
        est = math.ceil(len(prompt) / chars_per_token)
        margin = margin_tokens_for(est)
        projected = est + spec.max_output_tokens + margin
        est_total += est
        out_total += spec.max_output_tokens
        projected_total += projected
        tasks.append(
            {
                "task_id": spec.task_id,
                "doc_id": spec.doc_id,
                "batch_id": spec.batch_id,
                "run_id": spec.run_id,
                "question_intent": spec.question_intent,
                "context_chunk_ids": [c["chunk_id"] for c in spec.context_chunks],
                "context_chars": len(snapshot_text(spec)),
                "context_snapshot_sha256": _sha256(snapshot_text(spec)),
                "prompt_chars": len(prompt),
                "prompt_sha256": _sha256(prompt),
                "est_input_tokens": est,
                "max_output_tokens": spec.max_output_tokens,
                "margin_tokens": margin,
                "projected_tokens": projected,
                "reference_fact_count": len(spec.reference_facts),
                "reference_fact_groups": sorted({f["group"] for f in spec.reference_facts}),
            }
        )
    plan: dict[str, Any] = {
        "schema_version": "d5-gen-plan/1",
        "dataset_id": QAD5_DATASET_ID,
        "model_proposed": QAD5_GEN_MODEL_PROPOSED,
        "pipeline_version": QAD5_PIPELINE_VERSION,
        "template_version": QAD5_GEN_TEMPLATE_VERSION,
        "template_note": "D5 独立模板——未复用 QA-D1 units prompt 模板（判分口径不同）",
        "chars_per_token": chars_per_token,
        "est_formula": "ceil(len(prompt)/chars_per_token)——与 pack_runner 同源",
        "zero_model_calls": True,
        "reference_facts_note": "参考事实为人工登记任务规格（非模型输出，不标候选）",
        "tasks": tasks,
        "totals": {
            "task_count": len(tasks),
            "est_input_tokens_total": est_total,
            "max_output_tokens_total": out_total,
            "margin_tokens_total": margin_tokens_for(est_total),
            "projected_total": projected_total,
        },
        "open_questions": OPEN_QUESTIONS,
        "planned_at": datetime.now(timezone.utc).isoformat(),
    }
    if out_path is not None:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(plan, f, ensure_ascii=False, indent=2)
            f.write("\n")
    return plan


def parse_d5_response(
    raw: str, *, context_snapshot: str, task_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    """解析模型 D5 输出并做结构层校验（返回 (record, fail_reason)）。

    校验：合法 JSON / status=generated / key_facts 非空且 evidence_span
    逐字命中上下文快照 / paraphrases≥2。失败返回 fail_reason（不产候选）。
    99313：剥离 markdown 围栏后再解析——部分模型以 ```json…``` 包裹 JSON
    输出；直接 json.loads(raw) 会误判 PARSE_INVALID_JSON（围栏≠内容问题，
    剥离后逐字校验全部照常执行）。
    """
    stripped = raw
    fence = re.search(r"^```[a-zA-Z]*\s*\n(.*?)\n?```\s*$", raw, re.S)
    if fence:
        stripped = fence.group(1)
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return None, "PARSE_INVALID_JSON"
    if not isinstance(data, dict):
        return None, "PARSE_INVALID_STRUCTURE"
    if data.get("status") != "generated":
        return None, str(data.get("status") or "STATUS_MISSING")
    for field in ("question", "gold_answer", "key_facts"):
        if not data.get(field):
            return None, f"PARSE_MISSING_{field.upper()}"
    paraphrases = data.get("paraphrases")
    if not isinstance(paraphrases, list) or len(paraphrases) < 2:
        return None, "PARSE_MISSING_PARAPHRASES"
    kfs = data["key_facts"]
    if not isinstance(kfs, list):
        return None, "PARSE_INVALID_KEY_FACTS"
    for i, kf in enumerate(kfs):
        span = (kf or {}).get("evidence_span", "")
        if span not in context_snapshot:
            return None, f"FACTS_SPAN_OUT_OF_CONTEXT_{i}"
    return data, None


def run_d5_gen(
    specs: list[D5GenTaskSpec],
    *,
    provider: Any,
    model: str,
    output_root: Path,
    data_root: Path,
    chars_per_token: float,
    pre_call_cap: int,
    est_verify: bool = True,  # 默认生效——与 97945-① 同口径，外层不得依赖关闭
    id_scan_root: Path | None = None,  # 98973-②：统一权威登记范围（历史执行产物根）
    reserved_case_ids: list[str] | None = None,  # 109185：预留号段（只登记不分配）
) -> dict[str, Any]:
    """D5 真实执行入口（本轮零调用——调用须另行批准）。

    门控链（与 pack_runner 同口径）：
    ① 参考事实 span 逐字命中（规格不完整拒绝）；
    ② est 与实际渲染复算精确匹配（est_verify 默认 True，不一致即 0 调用失败）；
    ③ 预算累计 + 前瞻（est + 输出上限 + 5% 余量）触顶即停（BUDGET_STOPPED_LOOKAHEAD）；
    ④ 逐任务单次调用 + 结构层校验（span 命中快照）；
    ⑤ 候选组装为 qad5.D5Case 形态并写盘（delivery digest 自检）。

    reserved_case_ids（109185）：调用方显式声明的预留编号（如二批失败件
    回收预留 0259~0263）——并入 allocator 占用集但不由本批分配；与已扫描
    编号重复时抛错（防误把在用号当预留）。
    """
    from openkb_eval.datasets.builder.s2_generate.qad3 import write_case
    from openkb_eval.datasets.builder.s2_generate.qad5 import D5Case, build_qad5_allocator

    if chars_per_token <= 0:
        raise ValueError(f"chars_per_token 必须为正数，得到 {chars_per_token}")
    issues: list[str] = []
    for spec in specs:
        issues.extend(_check_reference_facts(spec))
    if issues:
        raise ValueError("D5 执行校验未通过：" + " | ".join(issues)[:600])

    output_root = Path(output_root)
    # 98141-②：持久化暂停守卫——既有 pause_state.json（异模型/无法确认时写入）
    # 未被人工清除前拒绝再次执行（不自动续跑，不自动重试）
    pause_state_path = output_root / "pause_state.json"
    if pause_state_path.exists():
        raise ValueError(
            f"存在持久化暂停状态，拒绝执行（需人工确认恢复依据后清除）：{pause_state_path}"
        )
    allocator = build_qad5_allocator(Path(data_root))
    # 98973-②：统一权威登记范围——id_scan_root 提供时并入既有编号扫描（与
    # run_batch 的 id_scan_root 同机制；复用 scan_qad3_allocated_ids 的递归
    # 扫描，不新增编号框架）。修复只扫 data_root 漏计历史 QAD5 编号的同类
    # 撞号缺陷（98806 恢复件与 98939 批两次发生：T1=0004/恢复=0005 被重配）。
    if id_scan_root is not None:
        from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
        from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids

        existing = {
            cid
            for root in (Path(data_root), Path(id_scan_root))
            for cid in scan_qad3_allocated_ids(Path(root))
            if cid.startswith("QAD5-")
        }
        allocator = CaseIdAllocator.from_existing_ids(sorted(existing), dataset_id=QAD5_DATASET_ID)
    if reserved_case_ids:
        scanned = set(getattr(allocator, "_assigned", set()))
        for cid in reserved_case_ids:
            if not cid.startswith("QAD5-"):
                raise ValueError(f"预留编号须为 QAD5-xxxx 形态：{cid}")
            if cid in scanned:
                raise ValueError(f"预留编号与已登记编号冲突：{cid}")
            allocator._assigned.add(cid)  # noqa: SLF001 —— 预留占号（109185 契约入参）
    usage_total = 0
    records: list[dict[str, Any]] = []
    outcomes: list[dict[str, Any]] = []
    provider_calls: list[dict[str, Any]] = []  # 原始调用留痕（raw+params+usage，97979）
    task_ledger: dict[str, dict[str, Any]] = {}
    run_id = specs[0].run_id if specs else ""
    for spec in specs:
        entry: dict[str, Any] = {"task_id": spec.task_id, "status": "PENDING"}
        prompt = _render_prompt_for_est(spec)
        expected_est = math.ceil(len(prompt) / chars_per_token)
        if est_verify and spec.est_input_tokens != expected_est:
            entry["status"] = "FAILED"
            entry["fail_reason"] = "EST_INPUT_TOKENS_MISMATCH"
            entry["note"] = (
                f"冻结 est={spec.est_input_tokens}，实际渲染复算={expected_est}"
                f"（渲染 {len(prompt)} 字符）——不一致即调用前拒绝（0 调用）"
            )
            task_ledger[spec.task_id] = entry
            outcomes.append(
                {
                    "task_id": spec.task_id,
                    "outcome": entry["status"],
                    "fail_reason": entry["fail_reason"],
                }
            )
            continue
        margin = margin_tokens_for(spec.est_input_tokens)
        projected = usage_total + spec.est_input_tokens + spec.max_output_tokens + margin
        if spec.est_input_tokens > 0 and projected >= pre_call_cap:
            entry["status"] = "BUDGET_STOPPED_LOOKAHEAD"
            entry["note"] = (
                f"前瞻停止：累计 {usage_total} + 预估输入 {spec.est_input_tokens}"
                f" + 输出上限 {spec.max_output_tokens} + 余量 {margin} = {projected}"
                f" ≥ 控制上限 {pre_call_cap}（请求前判定，未发起调用）"
            )
            task_ledger[spec.task_id] = entry
            outcomes.append({"task_id": spec.task_id, "outcome": entry["status"]})
            continue
        # PENDING → CALLING → 调用（逐任务单次；103983 核正：固定 seed/温度常量，
        # 与冻结清单最终请求参数绑定一致——不再按任务 id CRC32 派生）
        raw = provider.complete(
            prompt, model=model, temperature=QAD5_GEN_TEMPERATURE, seed=QAD5_GEN_SEED
        )
        report = getattr(provider, "last_call_report", None) or {}
        call_rec: dict[str, Any] = {
            "task_id": spec.task_id,
            "prompt_sha256": _sha256(prompt),
            "raw_response": raw,
        }
        call_rec.update({k: v for k, v in report.items() if k != "usage"})
        call_rec["usage"] = report.get("usage")
        provider_calls.append(call_rec)
        usage = (report.get("usage") or {}).get("total_tokens")
        if usage:
            usage_total += int(usage)
            entry["usage"] = int(usage)
        # 98141-②：响应模型身份守卫——model 回显≠配置模型（异模型）或缺失
        # （无法确认）即：隔离产物（原始响应写入 quarantine，不组装候选）、
        # 记账（task_ledger/outcomes）、持久化暂停（pause_state.json，后续执行
        # 拒绝直至人工清除）、不自动重试（单次调用设计，break 不继续后续任务）
        # 98806：比较统一 98704 已确认的大小写规范化（.strip().lower()）——仅
        # 处理大小写（回显 glm-5.3 vs 配置 GLM-5.3 为同一模型），不扩大为别名
        # 或不同型号等价：deepseek-flash 仍 MISMATCH，回显缺失仍 UNCONFIRMED
        model_reported = report.get("model_reported")
        if model_reported is None:
            identity_fail = "MODEL_IDENTITY_UNCONFIRMED"
        elif str(model_reported).strip().lower() != str(model).strip().lower():
            identity_fail = "MODEL_IDENTITY_MISMATCH"
        else:
            identity_fail = None
        if identity_fail is not None:
            entry["status"] = (
                "PAUSED_MODEL_IDENTITY_MISMATCH"
                if identity_fail == "MODEL_IDENTITY_MISMATCH"
                else "PAUSED_MODEL_IDENTITY_UNCONFIRMED"
            )
            entry["fail_reason"] = identity_fail
            entry["note"] = (
                f"配置 model={model}，服务端回显 model_reported={model_reported!r}"
                f"（response_id={report.get('response_id')}）——异模型或无法确认："
                "响应隔离不组装候选，暂停持久化，不自动重试；后续任务不执行"
            )
            quarantine_dir = output_root / run_id / "quarantine"
            quarantine_dir.mkdir(parents=True, exist_ok=True)
            with open(
                quarantine_dir / f"{spec.task_id}.json", "w", encoding="utf-8", newline="\n"
            ) as f:
                json.dump(
                    {
                        "task_id": spec.task_id,
                        "fail_reason": identity_fail,
                        "model_configured": model,
                        "model_reported": model_reported,
                        "response_id": report.get("response_id"),
                        "raw_response": raw,
                        "request_params": report.get("request_params"),
                        "usage": report.get("usage"),
                        "quarantined_at": datetime.now(timezone.utc).isoformat(),
                        "disposition": "isolated_not_assembled_as_candidate",
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
                f.write("\n")
            with open(pause_state_path, "w", encoding="utf-8", newline="\n") as f:
                json.dump(
                    {
                        "paused": True,
                        "reason": identity_fail,
                        "task_id": spec.task_id,
                        "model_configured": model,
                        "model_reported": model_reported,
                        "response_id": report.get("response_id"),
                        "resume_rule": "人工确认恢复依据（如网关侧路由结论）后清除本文件方可继续；不自动重试",
                        "paused_at": datetime.now(timezone.utc).isoformat(),
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
                f.write("\n")
            task_ledger[spec.task_id] = entry
            outcomes.append(
                {"task_id": spec.task_id, "outcome": entry["status"], "fail_reason": identity_fail}
            )
            break
        data, fail = parse_d5_response(
            raw, context_snapshot=snapshot_text(spec), task_id=spec.task_id
        )
        if fail:
            entry["status"] = "FAILED"
            entry["fail_reason"] = fail
            task_ledger[spec.task_id] = entry
            outcomes.append({"task_id": spec.task_id, "outcome": "FAILED", "fail_reason": fail})
            continue
        assert data is not None  # fail=None 即解析通过（不变式，供类型收窄）
        # 110089：语义评审门（维度覆盖/要点证据绑定/主体宽度/硬数值漏项）——
        # S3 三批复核确认形态入口级拦截；命中=SEMANTIC_GATE_RETURN（不组装
        # 候选、留 findings、不消耗补试；该次发送已按实际记账，门本身零额外
        # 模型调用）。SPAN_ANCHOR_SUSPECT 不在入口接线：span 逐字命中快照已
        # 由结构层守卫保证，标题锚形态留给离线复核（d5_gate_regress）——入口
        # 拦截会把合法逐字短 span（如「服务次数：1次」）误判（单测 97945 证）。
        from openkb_eval.datasets.builder.s2_generate.qad5_review_gates import (
            review_semantic_gates, review_fact_evidence_binding,
        )
        _sem = review_semantic_gates(
            question=data["question"],
            key_facts=[kf["fact"] for kf in data["key_facts"]],
            evidence_text=snapshot_text(spec),
        ) + review_fact_evidence_binding(
            [kf["fact"] for kf in data["key_facts"]],
            [c["text"] for c in spec.context_chunks])
        if _sem:
            entry["status"] = "FAILED"
            entry["fail_reason"] = "SEMANTIC_GATE_RETURN"
            entry["semantic_findings"] = _sem
            task_ledger[spec.task_id] = entry
            outcomes.append({"task_id": spec.task_id,
                             "outcome": "SEMANTIC_GATE_RETURN",
                             "findings": [f["code"] for f in _sem]})
            continue
        case_id = allocator.next_id()
        # 97979-③/98002：位置映射——evidence_span 定位到快照内 chunk；重复 span
        # 不默认取首现：唯一命中才绑定，多命中登记全部命中 chunk 与偏移并标
        # position_ambiguous（消歧结合要点服务/段落位置在人工审核或 revision
        # 中做，不静默绑定；OCR 形态不改写）
        span_chunk_map = []
        for kf in data["key_facts"]:
            hits = [c["chunk_id"] for c in spec.context_chunks if kf["evidence_span"] in c["text"]]
            offsets = {
                c["chunk_id"]: c["text"].find(kf["evidence_span"])
                for c in spec.context_chunks
                if kf["evidence_span"] in c["text"]
            }
            span_chunk_map.append(
                {
                    "evidence_span": kf["evidence_span"],
                    "chunk_id": hits[0] if len(hits) == 1 else None,
                    "chunk_ids_all": hits,
                    "span_offsets_in_chunk": offsets,
                    "position_ambiguous": len(hits) > 1,
                }
            )
        case = D5Case(
            case_id=case_id,
            question=data["question"],
            paraphrases=list(data["paraphrases"]),
            gold_answer=data["gold_answer"],
            key_facts=[kf["fact"] for kf in data["key_facts"]],
            required_citations=[
                {"doc_id": spec.doc_id, "fact": kf["fact"]} for kf in data["key_facts"]
            ],
            source="synthetic",
            metadata={
                "is_test_output": True,
                "authored_by": "model",
                "gold_answer_status": "model_draft_pending_verification",
                "semantic_check": "left_to_S3",
                "coverage_tag": spec.task_id,
                "question_intent": spec.question_intent,
                "reference_pool_note": (
                    "参考事实为人工登记池（"
                    f"{len(spec.reference_facts)} 条）；key_facts 仅覆盖实际题面所问范围，"
                    "不机械全塞（97979-②）"
                ),
                "self_consistency_note": (
                    "生成器可见参考事实池——输出与池一致仅自洽检查，不构成独立验证（97979-④）"
                ),
                "span_semantics_note": (
                    "evidence_span=快照原文逐字（含 OCR 空格/异体字形态，不改写）；"
                    "fact/gold_answer=允许正确概括，不要求原文连续子串（97979-①③）"
                ),
                "reference_facts": list(spec.reference_facts),  # 人工登记规格（非模型输出）
                "key_fact_evidence": [
                    {
                        "fact": kf["fact"],
                        "doc_id": spec.doc_id,
                        "evidence_span": kf["evidence_span"],
                        "chunk_id": m["chunk_id"],
                        "chunk_ids_all": m["chunk_ids_all"],
                        "span_offsets_in_chunk": m["span_offsets_in_chunk"],
                        "position_ambiguous": m["position_ambiguous"],
                    }
                    for kf, m in zip(data["key_facts"], span_chunk_map, strict=True)
                ],
                "source_doc_id": spec.doc_id,
                "context_chunk_ids": [c["chunk_id"] for c in spec.context_chunks],
                "context_snapshot_sha256": _sha256(snapshot_text(spec)),
                "prompt_sha256": _sha256(prompt),
                "template_version": QAD5_GEN_TEMPLATE_VERSION,
            },
        )
        records.append(
            {
                "case": case.model_dump(mode="json"),
                "trace": {
                    "case_id": case_id,
                    "dataset_id": QAD5_DATASET_ID,
                    "batch_id": spec.batch_id,
                    "run_id": run_id,
                    "sample_id": spec.task_id,
                    "build_method": "s2_model_gen_d5",
                    "dataset_source_mark": "SELF_GEN",
                    "model_calls": 1,
                    "pipeline_version": QAD5_GEN_TEMPLATE_VERSION,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "is_test_output": True,
                    "semantic_check": "left_to_S3",
                    "context_snapshot_sha256": _sha256(snapshot_text(spec)),
                    "prompt_sha256": _sha256(prompt),
                },
            }
        )
        entry["status"] = "DONE"
        entry["case_id"] = case_id
        task_ledger[spec.task_id] = entry
        outcomes.append({"task_id": spec.task_id, "outcome": "DONE", "case_id": case_id})

    # 98141-②：身份暂停后未执行到的任务登记为 SKIPPED_PAUSED（不执行不重试）
    paused_flag = pause_state_path.exists()
    for spec in specs:
        if spec.task_id in task_ledger:
            continue
        task_ledger[spec.task_id] = {
            "task_id": spec.task_id,
            "status": "SKIPPED_PAUSED",
            "note": "身份暂停持久化后未执行——等待人工恢复依据（不自动重试）",
        }
        outcomes.append({"task_id": spec.task_id, "outcome": "SKIPPED_PAUSED"})

    candidates_text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    summary: dict[str, Any] = {
        "pipeline_version": QAD5_GEN_TEMPLATE_VERSION,
        "batch_id": specs[0].batch_id if specs else "",
        "run_id": run_id,
        "dataset_id": QAD5_DATASET_ID,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "model_calls": sum(1 for e in outcomes if e["outcome"] == "DONE"),
        "http_requests_used": sum(1 for e in outcomes if e["outcome"] == "DONE"),
        "identity_pause": bool(paused_flag),
        "usage_total": usage_total,
        "pre_call_cap": pre_call_cap,
        "est_verify": est_verify,
        "chars_per_token": chars_per_token,
        "counts": {"tasks": len(specs), "candidates": len(records)},
        "outcomes": outcomes,
        "task_ledger": task_ledger,
        "open_questions": OPEN_QUESTIONS,
        "delivery_digests": {"candidates.jsonl": _sha256(candidates_text)},
        "is_test_output": True,
        "semantic_disclaimer": "候选为模型草案（model_draft_pending_verification）——"
        "语义充分性与金标准判定留人工/S3；参考事实为人工登记池（输出与池一致仅"
        "自洽检查，不构成独立验证，97979-④）",
    }
    if provider_calls:
        out_dir = output_root / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        calls_text = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in provider_calls)
        with open(out_dir / "provider_calls.jsonl", "w", encoding="utf-8", newline="\n") as f:
            f.write(calls_text)
        summary["delivery_digests"]["provider_calls.jsonl"] = _sha256(calls_text)
    if records:
        out_dir = output_root / run_id
        write_case(out_dir, records, summary)
        final_digest = _sha256((out_dir / "candidates.jsonl").read_bytes().decode("utf-8"))
        summary["delivery_digests"]["candidates.jsonl"] = final_digest
        if final_digest != _sha256(candidates_text):
            raise RuntimeError(f"交付指纹自检失败：{final_digest}")
        with open(out_dir / "summary.json", "w", encoding="utf-8", newline="\n") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
            f.write("\n")
    return summary
