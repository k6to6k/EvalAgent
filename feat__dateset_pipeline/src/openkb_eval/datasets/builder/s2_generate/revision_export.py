"""97570：最终导出统一入口——身份清单/覆盖表/关联索引由同一 canonical 对象一次生成。

背景（两次导出截断根因）：
- 96642 修订件导出：r2 gold_spans 走了独立手写字段路径（截短文本，未从最终
  落盘候选/源文核对完整性），截断进入身份补充并被当作权威输入计算摘要；
- 96655 覆盖表导出：digest_v2 以展示占位题面（『96642 r2 修订题面』）与自有
  对象形态自算，未走 digest_spec_sha256 单一入口——摘要与 canonical 复算不一致。

修复原则：
- 单一入口：identity/coverage/linkage 三表均由同一内存单元列表一次遍历生成，
  禁止再手写另一套摘要或覆盖表；
- 内容守卫（确定性）：span∈源文、期望补全标记被 span 覆盖（截断即拒）、
  题面非占位、禁用错字串不在题面/改写/要点、引用行身份不改动；
- 序列化守卫：导出对象 dumps→loads→dumps 字节一致（验证必要证据不因序列化
  或展示处理丢失）；
- 语义判断无法自动证明的（题意不变、语义充分性）保留人工检查，不用词匹配
  冒充通过。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from openkb_eval.datasets.builder.s2_generate.revision_pack import (
    DIGEST_ALGO_VERSION,
    digest_spec_sha256,
)

#: 占位题面特征（96655 模式）：『96642 r2 修订题面』类展示标签不得作为 effective_question
_PLACEHOLDER_LABEL_RE = re.compile(r"修订题面$")


@dataclass
class ExportUnit:
    """导出单元：recompute=经单一入口重算；reference=只引用既有身份不改。"""

    case_id: str
    unit_revision: str
    question: str
    paraphrases: list[str]
    answer_points: list[str]
    gold_spans: list[str]
    gold_doc_ids: list[str]
    origin_run_id: str | None = None
    source_batch_id: str | None = None
    task_domain: str | None = None
    prompt_fingerprint: str | None = None
    mode: str = "recompute"  # recompute | reference
    reference_digest: str | None = None  # mode=reference 时的既有身份摘要
    reference_source: str | None = None
    lineage: dict[str, str] = field(default_factory=dict)  # prior_revision/prior_digest 等


def _source_text(source_texts: dict[str, str], doc_ids: list[str]) -> str:
    return "".join(source_texts.get(d, "") for d in doc_ids)


def build_export(
    units: list[ExportUnit],
    *,
    source_texts: dict[str, str],
    expectations: dict[str, dict[str, list[str]]] | None = None,
) -> dict[str, Any]:
    """由同一单元列表生成 {identity, coverage, linkage, recompute} 并执行内容守卫。

    expectations（按 case_id）：{
      "span_must_cover": [...]  必须被某条 gold_span 完整包含的原文标记——
                              截断（96642 r2 模式）在此被拒绝；
      "banned_strings": [...]   不得出现在题面/改写/要点的错字串（0014
                              『丢失落实名制车票』模式）}
    守卫失败即写入 deterministic_issues（调用方打包前必须为空才放行）。
    """
    exp = expectations or {}
    issues: list[dict[str, str]] = []
    identity: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    linkage: list[dict[str, Any]] = []
    recompute: list[dict[str, Any]] = []

    for u in units:
        digest: str | None
        if u.mode == "reference":
            digest = u.reference_digest
            if not digest:
                issues.append({"unit": u.case_id, "check": "reference_digest_missing"})
        else:
            digest = digest_spec_sha256(
                unit_id=u.case_id,
                unit_revision=u.unit_revision,
                question=u.question,
                gold_doc_ids=u.gold_doc_ids,
                answer_points=u.answer_points,
                gold_spans=u.gold_spans,
                paraphrases=u.paraphrases,
            )
            recompute.append(
                {"case_id": u.case_id, "unit_revision": u.unit_revision, "digest": digest}
            )

        identity.append(
            {
                "case_id": u.case_id,
                "unit_revision": u.unit_revision,
                "digest_algo": DIGEST_ALGO_VERSION,
                "revision_content_sha256": digest,
                "mode": u.mode,
                "reference_source": u.reference_source,
                "lineage": u.lineage,
                # 最终导出内容（97570 守卫对象）：完整题面/改写/要点/证据随导出
                # 落盘——序列化或展示处理不得截断（recompute 行；引用行为 null）
                "final_content": (
                    {
                        "question": u.question,
                        "paraphrases": u.paraphrases,
                        "answer_points": u.answer_points,
                        "gold_spans": u.gold_spans,
                        "gold_doc_ids": u.gold_doc_ids,
                    }
                    if u.mode == "recompute"
                    else None
                ),
            }
        )
        coverage.append(
            {
                "case_id": u.case_id,
                "effective_question": u.question,
                "revision": u.unit_revision,
                "digest": digest,
            }
        )
        linkage.append(
            {
                "case_id": u.case_id,
                "source_batch_id": u.source_batch_id,
                "origin_run_id": u.origin_run_id,
                "task_domain": u.task_domain,
                "prompt_fingerprint": u.prompt_fingerprint,
                "gold_doc_ids": u.gold_doc_ids,
                "n_answer_points": len(u.answer_points),
                "n_gold_spans": len(u.gold_spans),
            }
        )

        if u.mode == "reference":
            continue  # 引用行内容不重核不改动（97570 口径：只引用已有身份）

        # ---- 确定性内容守卫（recompute 行） ----
        if not u.question or _PLACEHOLDER_LABEL_RE.search(u.question or ""):
            issues.append({"unit": u.case_id, "check": "question_placeholder_or_empty"})
        if not u.answer_points:
            issues.append({"unit": u.case_id, "check": "answer_points_empty"})
        src = _source_text(source_texts, u.gold_doc_ids)
        if not src:
            issues.append({"unit": u.case_id, "check": "source_text_missing"})
        else:
            for s in u.gold_spans:
                if s not in src:
                    issues.append({"unit": u.case_id, "check": "span_not_in_source"})
        for marker in exp.get(u.case_id, {}).get("span_must_cover") or []:
            if not any(marker in s for s in u.gold_spans):
                issues.append({"unit": u.case_id, "check": "span_must_cover_missing"})
        for banned in exp.get(u.case_id, {}).get("banned_strings") or []:
            corpus = u.question + "".join(u.paraphrases) + "".join(u.answer_points)
            if banned in corpus:
                issues.append({"unit": u.case_id, "check": "banned_string_present"})

    export = {
        "schema_version": "s2-final-export/1",
        "digest_algo": DIGEST_ALGO_VERSION,
        "identity": identity,
        "coverage": coverage,
        "linkage": linkage,
        "recompute": recompute,
        "deterministic_issues": issues,
        "semantic_review": "pending_human_for_unprovable",
    }
    # 序列化守卫：必要证据不因序列化/反序列化丢失（字节级往返一致）
    once = json.dumps(export, ensure_ascii=False, sort_keys=True, allow_nan=False)
    twice = json.dumps(json.loads(once), ensure_ascii=False, sort_keys=True, allow_nan=False)
    if once != twice:
        issues.append({"unit": "*", "check": "serialization_roundtrip_mismatch"})
        export["deterministic_issues"] = issues
    return export


def cross_check_coverage_digests(
    export: dict[str, Any], authoritative: dict[str, str]
) -> list[dict[str, str]]:
    """打包前交叉核对：导出摘要 vs 权威复算值（97570：对附件独立复算结果）。

    authoritative：{case_id: digest}。差异即问题——修复差异或更新权威值，
    不得静默放行（96655 digest 不一致模式在此被拦截）。
    """
    got = {row["case_id"]: row["revision_content_sha256"] for row in export["identity"]}
    problems = []
    for cid, expected in authoritative.items():
        if cid not in got:
            problems.append({"unit": cid, "check": "authoritative_row_missing"})
        elif got[cid] != expected:
            problems.append({"unit": cid, "check": "digest_mismatch_vs_authoritative"})
    return problems


__all__ = [
    "ExportUnit",
    "build_export",
    "cross_check_coverage_digests",
]
