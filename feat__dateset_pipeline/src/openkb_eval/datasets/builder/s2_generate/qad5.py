"""QA-D5 端到端问答离线最小原型（需求 91899）：零真实模型调用。

**D5 规范定位（docs/OpenKB-Eval评测集与金标准规范.md §3.3）与检索类的区别**：
- 检索类（QA-D1/D2/D3）判分是 gold_doc_ids 命中（recall@k），字段核心为
  gold_doc_ids/relevance_grades/evaluation_k；
- QA-D5 判分对象是 query 探针返回的 **answer 文本**（faithfulness / answer
  correctness / answer relevancy），Case Schema 核心为 **gold_answer +
  key_facts 要点分解 + required_citations**；无 gold_doc_ids /
  relevance_grades / evaluation_k。因此**不得把 D1 候选改 dataset_id 冒充
  D5**——本模块按 §3.3 独立建模。
- 判分口径（§3.3 首段）：key_facts 是 answer correctness 主要依据，
  不是 faithfulness 充分依据；faithfulness 依赖实际上下文快照
  （协议未定义，见 OPEN_QUESTIONS，本轮不实现）。

**本轮实现范围（离线最小原型）**：
- 3 条样例取自已有合成资料（B-2026-11-02 授权快照语料），覆盖：多要点 /
  条件与时间 / 数量下限；保留原文快照（sha256 核对）、问题、答案草案与
  **可独立核验的 key_facts**（每条附 doc_id + 逐字命中原文的
  evidence_span，存 metadata.key_fact_evidence，不冒充契约字段）；
- 人工编写（authored_by=human）+ 测试用途（is_test_output=true）标注；
- 每题三种回答草案（complete / missing_key_fact / unsupported_fact），
  **预期标签一律 pending_review**（构造意图登记，不自动视为金标准，
  判分映射规则未定义，见 OPEN_QUESTIONS）；
- 自动检查只做**结构层**：span 逐字命中、关键值弱核（数字/单位级）、
  无依据句不在原文——要点语义充分性留人工/S3。

**规范未明确项（OPEN_QUESTIONS，只列不擅定；91901 口径修订）**：
1. required_citations.fact 与 key_facts 的对应粒度（规范示例 1:1 与合并
   两种形态并存）——本轮 **1:1 为原型实现选择，不宣称规范强制**。
2. key_facts 拆分粒度标准（多细算"独立事实点"）未量化。
3. 三种草案的预期标签与判分结果的映射规则未定义（一律 pending_review）。
4. faithfulness 所需"实际上下文快照"的获取协议（白盒 trace 形态）未定义。
5. gold_answer 审核流程：**按李悦最新流程登记人工待核实，双人观测独立
   记账**（91901 撤回"必须双标 + κ 门"预设——该表述系套用 S4 通用门槛，
   不是李悦流程口径）。
6. 判分阈值与生产评分器本轮不实现（原型仅交付材料与结构层检查）。

**unsupported_fact 口径（91901）**：仅登记为**待审负例**。自动检查中
"无依据句不在原文"仅是**反例失效防护**（若该句字面存在于原文，则负例
构造失败）；**字面不在原文不构成语义无依据的证明**——语义判定留人工
审核。每条草案在 note 登记"改动了哪个事实、依据是什么"。

复用：CaseIdAllocator（QAD5 前缀）、scan_qad3_allocated_ids（失败编号
登记机制，逻辑通用）、new_run_id、write_case、qad3._key_facts（关键值弱核）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

QAD5_DATASET_ID = "QA-D5"
QAD5_PIPELINE_VERSION = "s2-qad5/0.1.0-offline-proto"
QAD5_CASE_ID_PATTERN = r"^QAD5-\d{4}$"

COVERAGE_TAGS = {
    "multi_points": "多要点",
    "condition_time": "条件与时间",
    "quantity_floor": "数量下限",
}
ANSWER_VARIANTS = ("complete", "missing_key_fact", "unsupported_fact")

OPEN_QUESTIONS = [
    "required_citations.fact 与 key_facts 对应粒度：1:1 为原型实现选择，不宣称规范强制（规范示例 1:1 与合并并存）",
    "key_facts 拆分粒度标准（独立事实点的量化口径）未明确",
    "三种回答草案的预期标签与判分结果映射规则未定义（一律 pending_review，不自动视为金标准）",
    "faithfulness 所需实际上下文快照的获取协议（白盒 trace 形态）未定义，本轮不实现",
    'gold_answer 审核流程按李悦最新流程登记：人工待核实，双人观测独立记账（撤回"必须双标+κ门"预设）',
    "判分阈值与生产评分器本轮不实现（原型仅交付材料与结构层检查）",
]


class D5SampleMaterial(BaseModel):
    """D5 样例材料：原文快照 + 问题 + 答案草案 + 可核验 key_facts（人工编写）。"""

    model_config = ConfigDict(extra="forbid")

    sample_id: str = Field(min_length=1)
    coverage: str  # COVERAGE_TAGS 之一
    question: str = Field(min_length=1)
    paraphrases: list[str] = Field(min_length=2, max_length=3)
    source_batch: str = Field(min_length=1)  # 语料来源批次（只读引用）
    source_doc_id: str = Field(min_length=1)
    source_doc_text: str = Field(min_length=1)  # 原文快照（不改历史数据）
    source_doc_text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    gold_answer_draft: str = Field(min_length=1)  # 人工编写草案（未双标）
    key_facts: list[dict[str, str]]  # [{fact, evidence_span}]（evidence_span 逐字∈原文）
    answer_drafts: list[dict[str, Any]]  # [{variant, text, missing_fact_index?, missing_key_facts?,
    #   ungrounded_fact?, atomic_assessments?, note}]
    scope_notes: list[str] = Field(
        default_factory=list
    )  # 91901：适用条件/司龄基准等问题范围与边界登记
    revision_of: dict[str, Any] | None = None  # 91915：版本链（{version, base_file, base_commit}）
    paraphrase_coverage: list[dict[str, Any]] = Field(default_factory=list)
    # 91915：每条改写与主问题的覆盖范围对照（人工标注，不因关键词相同认定等价）
    # [{paraphrase_index, covers_key_facts: [idx...], coverage_note}]
    authored_by: str = "human"
    is_test_output: bool = True

    @field_validator("coverage")
    @classmethod
    def _check_coverage(cls, v: str) -> str:
        if v not in COVERAGE_TAGS:
            raise ValueError(f"coverage 须为 {sorted(COVERAGE_TAGS)} 之一，得到 {v}")
        return v


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _key_values(span: str) -> list[str]:
    """关键值弱核（结构层）：复用 qad3._key_facts 提取数字/中文数词+单位。"""
    from openkb_eval.datasets.builder.s2_generate.qad3 import _key_facts

    return _key_facts(span)


def validate_d5_sample(mat: D5SampleMaterial) -> list[str]:
    """样例自动检查（结构层）：返回问题清单，空即通过。

    ① 原文快照 sha256 与文本一致（防快照被改）；
    ② 每条 key_fact.evidence_span 逐字∈原文快照（可独立核验）；
    ③ complete 草案：每条 key_fact 的关键值（数字/单位弱核）出现；
    ④ missing_key_fact 草案：登记缺失的那条关键值不在，其余条在；
    ⑤ unsupported_fact 草案：无依据句不在原文中（且关键值覆盖仍在）；
    ⑥ 草案恰好三种 variant，expected 一律 pending_review（构造意图，非金标准）。
    """
    issues: list[str] = []
    if _sha256(mat.source_doc_text) != mat.source_doc_text_sha256:
        issues.append(f"[{mat.sample_id}] 原文快照 sha256 与文本不一致")
    text = mat.source_doc_text
    facts = []
    for i, kf in enumerate(mat.key_facts):
        span = kf.get("evidence_span", "")
        if span not in text:
            issues.append(f"[{mat.sample_id}] key_fact[{i}] evidence_span 不在原文快照内")
        facts.append(kf["fact"])
    if not facts:
        issues.append(f"[{mat.sample_id}] key_facts 为空")
    by_variant = {d.get("variant"): d for d in mat.answer_drafts}
    if set(by_variant) != set(ANSWER_VARIANTS):
        issues.append(f"[{mat.sample_id}] 草案 variant 须恰好为 {ANSWER_VARIANTS}")
        return issues
    # ③ complete：全部关键值覆盖（弱核）
    complete_text = by_variant["complete"]["text"]
    for kf in mat.key_facts:
        vals = _key_values(kf["fact"]) or _key_values(kf.get("evidence_span", ""))
        missing_vals = [v for v in vals if v not in complete_text.replace(" ", "")]
        if missing_vals:
            issues.append(
                f"[{mat.sample_id}] complete 草案未覆盖要点「{kf['fact'][:20]}…」关键值 {missing_vals}"
            )
    # ④ missing：登记缺失条的 key_fact 关键值不在草案，其余条在
    miss = by_variant["missing_key_fact"]
    miss_idx = miss.get("missing_fact_index")
    if not isinstance(miss_idx, int) or not 0 <= miss_idx < len(mat.key_facts):
        issues.append(f"[{mat.sample_id}] missing_key_fact 草案缺有效的 missing_fact_index")
    else:
        target = mat.key_facts[miss_idx]
        vals = _key_values(target["fact"]) or _key_values(target.get("evidence_span", ""))
        flat = miss["text"].replace(" ", "")
        if any(v in flat for v in vals):
            issues.append(
                f"[{mat.sample_id}] missing 草案仍含应缺失要点「{target['fact'][:20]}…」关键值"
            )
        for j, kf in enumerate(mat.key_facts):
            if j == miss_idx:
                continue
            vals_j = _key_values(kf["fact"]) or _key_values(kf.get("evidence_span", ""))
            if any(v not in flat for v in vals_j):
                issues.append(f"[{mat.sample_id}] missing 草案意外丢失未登记要点[{j}]")
    # ⑤ unsupported：无依据句不在原文——仅为反例失效防护（若字面存在则负例不成立）；
    #    **字面不在原文不构成语义无依据的证明**（91901），unsupported 一律登记为待审负例，
    #    每条草案 note 须写明改动了哪个事实、依据是什么。
    unsup = by_variant["unsupported_fact"]
    ungrounded = unsup.get("ungrounded_fact", "")
    if not ungrounded:
        issues.append(f"[{mat.sample_id}] unsupported 草案缺 ungrounded_fact 登记句")
    elif ungrounded in text:
        issues.append(f"[{mat.sample_id}] 无依据句实际存在于原文（不再是 unsupported）")
    # ⑥ 预期标签一律 pending_review（不自动视为金标准）；草案改动登记（91901）；
    #    91915：新增事实须原子化（supported/contradicted/insufficient_evidence 三态逐条判定，
    #    不以单一 unsupported_fact 字段掩盖差异）；遗漏版本登记缺失 key_facts（覆盖度口径，
    #    不直接标忠实性失败）。**版本感知**：原子化/missing_key_facts/覆盖对照仅对带
    #    revision_of 的修订版（v2+）强制——旧版材料（samples.jsonl@21d1aa0）保留原样，
    #    按审核报告以 v2 落地新口径，不回溯改写旧版。
    is_revised = mat.revision_of is not None
    for d in mat.answer_drafts:
        if d.get("expected_label") != "pending_review":
            issues.append(
                f"[{mat.sample_id}] 草案 {d.get('variant')} expected_label 须为 pending_review"
            )
        note = d.get("note", "")
        if d.get("variant") in ("missing_key_fact", "unsupported_fact") and (
            "改动事实" not in note or "依据" not in note
        ):
            issues.append(
                f"[{mat.sample_id}] 草案 {d.get('variant')} note 须登记改动事实与依据（91901）"
            )
        if not is_revised:
            continue
        if d.get("variant") == "unsupported_fact":
            atoms = d.get("atomic_assessments")
            if not atoms:
                issues.append(
                    f"[{mat.sample_id}] unsupported 草案缺 atomic_assessments 原子化判定（91915）"
                )
            else:
                for i, a in enumerate(atoms):
                    if a.get("relation") not in (
                        "supported",
                        "contradicted",
                        "insufficient_evidence",
                    ):
                        issues.append(
                            f"[{mat.sample_id}] 原子[{i}] relation 须为三态枚举，得到 {a.get('relation')}"
                        )
                    if not a.get("statement") or not a.get("basis"):
                        issues.append(f"[{mat.sample_id}] 原子[{i}] 缺 statement/basis")
        if d.get("variant") == "missing_key_fact":
            missing_facts = d.get("missing_key_facts")
            if not isinstance(missing_facts, list) or not missing_facts:
                issues.append(
                    f"[{mat.sample_id}] missing 草案须登记 missing_key_facts（覆盖度口径，91915）"
                )
            else:
                idx = d.get("missing_fact_index")
                if (
                    isinstance(idx, int)
                    and 0 <= idx < len(mat.key_facts)
                    and mat.key_facts[idx]["fact"] not in missing_facts
                ):
                    issues.append(
                        f"[{mat.sample_id}] missing_key_facts 与 missing_fact_index 不一致"
                    )
            if "忠实性失败" in note or "faithfulness_fail" in note:
                issues.append(
                    f"[{mat.sample_id}] 遗漏版本不得直接标忠实性失败（覆盖度口径，91915）"
                )
    # ⑦ 改写覆盖对照（91915，修订版强制）：登记在位且索引合法（人工标注语义对照，非关键词等价）
    if is_revised and not mat.paraphrase_coverage:
        issues.append(
            f"[{mat.sample_id}] 修订版须登记 paraphrase_coverage（每条改写的覆盖范围对照，91915）"
        )
    for pc in mat.paraphrase_coverage:
        if not isinstance(pc.get("paraphrase_index"), int) or not 0 <= pc["paraphrase_index"] < len(
            mat.paraphrases
        ):
            issues.append(f"[{mat.sample_id}] paraphrase_coverage 索引非法：{pc}")
        if not pc.get("coverage_note"):
            issues.append(
                f"[{mat.sample_id}] paraphrase_coverage 缺 coverage_note（不得仅以关键词相同认定等价）"
            )
    return issues


class D5Case(BaseModel):
    """QA-D5 候选题（规范 §3.3 Case Schema；人工编写草案，测试用途）。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(pattern=QAD5_CASE_ID_PATTERN)
    dataset_id: str = "QA-D5"
    question: str = Field(min_length=1)
    paraphrases: list[str] = Field(min_length=2, max_length=3)
    gold_answer: str = Field(min_length=1)
    key_facts: list[str] = Field(min_length=1)
    required_citations: list[dict[str, str]] = Field(min_length=1)
    source: str = "synthetic"
    metadata: dict[str, Any] = Field(default_factory=dict)


def build_qad5_allocator(data_root: Path) -> Any:
    """QAD5 编号：复用 91858 失败编号登记机制（逻辑通用），max+1 只递增。"""
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids

    allocated = scan_qad3_allocated_ids(Path(data_root))
    existing = [cid for cid in allocated if cid.startswith("QAD5-")]
    return CaseIdAllocator.from_existing_ids(existing, dataset_id=QAD5_DATASET_ID)


def run_qad5_offline(
    *,
    materials: list[D5SampleMaterial],
    out_dir: Path,
    data_root: Path,
    batch_id: str,
) -> dict[str, Any]:
    """D5 离线统一入口：自动检查 → 编号 → 候选组装 → 写盘 → 指纹自检。"""
    out_dir = Path(out_dir)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(f"输出目录非空（避免覆盖）：{out_dir}")
    all_issues: list[str] = []
    for mat in materials:
        all_issues.extend(validate_d5_sample(mat))
    if all_issues:
        raise ValueError("样例自动检查未通过（拒绝写盘）：" + " | ".join(all_issues)[:500])
    # 覆盖形态齐备（多要点/条件时间/数量下限 各一）
    tags = {m.coverage for m in materials}
    if tags != set(COVERAGE_TAGS):
        raise ValueError(f"3 条样例须覆盖 {sorted(COVERAGE_TAGS)}，得到 {sorted(tags)}")

    from openkb_eval.datasets.builder.s2_generate.generate import new_run_id
    from openkb_eval.datasets.builder.s2_generate.qad3 import write_case

    allocator = build_qad5_allocator(data_root)
    run_id = new_run_id()
    records, outcomes = [], []
    for mat in materials:
        case_id = allocator.next_id()
        case = D5Case(
            case_id=case_id,
            question=mat.question,
            paraphrases=mat.paraphrases,
            gold_answer=mat.gold_answer_draft,
            key_facts=[kf["fact"] for kf in mat.key_facts],
            required_citations=[
                {"doc_id": mat.source_doc_id, "fact": kf["fact"]} for kf in mat.key_facts
            ],  # 1:1（粒度待确认，见 OPEN_QUESTIONS）
            source="synthetic",
            metadata={
                "is_test_output": True,
                "authored_by": "human",
                "gold_answer_status": "human_draft_pending_verification",
                "annotation_flow": "per_liyue_latest_process: manual_pending_verification,"
                " dual_observation_independently_recorded",
                "coverage_tag": COVERAGE_TAGS[mat.coverage],
                "semantic_check": "left_to_S3",
                "scope_notes": list(mat.scope_notes),  # 91901：适用条件/基准边界登记
                "key_fact_evidence": [  # 可独立核验（不冒充契约字段）
                    {
                        "fact": kf["fact"],
                        "doc_id": mat.source_doc_id,
                        "evidence_span": kf["evidence_span"],
                    }
                    for kf in mat.key_facts
                ],
                "source_batch": mat.source_batch,
                "source_doc_text_sha256": mat.source_doc_text_sha256,
                "answer_drafts": [  # 三草案：预期标签待审非金标准；negative 例仅登记待审（字面不在原文≠语义无依据）
                    {
                        "variant": d["variant"],
                        "text": d["text"],
                        "expected_label": d.get("expected_label", "pending_review"),
                        **(
                            {"missing_fact_index": d["missing_fact_index"]}
                            if d.get("missing_fact_index") is not None
                            else {}
                        ),
                        **(
                            {"ungrounded_fact": d["ungrounded_fact"]}
                            if d.get("ungrounded_fact")
                            else {}
                        ),
                        "note": d.get("note", ""),
                    }
                    for d in mat.answer_drafts
                ],
            },
        )
        records.append(
            {
                "case": case.model_dump(mode="json"),
                "trace": {
                    "case_id": case_id,
                    "dataset_id": QAD5_DATASET_ID,
                    "batch_id": batch_id,
                    "run_id": run_id,
                    "sample_id": mat.sample_id,
                    "build_method": "s2_offline_human_authored_proto",
                    "dataset_source_mark": "SELF_GEN",
                    "model_calls": 0,  # 零模型调用（人工编写）
                    "pipeline_version": QAD5_PIPELINE_VERSION,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "is_test_output": True,
                    "semantic_check": "left_to_S3",
                    "attempts": [
                        {
                            "attempt_no": 1,
                            "outcome": "constructed",
                            "checks": "structure_only_key_value_weak_check",
                        }
                    ],
                },
            }
        )
        outcomes.append(
            {
                "sample_id": mat.sample_id,
                "case_id": case_id,
                "coverage": COVERAGE_TAGS[mat.coverage],
                "outcome": "constructed",
            }
        )
    candidates_text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    summary: dict[str, Any] = {
        "pipeline_version": QAD5_PIPELINE_VERSION,
        "batch_id": batch_id,
        "run_id": run_id,
        "dataset_id": QAD5_DATASET_ID,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "model_calls": 0,
        "http_requests_used": 0,
        "counts": {"samples": len(materials), "candidates": len(records)},
        "outcomes": outcomes,
        "coverage_tags": sorted(COVERAGE_TAGS.values()),
        "answer_draft_expected_labels": "pending_review（构造意图登记；判分映射规则未定义，不自动视为金标准；"
        "unsupported 仅登记为待审负例——字面不在原文不构成语义无依据的证明）",
        "open_questions": OPEN_QUESTIONS,
        "citations_mapping_note": "required_citations 与 key_facts 的 1:1 关系为原型实现选择，不宣称规范强制",
        "scoring_note": "判分阈值与生产评分器本轮不实现",
        "delivery_digests": {"candidates.jsonl": _sha256(candidates_text)},
        "is_test_output": True,
        "semantic_disclaimer": "自动检查仅结构层（span 逐字命中/关键值弱核/反例失效防护）；"
        "要点拆分充分性、草案语义判定与不可依据性留人工审核（李悦流程：人工待核实，"
        "双人观测独立记账）",
    }
    # 93035：摘要以最终落盘字节复算（write_case 已显式 newline="\n"，任意平台 LF）
    write_case(out_dir, records, summary)
    final_digest = _sha256((Path(out_dir) / "candidates.jsonl").read_bytes().decode("utf-8"))
    summary["delivery_digests"]["candidates.jsonl"] = final_digest
    with open(Path(out_dir) / "summary.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
        f.write("\n")
    actual = _sha256((Path(out_dir) / "candidates.jsonl").read_bytes().decode("utf-8"))
    if actual != summary["delivery_digests"]["candidates.jsonl"]:
        raise RuntimeError(f"交付指纹自检失败：{actual}")
    return summary


def load_samples(path: Path) -> list[D5SampleMaterial]:
    mats = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            mats.append(D5SampleMaterial.model_validate(json.loads(line)))
    return mats


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="QA-D5 端到端问答离线原型（人工编写样例+三草案；零模型调用）"
    )
    parser.add_argument("--samples", required=True, help="samples.jsonl（3 条样例材料）")
    parser.add_argument("--out-dir", required=True, help="独立输出目录（非空即拒绝）")
    parser.add_argument("--data-root", required=True, help="编号扫描根（须存在）")
    parser.add_argument("--batch-id", required=True)
    args = parser.parse_args(argv)
    if not Path(args.data_root).is_dir():
        print(f"拒绝运行：编号扫描根不存在：{args.data_root}")
        return 2
    try:
        summary = run_qad5_offline(
            materials=load_samples(args.samples),
            out_dir=Path(args.out_dir),
            data_root=Path(args.data_root),
            batch_id=args.batch_id,
        )
    except ValueError as exc:
        print(f"拒绝运行：{exc}")
        return 2
    print(
        f"完成：samples={summary['counts']['samples']} run_id={summary['run_id']} "
        f"batch_id={summary['batch_id']} 模型调用=0"
    )
    for o in summary["outcomes"]:
        print(f"  {o['sample_id']} -> {o['case_id']} [{o['coverage']}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
