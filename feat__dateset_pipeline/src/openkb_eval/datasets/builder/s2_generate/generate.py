"""QA-D1 候选生成编排：Prompt → Provider → 解析 → 代码注入 → 校验 → 去重 → 落盘。

【S2 → S3 交接约定（candidates.jsonl 包装结构）】
- 落盘行格式为 {"case": {...}, "trace": {...}}：**这是 S2→S3 的内部交接包装，
  不是规范正式 Case 文件格式**（正式格式是 S5 入库的 cases.jsonl 裸 Case 行）；
- Case Schema 校验对象 = 行内 "case" 子对象（字段对照规范 §3.2，QA-D1 11 必填
  +1 可选）；JSON Schema 文件落地前以 CandidateCase pydantic 校验为准（占位声明）；
- 证据原文读取方式 = 用 "trace".chunk_ids 回指该批次 corpus.jsonl（按 chunk_id
  精确匹配取 text；禁止拆 chunk_id 猜 doc_id），拼接顺序与 trace.chunk_ids 一致；
- trace 关联方法 = "trace".case_id 与 "case".case_id 一一对应（同一行内成对出现）；
  跨文件对账以 case_id 为 join key；
- 分工口径：case 是校验及判分主体；trace 用于定位原始证据和溯源，不直接参与
  判分。**本包装格式仍需 S3 负责人确认后方可视为交接约定**。

职责边界（需求 83916）：
- 代码决定：case_id（CaseIdAllocator）、dataset_id、source、evaluation_k、scenario（S1 原值）；
  模型只给题面/变体/证据片段/相关度草案/难度草案，不得决定编号或伪造来源；
- 入选条件：结构校验（pydantic）+ 引用/原文匹配校验（validate_candidate）
  + 批内精确去重（question∪paraphrases 归一化哈希，§3.7 规则 3 的精确部分）；
  失败与 cannot_generate 逐条单独记录；
- 未实现能力（如实声明，不宣称完成全部 S2 门槛）：n-gram/MinHash 语义近重复剔除
  （阈值 0.9）、批内题目多样性抽检、S3 反向验证/NLI、S4 双标；
- scenario → 规范中文标签映射未确认，候选保留 S1 原值，属未决项非静默映射；
- 编号机制：历史编号读取范围 = 调用方传入的 existing_case_ids（通常来自同一
  dataset 输出目录树的 candidates.jsonl，用 load_existing_case_ids 收集）；
  重跑策略：目标输出目录已存在 candidates.jsonl 时拒绝执行（防覆盖、防依赖 S5 才
  发现撞号），须换新目录并加载既有编号后继续；并发限制：仅支持单进程串行，
  无文件锁，禁止多进程并发写同一输出目录；
- 精确去重覆盖范围（如实声明）：仅本次 run 内存内的 question∪paraphrases 归一化
  哈希；**跨批次精确去重未实现**（load_existing_case_ids 只回收 case_id，不回收
  去重键），跨批重复目前依赖 S3/S5 阶段对账，属已知限制；
- 真实模型调用（需求 83952）：provider 异常逐条记 PROVIDER_ERROR 不中断批次、
  不静默降级；max_calls 限制的是 Provider.complete() 调用次数（不含 SDK 自动
  重试产生的实际 HTTP 请求，实际请求数上限 = max_calls × (1+SDK 重试数)，
  summary.provider.sdk_max_retries 如实记录）；超限种子记 MAX_CALLS_REACHED；
  每次调用的原始响应与用量（tokens/服务端返回 model 标识）留存 provider_calls.jsonl。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from openkb_eval.datasets.builder.s2_generate.budget import (
    BudgetConfig,
    BudgetDecision,
    budget_detail_message,
    check_budget,
)
from openkb_eval.datasets.builder.s2_generate.evidence_units import (
    ANSWER_POINT_PROTOCOL,
    EVIDENCE_UNIT_TEMPLATE_ID,
    EVIDENCE_UNIT_TEMPLATE_VERSION,
    EvidenceUnit,
    EvidenceUnitIndex,
)
from openkb_eval.datasets.builder.s2_generate.evidence_units import (
    assign_short_ids as _assign_short_ids,
)
from openkb_eval.datasets.builder.s2_generate.evidence_units import (
    backfill_from_units as _backfill_units,
)
from openkb_eval.datasets.builder.s2_generate.evidence_units import (
    build_evidence_unit_index as _build_unit_index,
)
from openkb_eval.datasets.builder.s2_generate.evidence_units import (
    render_units_block_short as _render_units_block_short,
)
from openkb_eval.datasets.builder.s2_generate.facts import (
    FACTS_FILENAME,
    FACTS_INTERFACE_VERSION,
    FACTS_REVIEW_STATUS,
    FACTS_SOURCE,
    AnswerPoint,
    CaseFacts,
    check_facts_consistency,
    render_facts_mapping,
    write_facts_file,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import SeedContext
from openkb_eval.datasets.builder.s2_generate.models import (
    AttemptRecord,
    CandidateCase,
    CandidateTrace,
    CaseIdAllocator,
    GoldSpan,
    ProvenanceEntry,
    RelevanceGrade,
    validate_candidate,
)
from openkb_eval.datasets.builder.s2_generate.parsing import (
    AnswerPointDraft,
    EvidenceDraft,
    ParsedGeneration,
    ParseErrorCode,
    ParseFailure,
    parse_provider_output,
)
from openkb_eval.datasets.builder.s2_generate.prompts import (
    COMPARISON_SCOPE_RULE,
    PROMPT_TEMPLATE_ID,
    PROMPT_TEMPLATE_VERSION,
    archive_request_body,
    fingerprint_prompt,
    render_qa_d1_prompt,
    update_request_archive_post_send,
)
from openkb_eval.datasets.builder.s2_generate.provider import (
    FAKE_PROVIDER_MODEL_NAME,
    FAKE_PROVIDER_MODEL_VERSION,
    FakeMode,
    FakeProvider,
    LLMProvider,
    ProviderAuthError,
)

PIPELINE_VERSION = "0.7.0"
CANDIDATES_FILENAME = "candidates.jsonl"
FAILURES_FILENAME = "generation_failures.jsonl"
SUMMARY_FILENAME = "generation_summary.json"
PROVIDER_CALLS_FILENAME = "provider_calls.jsonl"

PENDING_ITEMS = (
    "scenario → 规范 §3.2 中文场景标签映射未确认（候选保留 S1 原值，未做静默映射）",
    "n-gram/MinHash 语义近重复剔除（§3.7 规则 3 阈值 0.9）未实现，仅做归一化精确去重（含跨运行）",
    "批内题目多样性抽检未实现；S3 反向验证/NLI 与 S4 双标未执行",
    "case_id 跨批唯一依赖统一扫描登记（87758）+ 生成后核验，进程内不保证并发安全",
    "跨运行/跨批次**精确**去重已实现（87786，主问题∪改写交叉比对，副本不重复计数）；语义近重复仍未实现，不得把精确去重描述为全部去重完成",
    "verification_facts.json 按已确认接口 v1（case_id→非空字符串数组）；review_status=unverified_draft，未经 S3/S4 审核",
    "relevance_grades 的 3 级（直接含答案）与 2 级（必要配套）区分不可确定性映射，也不采用生成模型自评分作金标准——单元级保守记 2，3 级判定留待人工/S3 审核（97190-③）；历史候选不批量改分",
)


class GenerationFailureCode(str, Enum):
    """生成失败错误码（逐条记录，不中断批次）。"""

    PROVIDER_CANNOT_GENERATE = "PROVIDER_CANNOT_GENERATE"
    PARSE_INVALID_JSON = "PARSE_INVALID_JSON"
    PARSE_INVALID_STRUCTURE = "PARSE_INVALID_STRUCTURE"
    PARSE_UNKNOWN_STATUS = "PARSE_UNKNOWN_STATUS"
    CASE_VALIDATION_FAILED = "CASE_VALIDATION_FAILED"
    REFERENCE_VALIDATION_FAILED = "REFERENCE_VALIDATION_FAILED"
    EXACT_DUPLICATE = "EXACT_DUPLICATE"
    PROVIDER_ERROR = "PROVIDER_ERROR"
    MAX_CALLS_REACHED = "MAX_CALLS_REACHED"
    FACTS_VALIDATION_FAILED = "FACTS_VALIDATION_FAILED"
    AUTH_FAILURE_ABORTED = "AUTH_FAILURE_ABORTED"
    CONTEXT_TOO_LONG = "CONTEXT_TOO_LONG"
    BUDGET_CONFIG_MISSING = "BUDGET_CONFIG_MISSING"
    # 94865-②：候选缺目标证据支撑（仅引用带入/限制上下文）——逐条留痕拒收
    THEME_VALIDATION_FAILED = "THEME_VALIDATION_FAILED"
    # 96730：发送前请求体留痕写盘失败（fail-closed——留痕不成不发请求）
    REQUEST_ARCHIVE_FAILED = "REQUEST_ARCHIVE_FAILED"


class GenerationFailureRecord(BaseModel):
    """单种子生成失败记录（含尝试号与 prompt 指纹，可回溯）。

    97199-P3：调用与尝试分开——attempt_no 保留任务尝试序号语义（首次尝试=1；
    恢复/多 attempt 不重新固定为 1，历史不回写；0 仅表示因调用上限未发起尝试）。
    call_attempted 区分"是否实际发生模型调用"：预算阻断/请求留档失败=未调用
    （False）；provider 异常/解析/校验失败=已调用（True）。call_ref 关联
    provider_calls.jsonl 中该次调用记录的序号（1 起；未调用为 None）。"""

    model_config = ConfigDict(extra="forbid")

    batch_id: str
    seed_id: str
    code: GenerationFailureCode
    message: str
    attempt_no: int = Field(ge=0)  # 0=因调用上限未发起尝试
    prompt_fingerprint: str
    call_attempted: bool = False
    call_ref: int | None = None


class GenerationCounts(BaseModel):
    """生成汇总计数。"""

    model_config = ConfigDict(extra="forbid")

    seeds_attempted: int = Field(ge=0)
    accepted: int = Field(default=0, ge=0)
    cannot_generate: int = Field(default=0, ge=0)
    parse_failed: int = Field(default=0, ge=0)
    validation_failed: int = Field(default=0, ge=0)
    duplicate: int = Field(default=0, ge=0)
    # 需求 87787：重复均为"已调用后判重复"（题面只能调用后产生）——该次
    # Provider 调用已发生并计入 provider_calls/用量，**不得计为零调用**；
    # 与"调用前跳过"（skipped_max_calls/budget_blocked，attempt_no=0）分开统计。
    duplicate_after_call: int = Field(default=0, ge=0)
    skipped_max_calls: int = Field(default=0, ge=0)
    aborted_auth: int = Field(default=0, ge=0)
    budget_blocked: int = Field(default=0, ge=0)
    # 97200-Q3：此前 provider_error / archive_failed 只入 failures_by_code、
    # counts 无对应分项——终态分项和小于任务数（口径不完整）。补齐分项后
    # counts 各终态之和 == seeds_attempted（summary 层交叉校验）。
    provider_error: int = Field(default=0, ge=0)
    archive_failed: int = Field(default=0, ge=0)


def new_run_id() -> str:
    """生成唯一 run_id（需求 86095）：每次运行唯一，同批重跑不复用。

    形态 run-<UTC时间戳>-<6位随机十六进制>；仅作 S2 运行身份标识，
    不进入正式 Case 字段（case_id 等）。
    """
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"run-{stamp}-{uuid.uuid4().hex[:6]}"


class GenerationSummary(BaseModel):
    """生成批次汇总（含编号机制、输入指纹与未决项声明）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1.0"
    batch_id: str
    run_id: str  # S2 单次生成运行唯一标识（同批重跑不同；对外约定待 S3 确认）
    dataset_id: str
    run_mode: str  # fake_provider / real_provider
    is_test_output: bool  # FakeProvider 产物一律 true
    generated_at: datetime
    pipeline_version: str
    provider: dict[str, object]
    template: dict[str, str]
    input_fingerprints: dict[str, object]  # batch 级输入文件 sha256（S2 消费的两个文件）
    counts: GenerationCounts
    failures_by_code: dict[str, int]
    case_ids: dict[str, object]  # first/last/count/existing_loaded
    id_mechanism: dict[str, object]  # 历史编号读取范围/重跑策略/并发限制
    corpus_note: str | None = None  # 如“真实模型＋合成语料（track=PRIVATE，仅内网端点）”
    corpus_kind: str | None = None  # 接口 v1：synthetic / real 等
    evidence_scope: str | None = None  # 接口 v1：seed_chunks（仅提供 chunk 时）
    quotas: dict[str, object] = Field(default_factory=dict)  # 生成/S3 验证额度分离记录
    verification_facts: dict[str, object] | None = None  # 答案要点草案文件与一致性结果
    budget_check: dict[str, object] | None = None  # H03 预算检查汇总（estimate 模式）
    provider_calls: int = 0  # 实际发生的模型调用次数（含失败）
    pending_items: list[str]
    # 97195：相关性等级复核状态——evidence/answer 的 grade=2 是生成草稿占位/保守
    # 标注（下界），不代表已完成 2/3 语义分级（3=直接含答案 vs 2=必要配套）。
    # 正式排序评测与交付前必须完成人工/独立验证层分级；仅凭 grade 字段类型合法
    # 不得通过。不新增模型自评分，不把全部证据机械改 3。历史候选不回写。
    relevance_grade_review: str = "pending"
    # 97199-P2：终态闭合——每任务互斥计入 accepted 或恰好一个失败码；
    # failed 总数含 provider_error/请求留档失败（96730 起 archive_failed 入账）。
    # 本闭合只对"任务"这一分母成立，不得与调用数/预算决策数相加。
    terminal_state_closure: dict[str, object] | None = None


@dataclass
class GenerationResult:
    """一次生成编排的全部结果（内存态，落盘由 write_outputs 完成）。"""

    cases: list[CandidateCase] = field(default_factory=list)
    traces: list[CandidateTrace] = field(default_factory=list)
    failures: list[GenerationFailureRecord] = field(default_factory=list)
    provider_call_log: list[dict[str, object]] = field(default_factory=list)
    facts: list[CaseFacts] = field(default_factory=list)
    auth_aborted: bool = False  # 认证/权限失败后整批停止后续调用
    budget_decisions: list[tuple[str, BudgetDecision]] = field(default_factory=list)
    summary: GenerationSummary | None = None


def build_dedup_registry(scan_root: Path) -> dict[str, set[str]]:
    """跨运行/跨批次去重键统一登记（需求 87786）。

    复用 87758 的编号扫描机制：递归扫描 scan_root 下全部 candidates.jsonl
    （运行产物 + 已交付交接归档），按 **归一化后的每条文本单独建键**——
    历史主问题与历史改写均各自入键，供"新主问题或新改写任一命中历史
    任一文本"的交叉判定。同一条目在多个文件为字节级交付副本时以
    case_id 集合表示（副本不产生新键，天然不重复计数）。

    归一化规则（§3.7 规则 3 归一化部分，与批内 exact_dedup_key 同一实现）：
    strip → 连续空白折叠为单空格 → casefold（大小写折叠）。无分词、无同义、
    无标点折叠——**仅精确文本重复**；语义近重复仍为未实现（见 PENDING_ITEMS）。
    返回 {归一化文本: {case_id,...}}；单进程一次性快照，不宣称支持并发。
    """
    root = Path(scan_root)
    if not root.is_dir():
        raise ValueError(f"去重扫描根不存在：{root}")
    registry: dict[str, set[str]] = {}
    for path in sorted(root.glob("**/candidates.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            case = record.get("case", {})
            case_id = case.get("case_id")
            if not isinstance(case_id, str):
                continue
            texts = [case.get("question")]
            paras = case.get("paraphrases")
            texts.extend(paras if isinstance(paras, list) else [])
            for text in texts:
                if isinstance(text, str) and text.strip():
                    registry.setdefault(normalize_text(text), set()).add(case_id)
    return registry


def check_cross_run_duplicate(
    question: str,
    paraphrases: list[str],
    registry: dict[str, set[str]],
) -> dict[str, object] | None:
    """新候选（主问题∪改写）对历史登记的精确查重（需求 87786）。

    命中任一历史文本即重复：返回 {key, matched_case_ids, new_text_kind,
    reason}；未命中返回 None。仅精确归一化比对，不含语义近重复。
    发现重复由调用方记录失败（EXACT_DUPLICATE）并跳过该种子，
    **不消耗额外请求补题**（max_calls 语义不变）。
    """
    kinds = [("question", question)]
    for i, p in enumerate(paraphrases, 1):
        kinds.append((f"paraphrase_{i}", p))
    for new_kind, text in kinds:
        if not isinstance(text, str) or not text.strip():
            continue
        key = normalize_text(text)
        if key in registry:
            return {
                "key": key,
                "matched_case_ids": sorted(registry[key]),
                "new_text_kind": new_kind,
                "reason": f"新{new_kind}与历史候选文本精确重复（归一化后一致）",
            }
    return None


def normalize_text(text: str) -> str:
    """精确去重用归一化：大小写折叠 + 空白压缩（§3.7 规则 3 的归一化部分）。"""
    return re.sub(r"\s+", " ", text.strip()).casefold()


def exact_dedup_key(question: str, paraphrases: list[str]) -> str:
    """question 与 paraphrases 合并后的归一化精确哈希键。"""
    normalized = sorted(normalize_text(t) for t in [question, *paraphrases])
    return "\x1f".join(normalized)


def aggregate_document_grades(evidence: list[EvidenceDraft]) -> list[RelevanceGrade]:
    """片段级证据 → 文档级 relevance_grades 聚合（需求 84539）。

    规则（按已确认的相关度定义 §3.2:217：3=直接含答案，2=必要配套）：
    - relevance_grades 是**文档级**评级，每 doc 恰好一条；
    - 同 doc 多片段时取 **max(片段 grade)**：文档同时含必要配套(2)与直接答案(3)
      时，文档直接支撑答案 → 3；不能因某片段为 2 就把整篇文档定为 2；
    - 顺序无关（先2后3 与 先3后2 结果一致）；同 doc 全 2 → 2（不无条件改 3）；
    - 输出按 doc 首次出现顺序排列。
    """
    best: dict[str, int] = {}
    order: list[str] = []
    for item in evidence:
        if item.doc_id not in best:
            order.append(item.doc_id)
            best[item.doc_id] = item.grade
        else:
            best[item.doc_id] = max(best[item.doc_id], item.grade)
    return [RelevanceGrade(doc_id=doc, grade=best[doc]) for doc in order]


def refresh_summary_facts_digest(output_dir: Path) -> dict[str, object]:
    """产物后处理（如重编号）后，由**最终落盘文件**回写 summary 内嵌摘要
    （需求 87769：87751 重编号改了 verification_facts.json 但遗漏重算
    summary.verification_facts.sha256，致其指向重编号前字节）。

    仅更新 sha256 与 entries 两个字段，其余 summary 字段（含审计字段）不动；
    返回 {old, new, refreshed}。
    """
    d = Path(output_dir)
    summary_path = d / SUMMARY_FILENAME
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    block = summary.get("verification_facts") or {}
    old = block.get("sha256")
    facts_bytes = (d / "verification_facts.json").read_bytes()
    new = hashlib.sha256(facts_bytes).hexdigest()
    entries = len(json.loads(facts_bytes.decode("utf-8")))
    if old != new:
        block["sha256"] = new
        block["entries"] = entries
        summary["verification_facts"] = block
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return {"old": old, "new": new, "refreshed": old != new}


def verify_delivery_digests(output_dir: Path) -> dict[str, object]:
    """交付前统一核验（需求 87769）：summary 内嵌 verification_facts 摘要必须
    与最终落盘 facts 文件一致；不一致即报错（不静默放行）。"""
    d = Path(output_dir)
    summary = json.loads((d / SUMMARY_FILENAME).read_text(encoding="utf-8"))
    recorded = (summary.get("verification_facts") or {}).get("sha256")
    actual = hashlib.sha256((d / "verification_facts.json").read_bytes()).hexdigest()
    if recorded != actual:
        raise ValueError(
            "交付核验失败——summary.verification_facts.sha256 与落盘文件不一致：\n"
            f"  summary 记录: {recorded}\n  实际文件:   {actual}\n"
            "请以 refresh_summary_facts_digest 由最终文件回写后再交付。"
        )
    return {"recorded": recorded, "actual": actual, "ok": True}


def scan_allocated_case_ids(scan_root: Path) -> dict[str, set[str]]:
    """统一登记已分配编号（需求 87758）：递归扫描 scan_root 下全部
    candidates.jsonl（运行产物 **与已交付交接归档**），返回
    {case_id: {相对文件路径集合}}。

    - 不再依赖每次手工拼历史目录：任何含 candidates.jsonl 的目录（如
      data/s3_handover/**）都会被纳入登记。
    - 单进程串行使用：扫描为一次性快照，无文件锁，不宣称支持并发。
    """
    root = Path(scan_root)
    registry: dict[str, set[str]] = {}
    if not root.is_dir():
        raise ValueError(f"编号扫描根不存在：{root}")
    for path in sorted(root.glob("**/candidates.jsonl")):
        rel = str(path.relative_to(root))
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            case_id = record.get("case", {}).get("case_id")
            if isinstance(case_id, str):
                registry.setdefault(case_id, set()).add(rel)
    # Offline deliveries have no candidates.jsonl in the run tree. Include their
    # versioned reservations when the configured registry root covers them.
    reserved: set[str] = set()
    for path in sorted(root.rglob("qad1-id-reservations.json")):
        import re

        ranges = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(ranges, list) or not ranges:
            raise ValueError("QA-D1 编号保留登记无效")
        for item in ranges:
            if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) and re.fullmatch(r"QAD1-(?!0000)[0-9]{4}", item[k])
                for k in ("first", "last")
            ):
                raise ValueError("QA-D1 编号保留区间格式无效")
            first, last = (int(item[k][-4:]) for k in ("first", "last"))
            ids = {f"QAD1-{n:04d}" for n in range(first, last + 1)}
            if not ids or reserved.intersection(ids) or registry.keys() & ids:
                raise ValueError("QA-D1 编号保留区间颠倒、重叠或与候选撞号")
            reserved.update(ids)
    registry.update({uid: set() for uid in reserved})
    return registry


def assert_no_duplicate_allocation(
    registry: dict[str, set[str]],
    *,
    exclude: str | None = None,
    scan_root: Path | None = None,
) -> list[str]:
    """生成前冲突检查（需求 87758）。

    冲突定义：同一编号出现在多个文件且**记录内容不一致**（非副本）。
    交付归档（如 data/s3_handover/**）中的字节级副本与原运行目录同编号
    属交付常态——需提供 scan_root 以读取各文件记录做内容比对；无
    scan_root 时退化为"多文件即冲突"的严格口径。
    exclude 用于忽略某单一文件（重扫时忽略本次运行自身输出文件）。
    """

    def _record(root: Path | None, rel: str, cid: str) -> str | None:
        if root is None:
            return None
        path = root / rel
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("case", {}).get("case_id") == cid:
                return json.dumps(record.get("case"), ensure_ascii=False, sort_keys=True)
        return None

    conflicts: list[str] = []
    for cid, files in sorted(registry.items()):
        others = files - ({exclude} if exclude else set())
        if not others or (exclude is None and len(files) < 2):
            continue
        if scan_root is not None:
            contents = {_record(scan_root, rel, cid) for rel in files}
            contents.discard(None)
            if len(contents) <= 1:
                continue  # 全部为同内容副本（交付归档常态）
        conflicts.append(f"{cid}: {sorted(files)}")
    if conflicts:
        raise ValueError("已分配编号存在跨文件冲突（拒绝生成）：\n" + "\n".join(conflicts))
    return conflicts


def verify_post_run_uniqueness(scan_root: Path, run_dir: Path) -> dict[str, object]:
    """生成后再次核验（需求 87758）：重扫全库，确认本次运行的编号仅
    出现在自身输出目录、且全库无跨文件重复。返回核验摘要。"""
    run_rel = str(Path(run_dir).resolve().relative_to(Path(scan_root).resolve()))
    prefix = run_rel.rstrip("/") + "/"

    def _in_run(f: str) -> bool:
        return f == run_rel or f.startswith(prefix)

    registry = scan_allocated_case_ids(scan_root)
    own = {cid for cid, files in registry.items() if files and all(_in_run(f) for f in files)}
    leaked = {
        cid: sorted(files)
        for cid, files in registry.items()
        if any(_in_run(f) for f in files) and any(not _in_run(f) for f in files)
    }
    if leaked:
        raise ValueError(
            "生成后核验失败——本次编号与其他文件冲突：\n"
            + json.dumps(leaked, ensure_ascii=False, indent=1)
        )
    return {
        "scan_root": str(scan_root),
        "run_dir_rel": run_rel,
        "ids_in_run": len(own),
        "cross_file_conflicts": 0,
        "note": "单进程串行核验；不含并发场景",
    }


def load_existing_case_ids(*dirs: Path) -> list[str]:
    """历史编号读取范围：从各目录的 candidates.jsonl 收集既有 case_id。

    调用方负责界定范围（通常为同一 dataset 的既有输出目录树）。

    严格性（需求 85836）：指定目录**不存在**时抛 ValueError——路径写错或目录
    更名必须显式修正，禁止静默跳过（曾因此漏载占用号导致 case_id 撞号）。
    目录存在但尚无 candidates.jsonl（如全新输出目录）视为 0 条，合法。
    """
    missing = [Path(d) for d in dirs if not Path(d).is_dir()]
    if missing:
        raise ValueError(
            "历史编号目录不存在："
            + "；".join(str(m) for m in missing)
            + "（配置错误须显式修正，不静默跳过——漏载会导致 case_id 撞号）"
        )
    ids: list[str] = []
    for directory in dirs:
        path = Path(directory) / CANDIDATES_FILENAME
        if not path.exists():
            continue  # 目录存在但无候选文件（全新目录）→ 0 条，合法
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            case_id = record.get("case", {}).get("case_id")
            if isinstance(case_id, str):
                ids.append(case_id)
    return ids


def summarize_budget_decisions(
    decisions: list[tuple[str, BudgetDecision]],
) -> tuple[dict[str, int], int]:
    """97199-P4：按全部实际 decision 统计各 verdict——此前 [:1] 只统计首种
    decision 的 verdict，混合放行/阻断时其余 verdict 漏计；返回
    (各 verdict 计数, 决策总次数)。决策次数是种子分母，不得当作任务数或
    调用数使用（三个分母分开）。"""
    counts: dict[str, int] = {}
    for _, d in decisions:
        counts[d.verdict] = counts.get(d.verdict, 0) + 1
    return counts, len(decisions)


def _task_directive_block(
    knowledge_point: str | None,
    angle: str | None,
    has_targets: bool,
) -> str:
    """96283-①：任务目标指令区——任务自身字段的定向传递（非泛化提示词）。

    修复 96278 确证的缺陷：knowledge_point/angle 此前只入账本不进提示，
    模型无法知道任务对象与范围限制。指令区三行：任务目标/出题角度/范围限制。
    """
    if not (knowledge_point or angle):
        return ""
    lines = ["【任务目标】"]
    if knowledge_point:
        lines.append(f"知识点：{knowledge_point}")
    if angle:
        lines.append(f"出题角度：{angle}")
    scope_line = "范围限制：题目与要点必须围绕本任务目标"
    if has_targets:
        scope_line += "；仅 [TARGET] 出题目标单元可作为题目对象，[PEER REFERENCE] 同块参考与 [BROUGHT-IN CONTEXT] 带入上下文仅作参考，不得另起题目"
    scope_line += "；同一对象的多个条件可在要点中分别引用，不必压成一条"
    lines.append(scope_line)
    return "\n".join(lines) + "\n\n"


def _assert_task_target_in_prompt(
    prompt: str, knowledge_point: str | None, angle: str | None
) -> None:
    """96283-①：构造期自检——任务目标必须实际出现在将发送的 prompt 中。

    批量入口的离线捕获断言真实发送内容包含任务目标（不只检查账本）；
    不满足即抛错（发生在任何 Provider 调用之前，不消耗额度）。
    """
    if knowledge_point and knowledge_point not in prompt:
        raise RuntimeError("任务目标未渲染进 prompt（knowledge_point 缺失）——中止，不发起调用")
    if angle and angle not in prompt:
        raise RuntimeError("任务目标未渲染进 prompt（angle 缺失）——中止，不发起调用")


def _assert_configured_chunks_visible(
    prompt: str,
    indexes: dict[str, EvidenceUnitIndex],
    restriction_chunk_ids: frozenset[str] | set[str] | None,
    contextual_chunk_ids: frozenset[str] | set[str] | None,
) -> None:
    """97660-③：配置的 restriction/contextual chunk 实际可见性预检。

    引用配置存在但 chunk 不在 keep（索引无其单元）时，[RESTRICTIONS]/
    [BROUGHT-IN CONTEXT] 段不会生成——文本未进入 prompt 不得静默视为已提供
    （97562 实例：contextual_chunks 未列入 keep_chunks 被静默忽略）。构造期
    ValueError（发生在任何 Provider 调用之前，不消耗额度）：显式移除配置，
    或将 chunk 加入 keep_chunks。复用既有构造期断言入口，不另建框架。
    """
    in_prompt_chunks: set[str] = set()
    chunk_head: dict[str, str] = {}
    for ix in indexes.values():
        for u in ix.units:
            in_prompt_chunks.add(u.chunk_id)
            chunk_head.setdefault(u.chunk_id, u.text[:24])
    for role, ids in (("restriction", restriction_chunk_ids), ("contextual", contextual_chunk_ids)):
        for cid in ids or ():
            if cid not in in_prompt_chunks:
                raise ValueError(
                    f"{role}_chunk {cid} 配置存在但未进入 prompt（不在 keep_chunks——"
                    "[RESTRICTIONS]/[BROUGHT-IN CONTEXT] 段未生成）：不得静默视为已提供；"
                    "显式移除该配置，或将 chunk 同时列入 keep_chunks（调用前拒绝，不消耗额度）"
                )
            # 在索引中的 chunk 须有单元文本实际出现在 prompt 内（防截断/丢弃）
            if chunk_head[cid] not in prompt:
                raise ValueError(
                    f"{role}_chunk {cid} 的单元文本未出现在 prompt——可见性预检失败（调用前拒绝）"
                )


def _render_units_prompt(
    context: SeedContext,
    restriction_chunk_ids: frozenset[str] | set[str] | None = None,
    short_map: dict[str, str] | None = None,
    contextual_chunk_ids: frozenset[str] | set[str] | None = None,
    task_knowledge_point: str | None = None,
    task_angle: str | None = None,
    target_unit_ids: frozenset[str] | set[str] | None = None,
) -> tuple[str, dict[str, EvidenceUnitIndex]]:
    """证据单元模式渲染：单元清单 + 新契约说明；返回 (prompt, 单元索引)。

    restriction_chunk_ids（93742-⑥）：限制性上下文来源 chunk——渲染到独立
    [RESTRICTIONS] 段（条件限定/证据引用可用，题面须围绕主题单元）。
    short_map（93742）：run 级短 ID 映射——多 seed 运行须传入统一映射，
    防止各 seed 独立从 e00000 分配导致跨 seed 短 ID 碰撞/复用（C1 暴露：
    manifest 被覆盖后短 ID 无法区分归属）；缺省按本输入独立分配（单输入语义不变）。
    task_knowledge_point/task_angle/target_unit_ids（96283）：任务目标指令区
    与出题目标单元标记——修复"任务目标只入账本不进 prompt"的传递链缺陷。
    """
    indexes = _build_unit_index(context)
    units_block = _render_units_block_short(
        indexes,
        short_map or _assign_short_ids(indexes),
        restriction_chunk_ids,
        contextual_chunk_ids,
        target_unit_ids,
    )
    prompt = (
        "你是知识库评测数据集的出题助手。基于下方证据单元清单出一道单跳检索题"
        "（QA-D1）。每行格式：unit_id<TAB>原文。\n\n"
        + _task_directive_block(task_knowledge_point, task_angle, bool(target_unit_ids))
        + units_block
        + "\n\n仅输出一个 JSON 对象，字段：status(generated/cannot_generate)、"
        "question、paraphrases(2-3)、difficulty(easy/medium/hard)、"
        "evidence_unit_ids(数组，从清单中选择)、answer_points(1-4 条，每条 "
        + ANSWER_POINT_PROTOCOL
        + ")。"
        "不得引用清单外的 unit_id；不得编造；材料不足返回 cannot_generate+reason。"
        "\n99026-④ 补充约束："
        "\n① answer_points 仅覆盖题面实际所问范围——不加题面未问的要点。"
        "\n② 每条要点的主体（谁）、条件（什么情况下）和例外须逐字对应所引单元原文——"
        "不得从处罚主体推断义务主体，不得在证据未明确写出『无例外』时补写『无例外/均/一律』等否定结论。"
        "\n③ evidence_unit_ids 须引用完整支持该要点全部行为+条件+主体的单元——"
        "行为/条件不在所引单元原文内=不完整支持（须扩展或收窄要点）。"
        "\n④ 若所选证据停留在冒号、引导语或未完成列表（不足以独立支撑要点），"
        "须扩展至包含完整列表项或收窄要点为实际已覆盖部分。"
        "\n⑤ 要点尽量逐字直引所引单元原文（连续片段）；原文中的数值与单位、"
        "否定与例外（不含/不得/不予/除外/无需/之外等）必须原样保留在要点中，"
        "否定内容保持在原句形态（含原文括注），不要拆成缺主语或对象的孤立短句"
        "（111070：S3 第二批 0275/0295/0338 NLI 否定句实证）。"
        "\n⑥ 枚举类答案拆成多条要点，每条自带主语或对象、独立可读；"
        "不得输出内容重复的要点，不得输出缺主语的孤立子句"
        "（0277/0284/0324 实证）；题面未问的制定目的、通过日期、施行日期、"
        "文件背景不得写入要点（0276/0310/0328/0332/0339 反向未覆盖实证）。"
        "\n⑦ 证据无法完整回答题面时，先收窄题面至证据可支撑范围再出题，"
        "或返回 cannot_generate；不得靠改写题面或要点掩盖证据缺口"
        "（与 ④ 同源，111018 修订口径固化）。"
        "\n⑧ " + COMPARISON_SCOPE_RULE
    )
    _assert_task_target_in_prompt(prompt, task_knowledge_point, task_angle)
    _assert_configured_chunks_visible(prompt, indexes, restriction_chunk_ids, contextual_chunk_ids)
    return prompt, indexes


def render_units_prompt_with_map(
    context: SeedContext,  # noqa: ARG001 保留 seed 语义入参；索引已预构建
    indexes: dict[str, EvidenceUnitIndex],
    restriction_chunk_ids: frozenset[str] | set[str] | None = None,
    contextual_chunk_ids: frozenset[str] | set[str] | None = None,
    task_knowledge_point: str | None = None,
    task_angle: str | None = None,
    target_unit_ids: frozenset[str] | set[str] | None = None,
) -> str:
    """用 run 级预构建索引渲染 prompt（93742：与 _render_units_prompt 同一模板
    文本，仅复用预构建索引、短 ID 仍按本输入独立分配——多 seed 短 ID 空间独立）。"""
    units_block = _render_units_block_short(
        indexes,
        _assign_short_ids(indexes),
        restriction_chunk_ids,
        contextual_chunk_ids,
        target_unit_ids,
    )
    prompt = (
        "你是知识库评测数据集的出题助手。基于下方证据单元清单出一道单跳检索题"
        "（QA-D1）。每行格式：unit_id<TAB>原文。\n\n"
        + _task_directive_block(task_knowledge_point, task_angle, bool(target_unit_ids))
        + units_block
        + "\n\n仅输出一个 JSON 对象，字段：status(generated/cannot_generate)、"
        "question、paraphrases(2-3)、difficulty(easy/medium/hard)、"
        "evidence_unit_ids(数组，从清单中选择)、answer_points(1-4 条，每条 "
        + ANSWER_POINT_PROTOCOL
        + ")。"
        "不得引用清单外的 unit_id；不得编造；材料不足返回 cannot_generate+reason。"
        "\n99026-④ 补充约束："
        "\n① answer_points 仅覆盖题面实际所问范围——不加题面未问的要点。"
        "\n② 每条要点的主体（谁）、条件（什么情况下）和例外须逐字对应所引单元原文——"
        "不得从处罚主体推断义务主体，不得在证据未明确写出『无例外』时补写『无例外/均/一律』等否定结论。"
        "\n③ evidence_unit_ids 须引用完整支持该要点全部行为+条件+主体的单元——"
        "行为/条件不在所引单元原文内=不完整支持（须扩展或收窄要点）。"
        "\n④ 若所选证据停留在冒号、引导语或未完成列表（不足以独立支撑要点），"
        "须扩展至包含完整列表项或收窄要点为实际已覆盖部分。"
        "\n⑤ 要点尽量逐字直引所引单元原文（连续片段）；原文中的数值与单位、"
        "否定与例外（不含/不得/不予/除外/无需/之外等）必须原样保留在要点中，"
        "否定内容保持在原句形态（含原文括注），不要拆成缺主语或对象的孤立短句"
        "（111070：S3 第二批 0275/0295/0338 NLI 否定句实证）。"
        "\n⑥ 枚举类答案拆成多条要点，每条自带主语或对象、独立可读；"
        "不得输出内容重复的要点，不得输出缺主语的孤立子句"
        "（0277/0284/0324 实证）；题面未问的制定目的、通过日期、施行日期、"
        "文件背景不得写入要点（0276/0310/0328/0332/0339 反向未覆盖实证）。"
        "\n⑦ 证据无法完整回答题面时，先收窄题面至证据可支撑范围再出题，"
        "或返回 cannot_generate；不得靠改写题面或要点掩盖证据缺口"
        "（与 ④ 同源，111018 修订口径固化）。"
        "\n⑧ " + COMPARISON_SCOPE_RULE
    )
    _assert_task_target_in_prompt(prompt, task_knowledge_point, task_angle)
    _assert_configured_chunks_visible(prompt, indexes, restriction_chunk_ids, contextual_chunk_ids)
    return prompt


def _parse_units_output(
    raw: str,
    indexes: dict[str, EvidenceUnitIndex],
    short_map: dict[str, str] | None = None,
    seed_id: str | None = None,
) -> ParsedGeneration | ParseFailure:
    """证据单元模式专用解析（93682）：JSON → status 门 → unit 协议回填；
    回填负例（未知 ID/跨文档/要点缺语义/未锚定）转 ParseFailure 留痕。
    注意：不走旧 parse_provider_output 的 evidence[].span 契约——unit 协议下
    span 由程序回填，旧解析反而必拒；两协议隔离。"""
    import json as _json

    from openkb_eval.datasets.builder.s2_generate.parsing import _strip_code_fence

    text = _strip_code_fence(raw)
    try:
        obj = _json.loads(text)
    except _json.JSONDecodeError:
        scope = f"[seed={seed_id}] " if seed_id else ""
        return ParseFailure(
            code=ParseErrorCode.INVALID_JSON,
            message=f"{scope}证据单元输出不是合法 JSON（短 ID 按 (seed_id, short_id) 作用域解析）",
        )
    if not isinstance(obj, dict):
        return ParseFailure(
            code=ParseErrorCode.INVALID_STRUCTURE, message="证据单元输出顶层须为对象"
        )
    status = obj.get("status")
    if status == "cannot_generate":
        return ParsedGeneration(
            status="cannot_generate",
            reason=str(obj.get("reason") or "未给出原因"),
        )
    if status != "generated":
        return ParseFailure(
            code=ParseErrorCode.UNKNOWN_STATUS, message=f"未知 status 取值：{status!r}"
        )
    # 93689-②：模型可输出短 ID（e12345）或完整 unit_id——统一先归一化为完整 ID；
    # 93742：run 级映射优先（多 seed 防碰撞），缺省按本输入独立分配
    rev = {v: k for k, v in (short_map or _assign_short_ids(indexes)).items()}

    def _norm(uid: object) -> object:
        s = str(uid)
        return rev.get(s, s)

    # 97199-P1：结构严格化——不静默过滤/转换/补齐，非法即整体 INVALID_STRUCTURE。
    # 错误位置精确到字段与索引；原始响应原文由 provider_calls.jsonl.raw_response
    # 完整留痕（本失败不截断不丢弃），此处 message 仅引用定位。
    scope = f"[seed={seed_id}] " if seed_id else ""
    ev_raw2 = obj.get("evidence_unit_ids", None)
    if ev_raw2 is None:
        return ParseFailure(
            code=ParseErrorCode.INVALID_STRUCTURE,
            message=f"{scope}evidence_unit_ids 缺失或为 null——必须为 list（原始响应见 provider_calls.jsonl）",
        )
    if not isinstance(ev_raw2, list):
        return ParseFailure(
            code=ParseErrorCode.INVALID_STRUCTURE,
            message=(
                f"{scope}evidence_unit_ids 必须为 list，实际 {type(ev_raw2).__name__}"
                "（原始响应见 provider_calls.jsonl）"
            ),
        )
    for _i, _u in enumerate(ev_raw2):
        if isinstance(_u, bool) or not isinstance(_u, str) or not _u.strip():
            return ParseFailure(
                code=ParseErrorCode.INVALID_STRUCTURE,
                message=(
                    f"{scope}evidence_unit_ids[{_i}] 类型非法：{_u!r:.80}"
                    "——元素必须为非空字符串（原始响应见 provider_calls.jsonl）"
                ),
            )
    aps_raw2 = obj.get("answer_points", None)
    if aps_raw2 is None:
        return ParseFailure(
            code=ParseErrorCode.INVALID_STRUCTURE,
            message=f"{scope}answer_points 缺失或为 null——必须为 list（原始响应见 provider_calls.jsonl）",
        )
    if not isinstance(aps_raw2, list):
        return ParseFailure(
            code=ParseErrorCode.INVALID_STRUCTURE,
            message=(
                f"{scope}answer_points 必须为 list，实际 {type(aps_raw2).__name__}"
                "（原始响应见 provider_calls.jsonl）"
            ),
        )
    for _i, _ap in enumerate(aps_raw2):
        if not isinstance(_ap, dict):
            return ParseFailure(
                code=ParseErrorCode.INVALID_STRUCTURE,
                message=(
                    f"{scope}answer_points[{_i}] 必须为对象，实际 {type(_ap).__name__}：{_ap!r:.80}"
                    "（原始响应见 provider_calls.jsonl）"
                ),
            )
    payload = {
        "status": status,
        "question": obj.get("question"),
        "paraphrases": obj.get("paraphrases"),
        "difficulty": obj.get("difficulty"),
        "evidence_unit_ids": [_norm(u) for u in ev_raw2],
        "answer_points": [{**ap, "unit_id": _norm(ap.get("unit_id"))} for ap in aps_raw2],
    }
    try:
        filled = _backfill_units(payload, indexes)
    except ValueError as exc:
        return ParseFailure(
            code=ParseErrorCode.INVALID_STRUCTURE,
            message=f"证据单元回填被拒：{exc}",
        )
    # ParsedGeneration 契约 extra=forbid：经 from_raw 走既有草案构造
    # （剥离 unit 协议附加键 unit_id/chunk_id/char_range——候选/trace 已含引用）
    ev_raw = filled.get("evidence")
    ev_list = ev_raw if isinstance(ev_raw, list) else []
    ap_raw = filled.get("answer_points")
    ap_list = ap_raw if isinstance(ap_raw, list) else []
    evidence = [EvidenceDraft.from_raw(ev) for ev in ev_list if isinstance(ev, dict)]
    points = [AnswerPointDraft.from_raw(ap) for ap in ap_list if isinstance(ap, dict)]
    q = filled.get("question")
    pp = filled.get("paraphrases")
    df = filled.get("difficulty")
    return ParsedGeneration(
        status="generated",
        question=str(q) if q else None,
        paraphrases=[str(x) for x in pp] if isinstance(pp, list) else None,
        evidence=evidence,
        difficulty=str(df) if df else None,
        answer_points=points,
    )


class GenerationPipeline:
    """QA-D1 候选生成编排（单进程串行；不改批次状态机/CLI/S3/S4/S5）。"""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        batch_id: str,
        run_id: str | None = None,
        output_dir: Path,
        input_fingerprints: dict[str, object],
        model_name: str,
        model_version: str | None = None,
        temperature: float = 0.0,
        seed: int = 20261029,
        existing_case_ids: Iterable[str] = (),
        run_mode: str = "real_provider",
        checked_at: datetime | None = None,
        max_calls: int | None = None,
        corpus_note: str | None = None,
        is_test_output: bool | None = None,
        corpus_kind: str | None = None,
        evidence_scope: str | None = "seed_chunks",
        quotas: dict[str, object] | None = None,
        budget_config: BudgetConfig | None = None,
        budget_missing: list[str] | None = None,
        budget_allow_no_budget: bool = False,
        historical_dedup_registry: dict[str, set[str]] | None = None,
        evidence_units_mode: bool = False,
        restriction_chunk_ids: frozenset[str] | set[str] | None = None,
        contextual_chunk_ids: frozenset[str] | set[str] | None = None,
        task_knowledge_point: str | None = None,
        task_angle: str | None = None,
        target_unit_ids: frozenset[str] | set[str] | None = None,
        attempt_id: str | None = None,
    ) -> None:
        if max_calls is not None and max_calls <= 0:
            raise ValueError("max_calls 必须为正整数")
        self.provider = provider
        self.batch_id = batch_id
        # 运行身份（需求 86095）：run_id 每次运行唯一，同批重跑不复用；
        # 仅写入 summary/trace/provider_calls，不进入正式 Case 字段。
        self.run_id = run_id or new_run_id()
        self.output_dir = Path(output_dir)
        self.input_fingerprints = dict(input_fingerprints)
        self.model_name = model_name
        self.model_version = model_version
        self.temperature = temperature
        self.seed = seed
        self.run_mode = run_mode
        # 96283：任务目标传递（修复"只入账本不进 prompt"缺陷）+ 目标单元标记
        self.task_knowledge_point = task_knowledge_point
        self.task_angle = task_angle
        self.target_unit_ids = frozenset(target_unit_ids or ())
        # 96730：请求档案关联的 attempt 身份（task_id@run_id，由 pack_runner 传入）
        self.attempt_id = attempt_id
        # 显式传入优先；否则按替身/运行模式推断。合成语料上的真实模型试跑
        # （trial 入口）必须显式传 True——真实模型≠正式产出，语料仍为测试语料。
        self.is_test_output = (
            is_test_output
            if is_test_output is not None
            else isinstance(provider, FakeProvider) or run_mode == "fake_provider"
        )
        self.generated_at = checked_at or datetime.now(tz=timezone.utc)
        self.existing_case_ids = sorted(set(existing_case_ids))
        # 跨运行/跨批次精确去重登记（需求 87786）：由调用方用
        # build_dedup_registry(scan_root) 一次性快照传入；None=关闭该检查
        # （仅当扫描根不可用；trial 正常路径始终传入）。
        self.historical_dedup_registry = historical_dedup_registry
        self.max_calls = max_calls
        self.corpus_note = corpus_note
        self.corpus_kind = corpus_kind
        self.evidence_scope = evidence_scope
        self.quotas = dict(quotas) if quotas else {}
        self.budget_config = budget_config
        self.budget_missing = list(budget_missing) if budget_missing else []
        self.budget_allow_no_budget = budget_allow_no_budget
        # 93682：证据单元模式（qa_d1_evidence_units）——独立模板版本，
        # 与旧 qa_d1_question_gen 0.5.0 并存隔离；trace 模板字段按模式如实分派
        self.evidence_units_mode = evidence_units_mode
        # 93742-⑥：限制性上下文来源 chunk（免责/事先授权等全局限制章节）——
        # 渲染到独立 [RESTRICTIONS] 段；带入上下文 ≠ 允许偏离任务主题
        self.restriction_chunk_ids = frozenset(restriction_chunk_ids or ())
        # 94865-②：带入上下文来源 chunk（速查表行等非目标内容）——渲染到
        # [BROUGHT-IN CONTEXT] 段；候选须另有目标（theme）单元证据支撑
        self.contextual_chunk_ids = frozenset(contextual_chunk_ids or ())
        # 93742：证据单元索引缓存（run() 预构建；短 ID 按 seed 独立空间）
        self._seed_indexes: dict[str, dict[str, EvidenceUnitIndex]] = {}

    # ------------------------------------------------------------------

    def run(self, selected: list[SeedContext]) -> GenerationResult:
        """对通过输入检查的种子逐个生成；仅合格候选进入输出。"""
        candidates_path = self.output_dir / CANDIDATES_FILENAME
        if candidates_path.exists():
            raise RuntimeError(
                f"输出目录已存在 {CANDIDATES_FILENAME}：禁止重跑覆盖已有候选；"
                "请更换新输出目录，并用 load_existing_case_ids 加载既有编号后继续"
            )
        self.output_dir.mkdir(parents=True, exist_ok=True)

        allocator = CaseIdAllocator.from_existing_ids(self.existing_case_ids)
        seen_keys: set[str] = set()

        # 93742：证据单元模式 run 级预构建——全部 seed 索引一次构建（省逐 seed
        # 重复构建；邻接核对矛盾在此抛 ValueError=预检拒绝，早于任何 Provider
        # 调用）。短 ID 仍按 seed 独立空间分配（stable unit_id 跨 doc 前缀可能
        # 碰撞，不能合并为 run 级键空间）；manifest 累积写并以 seed_id 消歧。
        if self.evidence_units_mode:
            for context in selected:
                self._seed_indexes[context.seed.seed_id] = _build_unit_index(context)

        result = GenerationResult()
        counts = GenerationCounts(seeds_attempted=len(selected))
        failures_by_code: dict[str, int] = {}

        for context in selected:
            if result.auth_aborted:
                result.failures.append(
                    GenerationFailureRecord(
                        batch_id=self.batch_id,
                        seed_id=context.seed.seed_id,
                        code=GenerationFailureCode.AUTH_FAILURE_ABORTED,
                        message="因先前认证/权限失败中止，本种子未发起调用",
                        attempt_no=0,
                        prompt_fingerprint="-",
                    )
                )
                counts.aborted_auth += 1
                failures_by_code[GenerationFailureCode.AUTH_FAILURE_ABORTED.value] = (
                    failures_by_code.get(GenerationFailureCode.AUTH_FAILURE_ABORTED.value, 0) + 1
                )
                continue
            if self.max_calls is not None and len(result.provider_call_log) >= self.max_calls:
                result.failures.append(
                    GenerationFailureRecord(
                        batch_id=self.batch_id,
                        seed_id=context.seed.seed_id,
                        code=GenerationFailureCode.MAX_CALLS_REACHED,
                        message=f"已达模型调用次数上限 max_calls={self.max_calls}，本种子未调用",
                        attempt_no=0,
                        prompt_fingerprint="-",
                    )
                )
                counts.skipped_max_calls += 1
                failures_by_code[GenerationFailureCode.MAX_CALLS_REACHED.value] = (
                    failures_by_code.get(GenerationFailureCode.MAX_CALLS_REACHED.value, 0) + 1
                )
                continue
            category = self._process_one(context, allocator, seen_keys, result)
            if category == "accepted":
                counts.accepted += 1
            elif category == "cannot_generate":
                counts.cannot_generate += 1
                failures_by_code[result.failures[-1].code.value] = (
                    failures_by_code.get(result.failures[-1].code.value, 0) + 1
                )
            elif category == "parse_failed":
                counts.parse_failed += 1
                failures_by_code[result.failures[-1].code.value] = (
                    failures_by_code.get(result.failures[-1].code.value, 0) + 1
                )
            elif category in ("provider_error", "archive_failed"):
                # 96730：archive_failed=发送前留痕写盘失败（fail-closed，未发送）；
                # 与 provider_error 同走逐条失败留痕，不中断批次
                # 97200-Q3：counts 同步分项（口径完整：终态分项和==任务数）
                if category == "provider_error":
                    counts.provider_error += 1
                else:
                    counts.archive_failed += 1
                failures_by_code[result.failures[-1].code.value] = (
                    failures_by_code.get(result.failures[-1].code.value, 0) + 1
                )
            elif category == "budget_blocked":
                counts.budget_blocked += 1
                failures_by_code[result.failures[-1].code.value] = (
                    failures_by_code.get(result.failures[-1].code.value, 0) + 1
                )
            elif category == "auth_aborted":
                result.auth_aborted = True
                counts.aborted_auth += 1
                failures_by_code[result.failures[-1].code.value] = (
                    failures_by_code.get(result.failures[-1].code.value, 0) + 1
                )
            elif category == "duplicate":
                counts.duplicate += 1
                # 去重判定发生在 Provider 调用之后（题面只能调用后产生）——
                # 同步计入 duplicate_after_call；该次调用已在 provider_calls
                # 与用量留痕中体现，不视为零调用（需求 87787）。
                counts.duplicate_after_call += 1
                failures_by_code[result.failures[-1].code.value] = (
                    failures_by_code.get(result.failures[-1].code.value, 0) + 1
                )
            else:  # validation_failed
                counts.validation_failed += 1
                failures_by_code[result.failures[-1].code.value] = (
                    failures_by_code.get(result.failures[-1].code.value, 0) + 1
                )

        case_id_list = [case.case_id for case in result.cases]
        # 97200-Q3：counts 口径交叉校验——权威终态=run() 循环单分支计数；
        # counts 终态分项和必须等于 seeds_attempted，且 accepted+failures_by_code
        # 总和与之一致（两套计数不允许漂移）。
        _counts_sum = (
            counts.accepted
            + counts.cannot_generate
            + counts.parse_failed
            + counts.validation_failed
            + counts.duplicate
            + counts.skipped_max_calls
            + counts.aborted_auth
            + counts.budget_blocked
            + counts.provider_error
            + counts.archive_failed
        )
        if _counts_sum != counts.seeds_attempted:
            raise RuntimeError(
                f"counts 终态分项和 {_counts_sum} ≠ 处理任务数 {counts.seeds_attempted}"
                "——多套计数漂移（97200-Q3）"
            )
        # 97199-P2：终态闭合（任务分母）——互斥性由 run() 循环 elif 分支保证
        _failures_total = sum(failures_by_code.values())
        terminal_state_closure = {
            "tasks_attempted": counts.seeds_attempted,
            "accepted": counts.accepted,
            "failures_total": _failures_total,
            "closed": counts.seeds_attempted == counts.accepted + _failures_total,
            "note": (
                "每任务互斥计入 accepted 或恰好一个失败码（failures_by_code，含 "
                "PROVIDER_ERROR/REQUEST_ARCHIVE_FAILED/MAX_CALLS_REACHED 等）；"
                "调用数见 provider.calls_total（分母=provider_calls），预算决策数见 "
                "budget_check.decisions_total（分母=decisions）——三个分母分开，不相加"
            ),
        }
        facts_mapping = render_facts_mapping(result.facts)
        facts_consistency = check_facts_consistency(case_id_list, facts_mapping)
        if not facts_consistency["one_to_one"]:
            raise RuntimeError(f"答案要点与入选候选不一致：{facts_consistency}")
        summary = GenerationSummary(
            batch_id=self.batch_id,
            run_id=self.run_id,
            dataset_id="QA-D1",
            run_mode=self.run_mode,
            is_test_output=self.is_test_output,
            generated_at=self.generated_at,
            pipeline_version=f"s2-generate/{PIPELINE_VERSION}",
            provider={
                "name": self.model_name,
                "version": self.model_version,
                "params": {"temperature": self.temperature, "seed": self.seed},
                "interface": "LLMProvider.complete",
                "calls_total": len(result.provider_call_log),
                "max_calls": self.max_calls,
                "sdk_max_retries": getattr(self.provider, "max_retries", None),
            },
            template={"id": PROMPT_TEMPLATE_ID, "version": PROMPT_TEMPLATE_VERSION},
            input_fingerprints=self.input_fingerprints,
            counts=counts,
            failures_by_code=dict(sorted(failures_by_code.items())),
            case_ids={
                "count": len(case_id_list),
                "first": case_id_list[0] if case_id_list else None,
                "last": case_id_list[-1] if case_id_list else None,
                "existing_loaded": len(self.existing_case_ids),
            },
            id_mechanism={
                "existing_ids_source": "调用方传入（load_existing_case_ids 于既有输出目录收集）",
                "range": "QAD1-0001..QAD1-9999",
                "rerun_policy": "输出目录已有 candidates.jsonl 即拒绝执行；重跑须换新目录并加载既有编号",
                "concurrency": "仅单进程串行，无文件锁；禁止多进程并发写同一输出目录",
            },
            corpus_note=self.corpus_note,
            corpus_kind=self.corpus_kind,
            budget_check={
                "mode": "estimate",  # 估算模式；exact 未实现
                "note": "estimate_pass 仅为字符比率估算通过，不构成安全保证",
                "config_present": self.budget_config is not None,
                "missing_fields": self.budget_missing,
                "allow_no_budget_exception": self.budget_allow_no_budget,
                "decisions": summarize_budget_decisions(result.budget_decisions)[0],
                # 97199-P4：决策次数（种子数）≠任务数/调用数——三个分母分开，
                # 不得相加或互替；此前 [:1] 写法只统计首个 decision 的 verdict，
                # 混合放行/阻断时其余 verdict 漏计（本轮修复）
                "decisions_total": summarize_budget_decisions(result.budget_decisions)[1],
                "per_seed": [
                    {
                        "seed_id": sid,
                        "verdict": d.verdict,
                        "no_budget_exception_used": d.no_budget_exception_used,
                    }
                    for sid, d in result.budget_decisions
                ],
            },
            evidence_scope=self.evidence_scope,
            quotas=dict(self.quotas),
            provider_calls=len(result.provider_call_log),
            pending_items=list(PENDING_ITEMS),
            relevance_grade_review="pending",  # 97195：见模型字段注释——占位分级未完成语义分级
            terminal_state_closure=terminal_state_closure,  # 97199-P2：任务终态闭合
        )
        _, facts_sha256 = write_facts_file(result.facts, self.output_dir)
        summary.verification_facts = {
            "schema_version": FACTS_INTERFACE_VERSION,
            "file": FACTS_FILENAME,
            "source": FACTS_SOURCE,
            "review_status": FACTS_REVIEW_STATUS,
            "sha256": facts_sha256,
            "entries": len(result.facts),
            "consistency": facts_consistency,
        }
        result.summary = summary
        self._write_outputs(result)
        return result

    # ------------------------------------------------------------------

    def _process_one(
        self,
        context: SeedContext,
        allocator: CaseIdAllocator,
        seen_keys: set[str],
        result: GenerationResult,
    ) -> str:
        """处理单个种子，返回结果类别；失败记录已追加到 result.failures。"""
        seed_id = context.seed.seed_id
        unit_indexes: dict[str, EvidenceUnitIndex] | None = None
        if self.evidence_units_mode:
            # 预检前移（93742-⑤）：渲染即构造索引——邻接核对不一致等输入矛盾
            # 在此抛 ValueError，发生在任何 Provider 调用之前（不花模型额度）。
            # 93742：优先用 run 级预构建索引与全 run 唯一短 ID（多 seed 防碰撞）；
            # 直接调用（无 run 上下文）回退单输入独立构建。
            unit_indexes = self._seed_indexes.get(seed_id)
            if unit_indexes is not None:
                prompt = render_units_prompt_with_map(
                    context,
                    unit_indexes,
                    self.restriction_chunk_ids,
                    self.contextual_chunk_ids,
                    self.task_knowledge_point,
                    self.task_angle,
                    self.target_unit_ids or None,
                )
            else:
                prompt, unit_indexes = _render_units_prompt(
                    context,
                    self.restriction_chunk_ids,
                    None,
                    self.contextual_chunk_ids,
                    self.task_knowledge_point,
                    self.task_angle,
                    self.target_unit_ids or None,
                )
            assert unit_indexes is not None  # 两分支均已赋值（mypy 收窄）
            # 93689-②：短 ID 映射表随 run 落盘（运行内身份，非跨运行证据身份）；
            # 93742：char_range 为 chunk 级坐标 + role 标注 theme/restriction；
            # 多 seed 累积写（读已有合并），不再被后续 seed 覆盖。
            from openkb_eval.datasets.builder.s2_generate.evidence_units import (
                short_id_manifest as _short_id_manifest,
            )

            rows = _short_id_manifest(
                unit_indexes,
                _assign_short_ids(unit_indexes),
                self.restriction_chunk_ids or None,
                seed_id=seed_id,
                contextual_chunks=self.contextual_chunk_ids or None,
            )
            mp = self.output_dir / "evidence_unit_short_ids.json"
            mp.parent.mkdir(parents=True, exist_ok=True)
            if mp.exists():
                # 累积合并：短 ID 按 seed 独立空间分配，消歧键 = (seed_id, short_id)
                try:
                    known = {
                        (r.get("seed_id"), r.get("short_id")): r
                        for r in json.loads(mp.read_text(encoding="utf-8"))
                    }
                except json.JSONDecodeError:
                    known = {}
                rows = [
                    r for r in rows if (r.get("seed_id"), r.get("short_id")) not in known
                ] + list(known.values())
            mp.write_text(
                json.dumps(rows, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
        else:
            prompt = render_qa_d1_prompt(context)
        prompt_fp = fingerprint_prompt(prompt)

        # 97199-P3：调用状态闭包——provider 调用发生后置位；此后所有失败
        # （解析/校验/去重等）默认记 call_attempted=True 并关联本次 call 序号。
        # 调用前失败（预算阻断/请求留档失败）保持未调用默认。
        _call_state: dict[str, bool | int | None] = {"attempted": False, "ref": None}

        def record_failure(
            code: GenerationFailureCode,
            message: str,
            *,
            call_attempted: bool | None = None,
            call_ref: int | None = None,
        ) -> None:
            """attempt_no 语义不变（首次尝试=1；0 仅调用上限未发起尝试）；
            call_attempted/call_ref 缺省取调用状态闭包。"""
            result.failures.append(
                GenerationFailureRecord(
                    batch_id=self.batch_id,
                    seed_id=seed_id,
                    code=code,
                    message=message,
                    attempt_no=1,
                    prompt_fingerprint=prompt_fp,
                    call_attempted=bool(_call_state["attempted"])
                    if call_attempted is None
                    else call_attempted,
                    call_ref=int(_call_state["ref"])
                    if call_ref is None and _call_state["ref"] is not None
                    else call_ref,
                )
            )

        # H03：完整请求渲染后、Provider 调用前的预算检查（真实 Provider 时生效）
        if self.budget_config is not None or not isinstance(self.provider, FakeProvider):
            decision = check_budget(prompt, self.budget_config, self.budget_missing)
            result.budget_decisions.append((seed_id, decision))
            if decision.verdict == "blocked_context_too_long":
                record_failure(
                    GenerationFailureCode.CONTEXT_TOO_LONG,
                    budget_detail_message(decision),
                )
                return "budget_blocked"
            if decision.verdict == "blocked_config_missing":
                if not self.budget_allow_no_budget:
                    record_failure(
                        GenerationFailureCode.BUDGET_CONFIG_MISSING,
                        budget_detail_message(decision),
                    )
                    return "budget_blocked"
                # 受控例外：显式开启 + 运行留痕（no_budget_exception_used）
                decision.no_budget_exception_used = True
        else:
            result.budget_decisions.append(
                (
                    seed_id,
                    BudgetDecision(
                        mode="estimate",
                        verdict="estimate_pass",
                        est_input_tokens=None,
                        budget_total=None,
                        context_window=None,
                        request_max_tokens=None,
                        margin_tokens=None,
                        chars_per_token=None,
                    ),
                )
            )  # FakeProvider 本地测试：无网络请求，不做预算判定

        # 96730：发送前持久化最终请求体及 SHA（fail-closed——留痕不成不发送；
        # 档案不含鉴权密钥/请求头凭据；交付原件仅受控存储，普通交付只给脱敏版）
        call_index = len(result.provider_call_log) + 1
        try:
            archive_request_body(
                output_dir=self.output_dir,
                run_id=self.run_id,
                seed_id=seed_id,
                call_index=call_index,
                prompt=prompt,
                model=self.model_name,
                temperature=self.temperature,
                seed_param=self.seed,
                attempt_id=self.attempt_id,
            )
        except OSError as exc:
            record_failure(
                GenerationFailureCode.REQUEST_ARCHIVE_FAILED,
                f"{type(exc).__name__}: {exc}（96730 fail-closed：请求体留痕写盘失败，不发送）",
            )
            return "archive_failed"

        try:
            raw = self.provider.complete(
                prompt, model=self.model_name, temperature=self.temperature, seed=self.seed
            )
        except ProviderAuthError as exc:  # 认证/权限失败：本种子失败并整批停止
            update_request_archive_post_send(
                output_dir=self.output_dir,
                run_id=self.run_id,
                seed_id=seed_id,
                call_index=call_index,
                call_status="auth_aborted",
                raw_response=None,
            )
            record_failure(
                GenerationFailureCode.AUTH_FAILURE_ABORTED,
                f"{type(exc).__name__}: {exc}（停止后续调用，不自动切换模型/端点）",
                call_attempted=True,
                call_ref=call_index,
            )
            return "auth_aborted"
        except Exception as exc:  # 其余失败不静默降级：逐条记录后继续批次
            # 95966-②：失败请求也留调用记录（此前异常路径不落 provider_calls，
            # 导致真实已发出的请求无痕——404 轮两请求即此缺口）。记录身份/时间/
            # 目标路由与模型/HTTP 状态/脱敏错误/服务端 request_id（如有）；
            # usage 不可得记 None（unknown），不伪造返回值。
            exc_status = getattr(exc, "status_code", None)
            exc_body = getattr(exc, "body", None)
            server_request_id = None
            if isinstance(exc_body, dict):
                req_id = exc_body.get("request_id") or exc_body.get("id")
                if isinstance(req_id, str):
                    server_request_id = req_id
            elif hasattr(exc, "response") and getattr(exc.response, "headers", None) is not None:
                hdr = exc.response.headers
                server_request_id = hdr.get("x-request-id") or hdr.get("request-id") or None
            result.provider_call_log.append(
                {
                    "batch_id": self.batch_id,
                    "run_id": self.run_id,
                    "seed_id": seed_id,
                    "prompt_fingerprint": prompt_fp,
                    "raw_response": None,
                    "call_status": "provider_error",
                    "attempted_at": datetime.now(tz=timezone.utc).isoformat(),
                    "target_model": self.model_name,
                    "http_status": exc_status,
                    "error_type": type(exc).__name__,
                    "error_message_redacted": f"{exc}"[:200],
                    "server_request_id": server_request_id,
                    "usage": None,
                    "usage_available": False,
                }
            )
            update_request_archive_post_send(
                output_dir=self.output_dir,
                run_id=self.run_id,
                seed_id=seed_id,
                call_index=call_index,
                call_status="provider_error",
                raw_response=None,
            )
            record_failure(
                GenerationFailureCode.PROVIDER_ERROR,
                f"Provider 调用失败：{type(exc).__name__}: {exc}",
                call_attempted=True,
                call_ref=call_index,
            )
            return "provider_error"
        report = getattr(self.provider, "last_call_report", None)
        result.provider_call_log.append(
            {
                "batch_id": self.batch_id,
                "run_id": self.run_id,
                "seed_id": seed_id,
                "prompt_fingerprint": prompt_fp,
                "raw_response": raw,
                "model_configured": (report or {}).get("model_configured"),
                "model_reported": (report or {}).get("model_reported"),
                # 实际发送的请求参数与服务端 finish_reason（需求 85816；
                # 替身 Provider 未提供时为 None，如实留痕）
                "request_params": (report or {}).get("request_params"),
                "finish_reason": (report or {}).get("finish_reason"),
                "usage": (report or {}).get("usage"),
                "latency_ms": (report or {}).get("latency_ms"),
                # 97217-②：响应形态证据（response_id/附加字段/tool_calls）随调用留痕
                "response_id": (report or {}).get("response_id"),
                "message_extra_fields": (report or {}).get("message_extra_fields"),
                "tool_calls_present": (report or {}).get("tool_calls_present"),
            }
        )
        # 96730：发送成功后回填请求档案结果侧（usage/latency 权威留痕仍在
        # provider_calls.jsonl；两侧经 run_id/seed_id/prompt_fingerprint 对账）
        update_request_archive_post_send(
            output_dir=self.output_dir,
            run_id=self.run_id,
            seed_id=seed_id,
            call_index=call_index,
            call_status="responded",
            raw_response=raw,
        )

        # 97199-P3：调用已发生——置位状态闭包，此后失败记录默认
        # call_attempted=True 并关联本次 provider_calls 序号（call_index）。
        _call_state["attempted"] = True
        _call_state["ref"] = call_index

        if self.evidence_units_mode:
            assert unit_indexes is not None  # 渲染分支已赋值（mypy 收窄）
            outcome = _parse_units_output(raw, unit_indexes, seed_id=seed_id)
        else:
            outcome = parse_provider_output(raw)

        if isinstance(outcome, ParseFailure):
            code_map = {
                ParseErrorCode.INVALID_JSON: GenerationFailureCode.PARSE_INVALID_JSON,
                ParseErrorCode.INVALID_STRUCTURE: GenerationFailureCode.PARSE_INVALID_STRUCTURE,
                ParseErrorCode.UNKNOWN_STATUS: GenerationFailureCode.PARSE_UNKNOWN_STATUS,
            }
            record_failure(code_map[outcome.code], f"解析失败：{outcome.message}")
            return "parse_failed"

        if outcome.status == "cannot_generate":
            record_failure(
                GenerationFailureCode.PROVIDER_CANNOT_GENERATE,
                f"模型明确拒绝出题：{outcome.reason}",
            )
            return "cannot_generate"

        # 证据文档必须来自本次输入（模型不得引用未提供文档）
        evidence_docs = list(dict.fromkeys(item.doc_id for item in outcome.evidence or []))
        try:
            narrowed = context.with_evidence(evidence_docs)
        except ValueError as exc:
            record_failure(
                GenerationFailureCode.REFERENCE_VALIDATION_FAILED, f"证据引用非法：{exc}"
            )
            return "validation_failed"

        # 94865-②：出题目标可检查边界——候选必须有目标（theme）证据支撑：
        # evidence 单元中至少一个不属于限制性/带入上下文；仅引用带入速查表或
        # 限制上下文、未涉及目标的题拒收留痕（限制条款可参与必要条件说明，
        # 不简单禁止引用——它们允许出现在 evidence，但不能是唯一支撑）。
        # 96283-②：指定 target_unit_ids 时收紧——至少一个证据单元须属于出题
        # 目标集合（同块参考/带入上下文可辅助解释，但不能用其另起题目）。
        if self.evidence_units_mode and unit_indexes is not None:
            non_goal = self.restriction_chunk_ids | self.contextual_chunk_ids
            # 97190-②：证据身份以稳定 unit_id 直查（seed 作用域内唯一），不按
            # 文本反查猜身份——同文本可存在于多个不同角色/文档/chunk 单元，按
            # text 建字典会互相覆盖导致角色误判。无 unit_id 的旧形态仅当该文本
            # 在本 seed 内**唯一**命中单元时才认定；多义（同文异单元）不认定
            # （保守：不计入 theme/target 判定，如全部多义则按缺目标拒收留痕）。
            unit_by_id: dict[str, EvidenceUnit] = {
                u.unit_id: u for idx in unit_indexes.values() for u in idx.units
            }
            units_by_text: dict[str, list[EvidenceUnit]] = {}
            for _u in unit_by_id.values():
                units_by_text.setdefault(_u.text, []).append(_u)

            def _resolve_unit(item: EvidenceDraft) -> EvidenceUnit | None:
                if item.unit_id is not None:
                    return unit_by_id.get(item.unit_id)
                hits = units_by_text.get(item.span)
                return hits[0] if hits and len(hits) == 1 else None

            theme_hits = [
                item
                for item in (outcome.evidence or [])
                if (u := _resolve_unit(item)) is not None and u.chunk_id not in non_goal
            ]
            if not theme_hits:
                record_failure(
                    GenerationFailureCode.THEME_VALIDATION_FAILED,
                    "候选缺目标证据支撑：evidence 仅含限制性/带入上下文单元（或同文"
                    "异单元身份不明，97190-②保守不认定）"
                    f"（restriction={sorted(self.restriction_chunk_ids)}，"
                    f"contextual={sorted(self.contextual_chunk_ids)}）——题面未涉及出题目标，拒收",
                )
                return "validation_failed"
            if self.target_unit_ids:
                target_hits = [
                    item
                    for item in theme_hits
                    if (u := _resolve_unit(item)) is not None and u.unit_id in self.target_unit_ids
                ]
                if not target_hits:
                    record_failure(
                        GenerationFailureCode.THEME_VALIDATION_FAILED,
                        "候选未引用出题目标单元：evidence 均为同块参考/限制/带入上下文"
                        f"（target_unit_ids={sorted(self.target_unit_ids)[:6]}）——"
                        "非目标单元不得另起题目，拒收",
                    )
                    return "validation_failed"

        # 跨运行/跨批次精确查重先行（需求 87786）：新主问题或任一改写命中
        # 历史主问题/改写任一文本（归一化后一致）即拒收；记录命中的历史
        # case_id 与原因；不消耗额外请求补题（跳过该种子，max_calls 不变）。
        assert outcome.question is not None and outcome.paraphrases is not None
        if self.historical_dedup_registry is not None:
            hist_hit = check_cross_run_duplicate(
                outcome.question, outcome.paraphrases, self.historical_dedup_registry
            )
            if hist_hit is not None:
                record_failure(
                    GenerationFailureCode.EXACT_DUPLICATE,
                    f"跨运行精确重复：{hist_hit['reason']}；命中历史 "
                    f"case_id={hist_hit['matched_case_ids']}（本运行 "
                    f"{self.run_id}，新文本类别={hist_hit['new_text_kind']}）。"
                    "已调用后判重复：该次 Provider 调用已发生并计入用量，"
                    "非调用前跳过（不补题）",
                )
                return "duplicate"

        # 批内精确去重先行（编号只分配给通过去重的候选，避免烧号产生空洞）
        dedup_key = exact_dedup_key(outcome.question, outcome.paraphrases)
        if dedup_key in seen_keys:
            record_failure(
                GenerationFailureCode.EXACT_DUPLICATE,
                "question∪paraphrases 归一化哈希与批内已有候选精确重复。"
                "已调用后判重复：该次 Provider 调用已发生并计入用量，"
                "非调用前跳过（不补题）",
            )
            return "duplicate"

        # 答案要点草案校验（需求 84329【2】【4】）：每条要点必须有输入证据依据；
        # 不合格则整条候选拒收（保证要点与入选候选 1:1，无孤立/遗漏记录）
        assert outcome.answer_points is not None
        for draft in outcome.answer_points:
            if draft.doc_id not in set(evidence_docs):
                record_failure(
                    GenerationFailureCode.FACTS_VALIDATION_FAILED,
                    f"答案要点依据文档不在证据范围内：{draft.doc_id}",
                )
                return "validation_failed"
            if draft.span not in context.doc_texts.get(draft.doc_id, ""):
                record_failure(
                    GenerationFailureCode.FACTS_VALIDATION_FAILED,
                    f"答案要点依据片段未出现在证据原文中：{draft.doc_id}",
                )
                return "validation_failed"

        # 代码注入受控字段：case_id / dataset_id / source / evaluation_k / scenario
        try:
            case = CandidateCase(
                case_id=allocator.next_id(),
                dataset_id="QA-D1",
                question=outcome.question or "",
                paraphrases=outcome.paraphrases or [],
                gold_doc_ids=evidence_docs,
                gold_spans=[
                    GoldSpan(doc_id=item.doc_id, span=item.span) for item in outcome.evidence or []
                ],
                relevance_grades=aggregate_document_grades(outcome.evidence or []),
                scenario=context.seed.scenario,
                difficulty=outcome.difficulty or "easy",  # type: ignore[arg-type]
                source="synthetic",
            )
        except ValidationError as exc:
            record_failure(
                GenerationFailureCode.CASE_VALIDATION_FAILED,
                f"候选结构校验未通过（{exc.error_count()} 处）：{exc.errors()[0]['msg']}",
            )
            return "validation_failed"

        issues = validate_candidate(
            case,
            doc_ids=set(context.doc_ids),
            evidence_doc_ids=narrowed.evidence_doc_ids,
            doc_texts=context.doc_texts,
        )
        if issues:
            detail = "; ".join(f"{i.code.value}:{i.field}" for i in issues)
            record_failure(
                GenerationFailureCode.REFERENCE_VALIDATION_FAILED,
                f"引用/原文匹配校验未通过：{detail}",
            )
            return "validation_failed"

        seen_keys.add(dedup_key)

        trace = CandidateTrace(
            case_id=case.case_id,
            seed_id=seed_id,
            batch_id=self.batch_id,
            run_id=self.run_id,
            chunk_ids=[c.chunk_id for c in context.chunks],
            doc_ids=context.doc_ids,
            dataset_id="QA-D1",
            provenance_snapshot=[
                ProvenanceEntry(
                    chunk_id=c.chunk_id,
                    doc_id=c.doc_id,
                    kind=c.provenance.kind,
                    license=c.provenance.license,
                    classification=c.provenance.classification,
                    license_verified=c.provenance.license_verified,
                )
                for c in context.chunks
            ],
            model_name=self.model_name,
            model_version=self.model_version,
            model_params={"temperature": self.temperature, "seed": self.seed},
            template_id=(
                EVIDENCE_UNIT_TEMPLATE_ID if self.evidence_units_mode else PROMPT_TEMPLATE_ID
            ),
            template_version=(
                EVIDENCE_UNIT_TEMPLATE_VERSION
                if self.evidence_units_mode
                else PROMPT_TEMPLATE_VERSION
            ),
            prompt_fingerprint=prompt_fp,
            pipeline_version=f"s2-generate/{PIPELINE_VERSION}",
            generated_at=self.generated_at,
            attempts=[AttemptRecord(attempt_no=1, outcome="accepted")],
            selected_evidence_unit_ids=(
                list(dict.fromkeys(d.unit_id for d in outcome.evidence or [] if d.unit_id is not None))
                if self.evidence_units_mode else None
            ),
            answer_point_unit_ids=(
                [d.unit_id for d in outcome.answer_points or [] if d.unit_id is not None]
                if self.evidence_units_mode else None
            ),
        )
        result.cases.append(case)
        result.traces.append(trace)
        result.facts.append(
            CaseFacts(
                case_id=case.case_id,
                answer_points=[
                    AnswerPoint(point=d.point, doc_id=d.doc_id, span=d.span)
                    for d in (outcome.answer_points or [])
                ],
            )
        )
        return "accepted"

    # ------------------------------------------------------------------

    def _write_outputs(self, result: GenerationResult) -> None:
        # 93035 写盘纪律（93161 补齐 D1 路径遗漏点）：全部文本写盘显式
        # newline="\n"（防 Windows 平台 CRLF 翻译破坏跨平台字节一致性）。
        with (self.output_dir / CANDIDATES_FILENAME).open(
            "w", encoding="utf-8", newline="\n"
        ) as handle:
            for case, trace in zip(result.cases, result.traces, strict=True):
                handle.write(
                    json.dumps(
                        {
                            "case": case.model_dump(mode="json"),
                            "trace": trace.model_dump(mode="json"),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        with (self.output_dir / FAILURES_FILENAME).open(
            "w", encoding="utf-8", newline="\n"
        ) as handle:
            for failure in result.failures:
                handle.write(failure.model_dump_json() + "\n")
        with (self.output_dir / PROVIDER_CALLS_FILENAME).open(
            "w", encoding="utf-8", newline="\n"
        ) as handle:
            for entry in result.provider_call_log:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        summary = result.summary
        assert summary is not None
        (self.output_dir / SUMMARY_FILENAME).write_text(
            json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )


def build_fake_pipeline(
    *,
    batch_id: str,
    output_dir: Path,
    input_fingerprints: dict[str, object],
    mode: FakeMode | None = None,
    existing_case_ids: Iterable[str] = (),
    checked_at: datetime | None = None,
) -> GenerationPipeline:
    """构造 FakeProvider 测试管线（产物一律标记 is_test_output=true）。"""
    provider: LLMProvider = FakeProvider(mode) if mode is not None else FakeProvider()
    return GenerationPipeline(
        provider,
        batch_id=batch_id,
        output_dir=output_dir,
        input_fingerprints=input_fingerprints,
        model_name=FAKE_PROVIDER_MODEL_NAME,
        model_version=FAKE_PROVIDER_MODEL_VERSION,
        existing_case_ids=existing_case_ids,
        run_mode="fake_provider",
        checked_at=checked_at,
    )


__all__ = [
    "CANDIDATES_FILENAME",
    "FAILURES_FILENAME",
    "GenerationCounts",
    "GenerationFailureCode",
    "GenerationFailureRecord",
    "GenerationPipeline",
    "GenerationResult",
    "GenerationSummary",
    "PENDING_ITEMS",
    "PIPELINE_VERSION",
    "PROVIDER_CALLS_FILENAME",
    "SUMMARY_FILENAME",
    "build_fake_pipeline",
    "exact_dedup_key",
    "load_existing_case_ids",
    "normalize_text",
]
