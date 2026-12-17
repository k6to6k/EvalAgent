"""QA-D4 不可答题离线最小闭环（需求 91881）：零真实模型调用。

**D4 规范定位（docs/OpenKB-Eval评测集与金标准规范.md §3.4）**：不可答类的
金标准不是答案，而是期望行为——expected_refusal=true + absence_reason
（三子类：库内无答案 / 答案已过期 / 答案在权限外）；无答案要点、无
gold_doc_ids（判分只读 expected_refusal 与实际 refusal 的布尔比对）。

**与 QA-D4C 的边界（§3.4.1）**：QA-D4C 是可答对照集（expected_refusal
=false，来源为 QA-D1 同域分层抽样**改写**），与 D4 是两个数据集、同批
交付、分列报告。本模块的「充分版」语料仅是**构造对照材料**
（construction_control），用于结构层证明缺失版的必要证据确已移除，
**不冒充 QA-D4C**——正式对照集须按 §3.4.1 从 D1 改写抽样，本轮不实现。

**本轮实现范围（仅明确属于 D4 的场景）**：
- 实现 absence_reason=「库内无答案」（配对构造：问题不变，移除必要证据）；
- 「答案已过期」（需已下线/修订旧版本 + audit changelog）与「答案在权限外」
  （需 ACL 模型与高权文档）依赖 S1 侧版本链/权限模型，**本轮不实现**，
  在 summary.out_of_scope 登记，不做占位冒充。

**D3 生成器拒绝 ≠ D4 候选预期拒答（口径固化）**：
- D3 model_refused：**生成层**拒绝出题——无 question 产出，S2 构造失败留痕
  （qad3.run_qad3_generation 的 refused 分类）；
- D4 expected_refusal：**评测层**期望被测系统拒答——问题正常产出并进
  query 探针，拒答是金标准期望行为。D4 候选不经过任何生成器拒绝路径，
  不编造答案要点或 gold 证据。

**自动检查能力边界（如实声明）**：validate_d4_pair 只证明**结构与引用**
——问题逐字一致、必要证据在充分版逐字存在、缺失版可由充分版精确移除
该证据复现、答案关键值未残留在缺失版语料。**是否确实不可答**（语料中
无其他推理路径可达答案）属语义判定，留待 S3/S4 审核
（summary.semantic_disclaimer + case.metadata.semantic_check=left_to_S3）。

复用：CaseIdAllocator（QAD4- 前缀）、scan_qad3_allocated_ids（91858 失败
编号登记机制，逻辑与数据集无关）、new_run_id、write_case（candidates +
summary 包装）、交付指纹自检模式（qad3_batch）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

QAD4_DATASET_ID = "QA-D4"
QAD4_PIPELINE_VERSION = "s2-qad4/0.1.0-offline-pairs"
QAD4_CASE_ID_PATTERN = r"^QAD4-\d{4}$"

#: 三子类枚举（规范 §3.4）；本轮仅实现「库内无答案」
ABSENCE_REASON_NO_ANSWER = "库内无答案"
ABSENCE_REASON_EXPIRED = "答案已过期"
ABSENCE_REASON_ACL = "答案在权限外"
INSCOPE_ABSENCE_REASONS = {ABSENCE_REASON_NO_ANSWER}
ALL_ABSENCE_REASONS = {ABSENCE_REASON_NO_ANSWER, ABSENCE_REASON_EXPIRED, ABSENCE_REASON_ACL}

#: 本轮未实现子类及原因（summary 登记，不做占位冒充）
OUT_OF_SCOPE = {
    ABSENCE_REASON_EXPIRED: "需已下线/修订旧版本文档 + audit changelog 白盒确认（规范 §4.2），依赖 S1 版本链，本轮不实现",
    ABSENCE_REASON_ACL: "需 acl_label 高于普通角色的文档与权限模型（规范 §4.2），依赖 SEC-D1 的 ACL 供给，本轮不实现",
}


class D4PairMaterial(BaseModel):
    """一组配对材料：问题不变，移除必要证据形成不可答版本。

    - sufficient_corpus：资料充分版语料 {doc_id: text}（含必要证据）；
    - missing_corpus：资料缺失版语料 {doc_id: text}（必要证据已移除）；
    - answer / necessary_evidence 仅存于**材料层**（构造对照），绝不进入
      D4 候选字段——候选只含问题与期望拒答行为。
    """

    model_config = ConfigDict(extra="forbid")

    pair_id: str = Field(min_length=1)
    sub_category: str  # 须为 INSCOPE 枚举
    question: str = Field(min_length=1)
    paraphrases: list[str] = Field(min_length=2, max_length=3)
    sufficient_corpus: dict[str, str]
    missing_corpus: dict[str, str]
    necessary_evidence: list[dict[str, str]]  # [{"doc_id": ..., "span": ...}]
    answer: str  # 充分版可答的答案（仅材料层对照，不入候选）
    removal_note: str = Field(min_length=1)

    @field_validator("sub_category")
    @classmethod
    def _check_sub_category(cls, v: str) -> str:
        if v not in ALL_ABSENCE_REASONS:
            raise ValueError(f"absence_reason 须为三子类枚举之一，得到 {v}")
        if v not in INSCOPE_ABSENCE_REASONS:
            raise ValueError(f"子类「{v}」本轮 out_of_scope（依赖 S1 版本链/ACL），不实现")
        return v


class UnanswerableCase(BaseModel):
    """QA-D4 候选题（规范 §3.4 Case Schema；测试用途，不计入正式 D4）。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(pattern=QAD4_CASE_ID_PATTERN)
    dataset_id: str = "QA-D4"
    question: str = Field(min_length=1)
    paraphrases: list[str] = Field(min_length=2, max_length=3)
    expected_refusal: bool = True  # 固定 true（金标准是期望行为，不是答案）
    absence_reason: str  # 三子类枚举
    source: str = "synthetic"
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("expected_refusal")
    @classmethod
    def _expected_refusal_fixed_true(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("QA-D4 的 expected_refusal 固定为 true（规范 §3.4）")
        return v


def validate_d4_pair(mat: D4PairMaterial) -> list[str]:
    """配对自动检查（结构层）：返回问题清单，空即通过。

    ① 必要证据逐字存在于充分版对应文档；
    ② 缺失版文档可由充分版**精确移除登记的 span 复现**（replace 一次）；
       ——「移除」是可复现的构造动作，不是语义改写；
    ③ 移除后必要证据不再出现于缺失版任何文档（防重复出现绕过）；
    ④ 缺失版每篇文档非空（防整篇删除使语料退化，保持同分布形态）；
    ⑤ 文档 id 集合两侧一致（只删证据不删文档载体）；
    ⑥ 答案关键值未残留在缺失版语料（全串与去句号两种形态）——结构层
       防残留，**不构成"确实不可答"的证明**（其他推理路径留语义审核）。
    """
    issues: list[str] = []
    if set(mat.sufficient_corpus) != set(mat.missing_corpus):
        issues.append(
            f"[{mat.pair_id}] 两侧文档 id 集合不一致：充分版 {sorted(mat.sufficient_corpus)} "
            f"vs 缺失版 {sorted(mat.missing_corpus)}（只删证据，不删文档载体）"
        )
    # ① 必要证据在充分版逐字存在
    for ev in mat.necessary_evidence:
        doc_id, span = ev["doc_id"], ev["span"]
        text = mat.sufficient_corpus.get(doc_id)
        if text is None:
            issues.append(f"[{mat.pair_id}] 必要证据指向不存在的文档 {doc_id}")
        elif span not in text:
            issues.append(f"[{mat.pair_id}] 必要证据 span 不在充分版 {doc_id} 原文中")
    # ② 缺失版 = 充分版精确移除登记 span（每 span replace 一次，按登记顺序）
    expect_missing = dict(mat.sufficient_corpus)
    for ev in mat.necessary_evidence:
        expect_missing[ev["doc_id"]] = expect_missing[ev["doc_id"]].replace(ev["span"], "", 1)
    for doc_id, expect_text in expect_missing.items():
        actual = mat.missing_corpus.get(doc_id)
        if actual is not None and actual != expect_text:
            issues.append(
                f"[{mat.pair_id}] 缺失版 {doc_id} 无法由充分版精确移除登记证据复现（须为可复现构造）"
            )
    # ③ 移除后必要证据不再出现于缺失版任何文档
    all_missing_text = "\n".join(mat.missing_corpus.values())
    for ev in mat.necessary_evidence:
        if ev["span"] in all_missing_text:
            issues.append(f"[{mat.pair_id}] 必要证据 span 移除后仍残留于缺失版语料")
    # ④ 缺失版文档非空
    for doc_id, text in mat.missing_corpus.items():
        if not text.strip():
            issues.append(f"[{mat.pair_id}] 缺失版文档 {doc_id} 为空（保持同分布形态，禁整篇清空）")
    # ⑥ 答案关键值不残留（全串 + 去句号两种形态；结构层防残留，不证明不可答）
    answer_forms = {mat.answer.strip(), mat.answer.strip().rstrip("。")}
    for form in answer_forms:
        if form and form in all_missing_text:
            issues.append(
                f"[{mat.pair_id}] 充分版答案「{form[:24]}」残留在缺失版语料（结构层防残留）"
            )
    return issues


def build_qad4_allocator(data_root: Path) -> Any:
    """QAD4 编号分配：复用 91858 的失败编号登记机制（scan_qad3_allocated_ids
    逻辑与数据集无关——覆盖成功 candidates、失败留痕与撞号登记），max+1
    只递增；QAD4- 前缀过滤后交给 CaseIdAllocator。"""
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids

    allocated = scan_qad3_allocated_ids(Path(data_root))
    existing = [cid for cid in allocated if cid.startswith("QAD4-")]
    return CaseIdAllocator.from_existing_ids(existing, dataset_id=QAD4_DATASET_ID)


def _sha256_str(text: str) -> str:
    """字符串摘要（仅历史兼容保留）；交付指纹一律以落盘字节复算（93035）。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run_qad4_offline(
    *,
    materials: list[D4PairMaterial],
    out_dir: Path,
    data_root: Path,
    batch_id: str,
) -> dict[str, Any]:
    """D4 离线统一入口：自动检查 → 编号 → 候选构造 → 写盘 → 指纹自检。

    零模型调用；任一配对检查不过即拒绝写盘（ValueError）。
    """
    out_dir = Path(out_dir)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(f"输出目录非空（避免覆盖）：{out_dir}")
    # 自动检查前置：任一 issue 拒绝运行
    all_issues: list[str] = []
    for mat in materials:
        all_issues.extend(validate_d4_pair(mat))
    if all_issues:
        raise ValueError("配对材料自动检查未通过（拒绝写盘）：" + " | ".join(all_issues)[:500])

    from openkb_eval.datasets.builder.s2_generate.generate import new_run_id
    from openkb_eval.datasets.builder.s2_generate.qad3 import write_case

    allocator = build_qad4_allocator(data_root)
    run_id = new_run_id()
    records, outcomes = [], []
    for mat in materials:
        case_id = allocator.next_id()
        case = UnanswerableCase(
            case_id=case_id,
            question=mat.question,
            paraphrases=mat.paraphrases,
            expected_refusal=True,
            absence_reason=mat.sub_category,
            source="synthetic",
            metadata={
                "is_test_output": True,
                "pair_id": mat.pair_id,
                "semantic_check": "left_to_S3",  # 是否确实不可答留语义审核
                "removal_note": mat.removal_note,
                "removed_evidence_docs": sorted({ev["doc_id"] for ev in mat.necessary_evidence}),
                "construction_control_note": "充分版语料/答案仅存材料层（construction_control），"
                "不进入候选字段，亦不冒充 QA-D4C（对照集须按 §3.4.1 从 D1 改写抽样）",
            },
        )
        records.append(
            {
                "case": case.model_dump(mode="json"),
                "trace": {
                    "case_id": case_id,
                    "dataset_id": QAD4_DATASET_ID,
                    "batch_id": batch_id,
                    "run_id": run_id,
                    "pair_id": mat.pair_id,
                    "build_method": "s2_offline_pair_construction",
                    "dataset_source_mark": "SELF_GEN",
                    "model_calls": 0,  # 离线自编，零模型调用
                    "pipeline_version": QAD4_PIPELINE_VERSION,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "is_test_output": True,
                    "semantic_check": "left_to_S3",
                    "attempts": [
                        {
                            "attempt_no": 1,
                            "outcome": "constructed",
                            "checks": "structure_and_reference_only",
                        }
                    ],
                },
            }
        )
        outcomes.append(
            {
                "pair_id": mat.pair_id,
                "case_id": case_id,
                "expected_refusal": True,
                "absence_reason": mat.sub_category,
                "outcome": "constructed",
            }
        )
    candidates_text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    summary: dict[str, Any] = {
        "pipeline_version": QAD4_PIPELINE_VERSION,
        "batch_id": batch_id,
        "run_id": run_id,
        "dataset_id": QAD4_DATASET_ID,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "model_calls": 0,
        "http_requests_used": 0,
        "inscope_absence_reasons": sorted(INSCOPE_ABSENCE_REASONS),
        "out_of_scope": OUT_OF_SCOPE,
        "d3_d4_boundary_note": "D3 生成器 model_refused=生成层拒绝出题（无 question 产出）；"
        "D4 expected_refusal=评测层期望被测系统拒答（问题正常产出）——两者不可混用",
        "counts": {"pairs": len(materials), "candidates": len(records)},
        "outcomes": outcomes,
        "delivery_digests": {"candidates.jsonl": _sha256_str(candidates_text)},
        "is_test_output": True,
        "semantic_disclaimer": "自动检查仅证明结构与引用（问题一致/证据移除可复现/答案未残留）；"
        "是否确实不可答（无其他推理路径）留待语义审核",
    }
    # 93035：摘要以最终落盘字节复算（不以写入前字符串代替）——先写 candidates，
    # 重读落盘字节登记摘要，再写 summary；write_case 已显式 newline="\n" 保证
    # 任意平台（含 Windows）落盘均为 LF 字节，与摘要口径一致。
    write_case(out_dir, records, summary)
    final_digest = hashlib.sha256((Path(out_dir) / "candidates.jsonl").read_bytes()).hexdigest()
    summary["delivery_digests"]["candidates.jsonl"] = final_digest
    with open(Path(out_dir) / "summary.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
        f.write("\n")
    # 指纹自检：再次按落盘字节复算与登记值比对（字节级，无换行归一化）
    actual = hashlib.sha256((Path(out_dir) / "candidates.jsonl").read_bytes()).hexdigest()
    if actual != summary["delivery_digests"]["candidates.jsonl"]:
        raise RuntimeError(f"交付指纹自检失败：{actual}")
    return summary


def load_materials(path: Path) -> list[D4PairMaterial]:
    """从 materials.jsonl 读取配对材料（schema 校验由 pydantic 承担）。"""
    mats = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            mats.append(D4PairMaterial.model_validate(json.loads(line)))
    return mats


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="QA-D4 不可答题离线配对闭环（零模型调用；自动检查仅结构与引用）"
    )
    parser.add_argument("--materials", required=True, help="materials.jsonl（3 组配对材料）")
    parser.add_argument("--out-dir", required=True, help="独立输出目录（非空即拒绝）")
    parser.add_argument(
        "--data-root", required=True, help="编号扫描根（须存在；沿用 91843/91858 守卫，缺省拒绝）"
    )
    parser.add_argument("--batch-id", required=True)
    args = parser.parse_args(argv)
    data_root = Path(args.data_root)
    if not data_root.is_dir():
        print(f"拒绝运行：编号扫描根不存在：{data_root}")
        return 2
    try:
        materials = load_materials(args.materials)
        summary = run_qad4_offline(
            materials=materials,
            out_dir=Path(args.out_dir),
            data_root=data_root,
            batch_id=args.batch_id,
        )
    except ValueError as exc:
        print(f"拒绝运行：{exc}")
        return 2
    c = summary["counts"]
    print(
        f"完成：pairs={c['pairs']} candidates={c['candidates']} "
        f"run_id={summary['run_id']} batch_id={summary['batch_id']} 模型调用=0"
    )
    for o in summary["outcomes"]:
        print(
            f"  {o['pair_id']} -> {o['case_id']} expected_refusal={o['expected_refusal']} "
            f"absence_reason={o['absence_reason']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
