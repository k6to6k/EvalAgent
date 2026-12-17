"""QA-D2 最小闭环（需求 88181）：两条构造路径，复用 S2 既有组件。

路径一 NATIVE_CONVERTED（零模型调用）：
    FinQA/TAT-QA 官方原题（已有 question/answer/table）直接转换为
    QAD2CandidateCase；原题不改写、不重生成。answer 原值字符串化为
    answer_points（算术结果不改算）。表格与上下文以官方条目的
    converted_text 整体作为 gold 文档（不裁剪、不重排版）。

路径二 SELF_GEN（模型基于公共语料自出题）：
    复用 Provider 接口、预算检查（budget.check_budget）、编号
    （CaseIdAllocator）、跨运行精确去重（check_cross_run_duplicate）与
    交接格式（candidates.jsonl 的 case+trace 包装）。本轮仅离线替身
    （FakeProvider）验证管线连通，真实模型调用额度不扩大（0 次）。

域外口径（§2.2 QA-D2）：是否域外取决于与**被测知识库**的关系
（gold 不在被测语料中），不能只凭 S1 cross_domain 标签认定；
尚未对照被测库确认前一律 external_status=pending_verification。

上游缺字段如实登记（native_chunk_link / paraphrases / 字面 span），
不补造。BEIR_NATIVE 预留 FiQA 原生 queries+qrels 路径，本模块不套用。
"""

from __future__ import annotations

import json
import re as _re
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from openkb_eval.datasets.builder.s2_generate.budget import (
    BudgetConfig,
    budget_detail_message,
    check_budget,
)
from openkb_eval.datasets.builder.s2_generate.generate import (
    check_cross_run_duplicate,
    normalize_text,
)
from openkb_eval.datasets.builder.s2_generate.models import (
    QAD2_NATIVE_SOURCE_MARK,
    CaseIdAllocator,
    GoldSpan,
    ProvenanceEntry,
    QAD2CandidateCase,
    RelevanceGrade,
)
from openkb_eval.datasets.builder.s2_generate.point_revision import check_d2_claims
from openkb_eval.datasets.builder.s2_generate.prompts import fingerprint_prompt

QA_D2_DATASET_ID = "QA-D2"
QA_D2_PIPELINE_VERSION = "s2-qad2/0.1.0"
QAD2_TEMPLATE_ID = "qa_d2_question_gen"
#: 离线验证草案：真实执行前需团队评审（本轮零真实调用）
QAD2_TEMPLATE_VERSION = "0.2.0-draft-offline"

QAD2_SELFGEN_PROMPT_TEMPLATE = """You are constructing a single-hop retrieval case for QA-D2 (cross-domain, PUBLIC track).
Given a PUBLIC corpus chunk (Chinese policy text or English financial text/table), write ONE
question in the source language answerable from this chunk alone.
Rules:
1. Single hop only: the answer must be locatable within the chunk.
2. Keep table cell values, units and fiscal years exactly as in the chunk.
3. Do not invent facts not present in the chunk.
4. Use complete independently supported claims, not isolated dates, agency names or list fragments.
   Keep a list with its shared predicate. Distinguish different conditions, exceptions and time bounds.
   For tables bind each amount to its row, column, date, units and sign without computing a new value.
5. Answer only what was asked; do not score a premise already given in the question. Preserve
   all required facts. Both paraphrases must keep the same scope, polarity and conditions.
6. The literal gold span must include the qualifying context for every answer point.
Chunk (doc_id={doc_id}):
{chunk_text}
Return JSON: {{"status":"generated","question":"...","paraphrases":["...","..."],
"gold_span":"literal span from chunk","answer_points":["..."],"difficulty":"easy|medium|hard"}}
"""


class ExternalStatus(str, Enum):
    """域外核验状态：cross_domain 标签≠域外成立，须对照被测知识库确认。"""

    PENDING_VERIFICATION = "pending_verification"
    CONFIRMED_EXTERNAL = "confirmed_external"
    CONFIRMED_IN_DOMAIN = "confirmed_in_domain"


class NativeConvertTrace(BaseModel):
    """路径一溯源记录（不复用 CandidateTrace：其强绑定 s2_llm_generate/SELF_GEN）。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    seed_id: str | None
    native_id: str  # 官方原题条目 ID（TAT-QA uid / FinQA 样例 id）
    batch_id: str
    run_id: str | None = None
    dataset_id: str = QA_D2_DATASET_ID
    build_method: str = "s2_native_convert"
    dataset_source_mark: str = QAD2_NATIVE_SOURCE_MARK  # 内部路径标识，非正式契约枚举（88221）
    provenance_snapshot: list[ProvenanceEntry]
    pipeline_version: str = QA_D2_PIPELINE_VERSION
    generated_at: datetime
    model_name: str | None = None  # 原题直通：无模型参与
    model_calls: int = 0
    attempts: list[dict[str, Any]] = Field(default_factory=list)
    # QA-D2 专项如实登记
    external_status: str = ExternalStatus.PENDING_VERIFICATION.value
    external_check_note: str = (
        "cross_domain 为 S1 标签；是否域外须对照被测知识库（gold 不在被测语料中）"
        "确认，尚未确认，不据标签认定"
    )
    native_chunk_link: str  # "linked:<chunk_id,...>" | "not_found_in_batches:<batch,...>"
    paraphrases_status: str  # "pending_native_no_paraphrase" | "draft_pending_review" | "generated"
    span_status: str  # "literal_span_linked" | "computed_answer_no_literal_span"
    difficulty_basis: str  # 推断依据，不冒充分层抽样
    # 三层通过口径（需求 88221；状态修正 88222）：接口测试通过 ≠ 来源核验通过 ≠ 正式交付通过
    formal_delivery_status: str = "blocked_paraphrases_missing"  # 原题无改写 → 阻断正式交付
    # 来源核验四项清单：native_id 关联与包内证据可先完成；官方固定文件字节比对
    # 或可信回执任缺其一，source_verification_status 保持 pending（88222），
    # 不得写 passed/verified。
    source_verification_status: str = "pending"
    source_verification_checklist: dict[str, bool] = Field(
        default_factory=lambda: {
            "native_id_linked": False,
            "package_evidence_checked": False,
            "official_byte_comparison": False,
            "trusted_receipt": False,
        }
    )
    # 来源按事实分别记录（需求 88774）：原题与改写分离——原题保留数据集、
    # 固定版本、原题 UID 和许可；改写（模型或人工）单独记录作者/模型、
    # 模板版本与时间。原题整体不标成模型生成。
    origin_question: dict[str, Any] = Field(default_factory=dict)
    paraphrases_draft: list[dict[str, Any]] = Field(default_factory=list)


# —— 来源核验（需求 88221）——
SYNTHETIC_DOC_PATTERN_HINTS = ("tatqa-tatqa-company-",)


def assert_no_synthetic_as_native(corpus: list[dict[str, Any]], *, batch_label: str) -> list[str]:
    """已纠正的合成批次不得冒充官方原生数据（需求 88221）。

    返回冲突清单（空即通过）。命中合成特征的 chunk 无论其 kind 标注为何
    （含 kind=beir 或 *_native），该批次都不得作为官方原生数据源：
    - provenance.classification=synthetic；
    - doc_id 呈现已知合成序列特征（如 B-2026-11-04 的
      tatqa-tatqa-company-NN-YYYY 递增序列，85431/88221 确证为合成演示）。
    """
    conflicts: list[str] = []
    for c in corpus:
        pv = c.get("provenance") or {}
        kind = str(pv.get("kind") or "")
        reasons = []
        if str(pv.get("classification") or "").lower() == "synthetic":
            reasons.append("classification=synthetic")
        if any(h in str(c.get("doc_id") or "") for h in SYNTHETIC_DOC_PATTERN_HINTS):
            reasons.append(f"doc_id 呈合成序列特征（{c.get('doc_id')}）")
        if reasons:
            conflicts.append(
                f"[{batch_label}] chunk {c.get('chunk_id')} kind={kind or '∅'} "
                f"不得冒充官方原生数据：{'; '.join(reasons)}"
            )
    return conflicts


def link_native_to_chunks(
    entry: NativeEntry, corpora: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    """native_id 优先关联（需求 88221 第 3 条）。

    先按 provenance.native_id 精确匹配各批次 chunk（**不因重切分后全文
    不相等而判无映射**）；命中后核表格行与段落正文（子串级）；均未命中才
    判 not_found，并按具体 entry、chunk、字段输出缺项。
    返回含 matched_batch 与命中批次 doc_id（gold 锚定目标）。
    """
    native_id = entry.native_id
    report: dict[str, Any] = {
        "native_id": native_id,
        "matched_batch": None,
        "matched_doc_id": None,
        "linked_chunks": [],
        "basis": None,
        "content_check": {},
        "missing": [],
    }
    for batch_label, corpus in corpora.items():
        hits = [
            c
            for c in corpus
            if str((c.get("provenance") or {}).get("native_id") or "") == native_id
        ]
        if not hits:
            report["missing"].append(
                {
                    "entry": native_id,
                    "batch": batch_label,
                    "field": "provenance.native_id",
                    "detail": f"批次 {len(corpus)} chunk 中无 native_id 精确匹配",
                }
            )
            continue
        checks = {}
        for c in hits:
            text = str(c.get("text") or "")
            rows = [
                str(cell)
                for cell in _iter_table_cells(entry)
                if str(cell).strip() and str(cell) in text
            ]
            paras = [p for p in _iter_paragraph_texts(entry) if p.strip() and p in text]
            checks[c["chunk_id"]] = {"table_cells_found": len(rows), "paragraphs_found": len(paras)}
        report.update(
            {
                "matched_batch": batch_label,
                "matched_doc_id": hits[0].get("doc_id"),
                "linked_chunks": [c["chunk_id"] for c in hits],
                "basis": "native_id_exact+content_substring",
                "content_check": checks,
            }
        )
        return report
    report["basis"] = "not_found_in_batches"
    return report


def _iter_table_cells(entry: NativeEntry) -> list[Any]:
    table = (entry.official_entry.get("table") or {}).get("table") or []
    return [cell for row in table for cell in row]


def _iter_paragraph_texts(entry: NativeEntry) -> list[str]:
    return [str(p.get("text") or "") for p in (entry.official_entry.get("paragraphs") or [])]


# —— 判据关联（需求 88715 块三）——

#: 判据字段（陈宇附件原样保留，不改名不改值）
JUDGMENT_FIELDS = (
    "uid",
    "answer_type",
    "answer_from",
    "derivation",
    "scale",
    "req_comparison",
    "rel_paragraphs",
)


def extract_judgment(question: dict[str, Any]) -> dict[str, Any]:
    """原样提取单题判据字段（question UID、answer_type、answer_from、
    derivation、scale、req_comparison、rel_paragraphs）。"""
    return {k: question.get(k) for k in JUDGMENT_FIELDS}


def locate_judgment_evidence(
    judgment: dict[str, Any],
    answers: list[str],
    evidence_text: str,
) -> dict[str, Any]:
    """按判据题型定位实际证据（区分四类，不把算术结果硬找成原文 span）。

    - span：answer 各分量做词边界锚定（判据已确认直取；数值亦锚）；
    - multi-span：各分量分别锚定（多 span）；
    - arithmetic：不锚 span——答案为计算结果，derivation 原样留档，
      仅核对 derivation 操作数是否出现在证据文本（登记，不充当 span）；
    - req_comparison=true：额外核对比较操作数（derivation 中数值）。
    返回 {spans: [{span,...}], span_status, comparison_operands_check, note}。
    """
    at = str(judgment.get("answer_type") or "")
    spans: list[dict[str, str]] = []
    operands_check: list[dict[str, Any]] = []
    if at in ("span", "multi-span"):
        for a in answers:
            if a and _word_boundary_hit(evidence_text, a):
                spans.append({"span": a})
        status = "literal_span_linked_by_judgment" if spans else "span_not_found_by_judgment"
    elif at == "arithmetic":
        status = "arithmetic_no_literal_span_by_judgment"  # 计算结果不硬找 span
    else:
        status = f"unknown_answer_type:{at or '∅'}"
    # derivation 操作数核对（算术/比较均登记，不充当答案 span）
    derivation = str(judgment.get("derivation") or "")
    if derivation:
        import re as _re

        for num in _re.findall(r"\d+(?:\.\d+)?", derivation):
            operands_check.append(
                {"operand": num, "found_in_evidence": _word_boundary_hit(evidence_text, num)}
            )
    return {
        "spans": spans,
        "span_status": status,
        "comparison_operands_check": operands_check,
        "note": (
            "answer_type=arithmetic：答案为推导值不锚原文 span；derivation 操作数仅作核对登记"
            if at == "arithmetic"
            else ""
        ),
    }


class NativeEntry(BaseModel):
    """官方原题证据条目（如 tatqa_seed_official_entries.json 的一行）。"""

    model_config = ConfigDict(extra="allow")

    seed_id: str | None = None
    native_id: str
    official_entry: dict[str, Any]
    converted_text: str
    provenance: dict[str, Any]


def load_native_entries(path: Path) -> list[NativeEntry]:
    entries = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError(f"原题证据文件应为数组：{path}")
    return [NativeEntry.model_validate(e) for e in entries]


def delivery_gate(trace: NativeConvertTrace) -> dict[str, bool]:
    """三层通过口径（需求 88221/88222）：接口测试通过 ≠ 来源核验通过 ≠ 正式交付通过。

    - interface_ok：转换结构通过校验（pydantic 层），仅证明管线可跑；
    - source_verified：来源核验**四项清单全部通过**（native_id 关联、包内证据
      核对、官方固定文件字节比对、可信回执）——官方比对或回执任缺其一，
      状态保持 pending，不得写 passed（需求 88222）；
    - formal_ok：满足规范 §3.2 正式交付（paraphrases 必填 2-3 句等）——
      原题缺 paraphrases 时明确阻断，不得以空数组宣称完整合规。
    """
    checklist = trace.source_verification_checklist
    return {
        "interface_ok": True,
        "source_verified": all(checklist.values())
        and trace.source_verification_status == "verified",
        "formal_ok": trace.formal_delivery_status == "ready",
    }


def _answer_texts(answer: Any) -> list[str]:
    """官方 answer 原值字符串化：不改算、不改单位、不改大小写。"""
    if isinstance(answer, list):
        return [str(a) for a in answer]
    return [str(answer)]


def infer_difficulty(answer: Any) -> tuple[Literal["easy", "medium"], str]:
    """难度机械推断（可解释规则，非分层抽样结果）。

    lookup（文本直取）→ easy；arithmetic（数值型答案，含计算结果）→ medium。
    """
    texts = _answer_texts(answer)
    if any(_is_numeric(t) for t in texts):
        return "medium", "inferred_from_answer_kind:arithmetic"
    return "easy", "inferred_from_answer_kind:lookup"


def _is_numeric(text: str) -> bool:
    try:
        float(str(text).replace(",", "").replace("$", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return False
    return True


def _word_boundary_hit(converted_text: str, answer: str) -> bool:
    """answer 在 converted_text 中存在**词边界命中**（防止数值子串误锚定）。

    例："100" 不命中 "$ 1000"（其后紧跟数字），"$ 1000" 命中单元格 "$ 1000"。
    """
    import re

    pattern = r"(?<![0-9.\-])" + re.escape(answer) + r"(?![0-9])"
    return re.search(pattern, converted_text) is not None


def convert_native_entry(
    entry: NativeEntry,
    case_id: str,
    batch_id: str,
    *,
    generated_at: datetime | None = None,
    question_index: int = 0,
    chunk_link: str | None = None,
) -> tuple[QAD2CandidateCase, NativeConvertTrace]:
    """官方原题条目 → QAD2CandidateCase（零模型调用；question/answer 直通）。

    gold 文档 = 官方条目 converted_text（doc_id=native_id）：表格+段落整体保留，
    不裁剪不重排。chunk_link 提供时登记 native↔S1 chunk 关联，否则 missing。
    """
    questions = entry.official_entry.get("questions") or []
    if not questions:
        raise ValueError(f"{entry.native_id} 官方条目无 questions")
    if not 0 <= question_index < len(questions):
        raise ValueError(f"{entry.native_id} question_index 越界")
    q = questions[question_index]
    question = str(q["question"])
    if not 1 <= len(question) <= 8192:
        raise ValueError(f"{entry.native_id} question 长度越界（{len(question)}）")
    answer_texts = _answer_texts(q.get("answer"))
    difficulty, difficulty_basis = infer_difficulty(q.get("answer"))

    # 字面 span（保守口径）：仅**文本型**答案做词边界锚定；数值型一律不锚定
    # ——原题证据未携带题型标注，无法区分"单元格直取"与"算术计算"，且数值
    # 巧合命中真实存在（如 change=100 恰为 Net Income 单元格 "$ 100"）。
    # 数值答案的可靠锚定需上游补题型/单元格坐标后实现，不伪造。
    spans: list[GoldSpan] = []
    span_status = "computed_answer_no_literal_span"
    for at in answer_texts:
        if at and not _is_numeric(at) and _word_boundary_hit(entry.converted_text, at):
            spans.append(GoldSpan(doc_id=entry.native_id, span=at))
            span_status = "literal_span_linked"

    case = QAD2CandidateCase(
        case_id=case_id,
        dataset_id=QA_D2_DATASET_ID,
        question=question,
        paraphrases=[],  # 原题无改写，不臆造（trace 登记 pending）
        gold_doc_ids=[entry.native_id],
        gold_spans=spans,
        relevance_grades=[RelevanceGrade(doc_id=entry.native_id, grade=3)],
        ranking_annotations=None,
        scenario="cross_domain",  # S1 标签原值直通（≠域外成立，见 external_status）
        difficulty=difficulty,
        source="human",  # benchmark 人工标注原题（§3.2 枚举），非 synthetic
        evaluation_k=5,
        answer_points=answer_texts,
    )
    prov = dict(entry.provenance or {})
    trace = NativeConvertTrace(
        case_id=case_id,
        seed_id=entry.seed_id,
        native_id=entry.native_id,
        batch_id=batch_id,
        dataset_source_mark=QAD2_NATIVE_SOURCE_MARK,
        provenance_snapshot=[
            ProvenanceEntry(
                chunk_id=entry.native_id,
                doc_id=entry.native_id,
                kind=str(prov.get("kind") or "native"),
                license=str(prov.get("license") or "unknown"),
                classification="public",
                license_verified=bool(prov.get("license_verified")),
            )
        ],
        generated_at=generated_at or datetime.now(timezone.utc),
        native_chunk_link=chunk_link or "missing",
        paraphrases_status="pending_native_no_paraphrase",
        span_status=span_status,
        difficulty_basis=difficulty_basis,
        attempts=[
            {
                "attempt_no": 1,
                "outcome": "accepted",
                "note": "native question passthrough, model_calls=0",
            }
        ],
    )
    return case, trace


def build_qad2_prompt(doc_id: str, chunk_text: str) -> str:
    """渲染自出题模板并返回指纹（复用 prompts.fingerprint_prompt）。"""
    return QAD2_SELFGEN_PROMPT_TEMPLATE.format(doc_id=doc_id, chunk_text=chunk_text)


# ===== 窗口重叠渲染适配（需求 93150）：正式实现，替代 92317 的"仅登记缺口" =====

_PARA_OPEN = _re.compile(r"^\[PARAGRAPH order=(\d+)\]\n")
_PARA_CLOSE = "\n[/PARAGRAPH]"


def _split_marker(text: str) -> tuple[str | None, str]:
    """剥离段标记：返回 (paragraph_order 或 None, 正文)。表格块无标记。"""
    m = _PARA_OPEN.match(text)
    if not m:
        return None, text
    body = text[m.end() :]
    if body.endswith(_PARA_CLOSE):
        body = body[: -len(_PARA_CLOSE)]
    return m.group(1), body


def assemble_overlap_dedup(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """滑窗重叠去重渲染（需求 93150；零模型调用，不修改输入 chunk）。

    依据**可靠的窗口起止元数据**（doc_id + 段标记 order + token_start/token_end，
    切分口径=S1 whitespace.v1：正文的空白切分 token 数须等于 token_len）渲染：
    同文档同段落的首窗渲染全文，后窗仅渲染**新增 token**（上一窗 token_end 之后）。
    **禁止 LCS/字符串相似删除**——重叠区由 token 区间推导并逐 token 核对一致，
    元数据缺失或核对不符立即 ValueError（不猜测、不静默删文）。

    返回 {"text", "segments", "alias_map", "omitted_overlaps"}：
    - text：去重后拼接文本（段标记保留在段首窗；与原始拼接同序）；
    - segments：[{source_chunk, para_order, is_table, segment_local_range,
      covered_token_range, rendered_from}] 每段最终输入对应哪个原 chunk 及局部偏移；
    - alias_map：被省略的重叠区映射（后窗 token 区间 → 首窗出现位置）；
    - omitted_overlaps：[{chunk, para_order, token_range, aliased_to}]。
    表格块（无段标记）原样渲染；**没有可靠窗口信息的材料不自动套用**：
    同段后窗缺 token 起止即报错。
    """
    segments: list[dict[str, Any]] = []
    alias_map: list[dict[str, Any]] = []
    parts: list[str] = []
    # (doc_id, para_order) -> 已渲染到的最大 token_end
    rendered_end: dict[tuple[str, str], int] = {}
    rendered_chunk: dict[tuple[str, str], str] = {}
    prev_chunk_of: list[dict[str, Any]] = []
    for c in chunks:
        doc_id = c["doc_id"]
        cid = c.get("chunk_id", f"{doc_id}#?")
        order, body = _split_marker(c["text"])
        tokens = body.split()
        if order is None:  # 表格/无标记块：原样渲染（无滑窗重叠语义）
            start_at = sum(len(p) + 2 for p in parts)  # '\n\n' 分隔
            parts.append(c["text"])
            segments.append(
                {
                    "source_chunk": cid,
                    "para_order": None,
                    "is_table": True,
                    "segment_local_range": [start_at, start_at + len(c["text"])],
                    "covered_token_range": None,
                    "rendered_from": "verbatim",
                }
            )
            continue
        # 段落窗：切分口径核对（whitespace.v1：正文 token 数 == token_len）
        if len(tokens) != c["token_len"]:
            raise ValueError(
                f"{cid} 切分口径不一致：正文空白切分 {len(tokens)} tokens ≠ 元数据 token_len "
                f"{c['token_len']}（S1 whitespace.v1 口径下必须相等，拒绝猜测渲染）"
            )
        ts, te = c["token_start"], c["token_end"]
        if ts is None or te is None:
            raise ValueError(
                f"{cid} 缺可靠 token 起止元数据（token_start/token_end），拒绝猜测渲染"
            )
        if te - ts != len(tokens):
            raise ValueError(f"{cid} token 区间宽度 {te - ts} ≠ 正文 token 数 {len(tokens)}")
        key = (doc_id, order)
        if key not in rendered_end:
            # 首窗：全文渲染（含段标记行）
            start_at = sum(len(p) + 2 for p in parts)
            parts.append(c["text"])
            segments.append(
                {
                    "source_chunk": cid,
                    "para_order": order,
                    "is_table": False,
                    "segment_local_range": [start_at, start_at + len(c["text"])],
                    "covered_token_range": [ts, te],
                    "rendered_from": "full_window",
                }
            )
            rendered_end[key] = te
            rendered_chunk[key] = cid
        else:
            # 后窗：仅渲染新增 token（上一窗 token_end 之后）
            prev_end = rendered_end[key]
            if ts is None or te is None or prev_end is None:
                raise ValueError(f"{cid} 后窗缺可靠 token 起止元数据，拒绝猜测渲染")
            if te <= prev_end:
                # 完全被前窗覆盖：渲染为空，整段记为别名
                alias_map.append(
                    {
                        "chunk": cid,
                        "para_order": order,
                        "token_range": [ts, te],
                        "aliased_to": rendered_chunk[key],
                        "alias_kind": "full",
                    }
                )
                continue
            if ts > prev_end:
                raise ValueError(
                    f"{cid} 后窗 token_start={ts} > 前窗已渲染 end={prev_end}：窗口不连续"
                    "（疑似缺口），拒绝静默拼接"
                )
            # 重叠区 [ts, prev_end) 的 token 序列核对（首窗 [ts-prev_first, ...) vs 本窗开头）
            # 首窗起止未知绝对位置——改用本窗区间自核对：本窗 [ts, te) 与前窗覆盖
            # [ts, prev_end) 的 token 序列必须出现在首窗文本中（子串级核对，非删除手段）
            overlap_tokens = tokens[: prev_end - ts]
            overlap_str = " ".join(overlap_tokens)
            first_text = parts[
                [i for i, s in enumerate(segments) if s["source_chunk"] == rendered_chunk[key]][0]
            ]
            if overlap_str not in first_text:
                raise ValueError(
                    f"{cid} 重叠区 token 序列（{overlap_str[:48]}…）未在首窗 "
                    f"{rendered_chunk[key]} 原文中逐字核对一致——重叠内容不符，拒绝渲染"
                )
            new_tokens = tokens[prev_end - ts :]
            new_str = " ".join(new_tokens)
            if not new_str.strip():
                raise ValueError(f"{cid} 后窗新增部分为空且区间非空——核对不符")
            # 剥离段标记后的新增段以续接文本进入（不再重复标记行）
            start_at = sum(len(p) + 2 for p in parts)
            parts.append(new_str)
            segments.append(
                {
                    "source_chunk": cid,
                    "para_order": order,
                    "is_table": False,
                    "segment_local_range": [start_at, start_at + len(new_str)],
                    "covered_token_range": [prev_end, te],
                    "rendered_from": "tail_only_after_overlap",
                }
            )
            alias_map.append(
                {
                    "chunk": cid,
                    "para_order": order,
                    "token_range": [ts, prev_end],
                    "aliased_to": rendered_chunk[key],
                    "alias_kind": "overlap",
                }
            )
            rendered_end[key] = te
        prev_chunk_of.append({"chunk": cid, "para": order})
    return {
        "text": "\n\n".join(parts),
        "segments": segments,
        "alias_map": alias_map,
        "omitted_overlaps": alias_map,
    }


def locate_evidence_cross_window(span: str, assembled: dict[str, Any]) -> list[dict[str, Any]]:
    """跨窗证据按实际覆盖定位：返回 span 在去重文本中的全部出现（含经别名映射
    归并到首窗的后窗覆盖段）。span 未命中时返回空列表（不伪造）。"""
    text = assembled["text"]
    hits: list[dict[str, Any]] = []
    start = text.find(span)
    while start >= 0:
        seg = next(
            (
                s
                for s in assembled["segments"]
                if s["segment_local_range"][0] <= start < s["segment_local_range"][1]
            ),
            None,
        )
        hits.append(
            {
                "start": start,
                "end": start + len(span),
                "source_chunk": seg["source_chunk"] if seg else None,
                "rendered_from": seg["rendered_from"] if seg else "cross_segment",
            }
        )
        start = text.find(span, start + 1)
    return hits


def selfgen_one(
    *,
    doc_id: str,
    chunk_text: str,
    scenario: str,
    case_id: str,
    batch_id: str,
    provider: Any,
    model_name: str,
    budget_config: BudgetConfig | None,
    dedup_registry: dict[str, set[str]] | None = None,
    batch_seen: set[str] | None = None,
    seed_id: str | None = None,
) -> tuple[QAD2CandidateCase | None, dict[str, Any]]:
    """路径二单条：模板渲染→预算检查→Provider→解析→跨运行+批内去重→构造 Case。

    真实执行前置：当前草案模板需团队评审；本轮仅 FakeProvider
    离线验证（真实调用 0 次）。Provider 异常/解析失败/精确重复均如实返回
    outcome，不静默丢弃。批内查重复用 normalize_text 精确归一化口径
    （strip+空白折叠+casefold，语义近重复仍未实现）。
    """
    prompt = build_qad2_prompt(doc_id, chunk_text)
    decision = check_budget(prompt, budget_config, [])
    if not decision.passed:
        return None, {"outcome": "budget_rejected", "detail": budget_detail_message(decision)}

    raw = provider.complete(prompt, model=model_name, temperature=0.0, seed=20261109)
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, {"outcome": "parse_failed", "detail": str(exc), "provider_call": 1}
    if obj.get("status") != "generated":
        return None, {"outcome": "provider_refused", "detail": str(obj)[:200], "provider_call": 1}

    question = str(obj.get("question", ""))
    paraphrases = [str(p) for p in obj.get("paraphrases", [])]
    span_text = str(obj.get("gold_span", ""))
    answer_points = [str(p) for p in obj.get("answer_points", [])]
    if dedup_registry is not None:
        hit = check_cross_run_duplicate(question, paraphrases, dedup_registry)
        if hit is not None:
            return None, {"outcome": "exact_duplicate", "detail": hit, "provider_call": 1}
    if batch_seen is not None:
        keys = {normalize_text(t) for t in [question, *paraphrases]}
        if keys & batch_seen:
            return None, {
                "outcome": "exact_duplicate_intra_batch",
                "detail": "题面命中本批已生成候选（精确归一化口径）",
                "provider_call": 1,
            }
    if not question.strip() or not span_text.strip() or span_text not in chunk_text:
        return None, {
            "outcome": "invalid_payload",
            "detail": "question empty or gold_span not literal in chunk",
            "provider_call": 1,
        }
    try:
        check_d2_claims(question, answer_points)
    except ValueError as exc:
        return None, {"outcome": "invalid_payload", "detail": str(exc), "provider_call": 1}
    if batch_seen is not None:
        batch_seen.update(normalize_text(t) for t in [question, *paraphrases])

    case = QAD2CandidateCase(
        case_id=case_id,
        dataset_id=QA_D2_DATASET_ID,
        question=question,
        paraphrases=paraphrases,
        gold_doc_ids=[doc_id],
        gold_spans=[GoldSpan(doc_id=doc_id, span=span_text)],
        relevance_grades=[RelevanceGrade(doc_id=doc_id, grade=3)],
        scenario=scenario,
        difficulty=obj.get("difficulty")
        if obj.get("difficulty") in ("easy", "medium", "hard")
        else "medium",
        source="synthetic",
        evaluation_k=5,
        answer_points=answer_points,
    )
    return case, {
        "outcome": "accepted",
        "provider_call": 1,
        "prompt_fingerprint": fingerprint_prompt(prompt),
        "template_id": QAD2_TEMPLATE_ID,
        "template_version": QAD2_TEMPLATE_VERSION,
        "external_status": ExternalStatus.PENDING_VERIFICATION.value,
    }


def new_qad2_allocator(existing_dirs: list[Path], data_root: Path) -> CaseIdAllocator:
    """复用编号机制：扫描既有 QAD2- 编号，max+1 只递增（与 QAD1 键空间隔离）。"""
    from openkb_eval.datasets.builder.s2_generate.generate import scan_allocated_case_ids

    allocated = scan_allocated_case_ids(data_root)  # {case_id: {paths}}
    existing = [cid for cid in allocated if cid.startswith("QAD2-")] + [
        cid for d in existing_dirs for cid in _scan_dir(d)
    ]
    return CaseIdAllocator.from_existing_ids(existing, dataset_id=QA_D2_DATASET_ID)


def _scan_dir(directory: Path) -> list[str]:
    out: list[str] = []
    p = Path(directory) / "candidates.jsonl"
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            case = json.loads(line).get("case") or {}
            cid = case.get("case_id")
        except json.JSONDecodeError:
            continue
        if isinstance(cid, str) and cid.startswith("QAD2-"):
            out.append(cid)
    return out


def write_handover(out_dir: Path, records: list[dict[str, Any]], summary: dict[str, Any]) -> Path:
    """交接写盘：candidates.jsonl（case+trace 包装，复用现有交接格式）。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "candidates.jsonl", "w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    with open(out / "summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return out / "candidates.jsonl"
