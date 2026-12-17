"""95945-②③④：统一修订摘要入口 + 修订打包检查器 + 质量状态口径。

digest_spec_sha256：修订单元内容摘要——统一计算入口（单一函数、单一口径），
计算对象显式固定为 {unit_id, unit_revision, question, gold_doc_ids,
answer_points, gold_spans}；算法版本 s2-revision-canonical/1（与 S4 基线
canonical dumps 同 dumps 参数：ensure_ascii=False/sort_keys/separators=(',',':')
/allow_nan=False，UTF-8 字节 SHA-256）。不同摘要对象用不同字段名：
- revision_content_sha256（本函数，r2/r3 修订单元身份——含 revision 与题面）
- S1 content_sha256（语料文档级清洗指纹，保留原字段）
- S4 canonical_sha256（S3 出站规范化 unit 摘要——待 S3 签认，S2 不生成）
身份清单 identity_manifest 从修订候选生成；打包时逐条复算核对。

pack_revision_checks（③）：请求修改的字段落盘核对——
- facts_yearly_coverage：逐年类修订（含"逐年/每年"）须显式列出各年数值
  （程序确定性：提取要点中形如 首年/第N年+数值 的覆盖并对照预期年集合）；
- removed_span_absent：被移除的题外 span 不得残留在新 gold_spans；
- question_field_updated：要求改 question 的修订须有 new_question ≠ 原；
- revision_hash_consistency：候选/身份清单中的摘要与复算一致；
- validation_id 仍为空（由验证侧绑定）。
语义检查无法可靠自动化的（题外判定/主体一致语义/答案充分性）保留
semantic_review=pending 人工核对，不用词匹配冒充通过。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

#: /1=对象不含 paraphrases（95945 及此前已交 S3 材料，保留不回改）；
#: /2=对象新增 paraphrases（95953：题面层改写影响验证，须可被摘要检测）。
DIGEST_ALGO_VERSION = "s2-revision-canonical/2"
DIGEST_ALGO_VERSION_V1 = "s2-revision-canonical/1"

_YEAR_PATTERNS = (
    (re.compile(r"首年[^\d]{0,6}([\d,，]+)\s*元"), "首年"),
    (re.compile(r"第[一二三四]年[^\d]{0,6}([\d,，]+)\s*元"), "第N年"),
    (re.compile(r"第四年起[^，。;；]{0,8}全额"), "第四年全额"),
)


def digest_spec_sha256(
    *,
    unit_id: str,
    unit_revision: str,
    question: str | None,
    gold_doc_ids: list[str],
    answer_points: list[str],
    gold_spans: list[str],
    paraphrases: list[str] | None = None,
) -> str:
    """修订单元内容摘要（统一入口/单一口径）。

    95953-①口径澄清：gold.answer_points 即验证要点（修订记录的 new_facts
    与 verification_facts 同源）；**paraphrases 纳入摘要**（95945-0005
    反例：题面层改写影响验证——改写变化必须可被摘要检测）。本摘要覆盖
    修订单元内联对象；**独立落盘文件的完整性由文件指纹三元组保证**
    （file_digests，见 identity_manifest）——两者互补，共同构成完整检测面。
    """
    obj = {
        "unit_id": unit_id,
        "unit_revision": unit_revision,
        "question": question,
        "gold": {"gold_doc_ids": gold_doc_ids, "answer_points": answer_points},
        "gold_spans": gold_spans,
        "paraphrases": paraphrases or [],
    }
    canonical = json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digests(
    *,
    candidates_bytes: bytes,
    facts_bytes: bytes,
    evidence_bytes: bytes,
) -> dict[str, str]:
    """95953-①：候选 / facts / 证据映射三文件指纹（最终落盘字节）。"""
    return {
        "candidates_sha256": _sha256_bytes(candidates_bytes),
        "verification_facts_sha256": _sha256_bytes(facts_bytes),
        "evidence_mapping_sha256": _sha256_bytes(evidence_bytes),
    }


def digest_spec_sha256_v1(
    *,
    unit_id: str,
    unit_revision: str,
    question: str | None,
    gold_doc_ids: list[str],
    answer_points: list[str],
    gold_spans: list[str],
) -> str:
    """95966-⑤：/1 算法的**可复算实现**（对象不含 paraphrases）。

    已交 S3 的 r2/r3 材料按 /1 计算——本函数保留旧口径的完整计算能力
    （不因常量升级失去实现），旧包字节/标签不变；新旧摘要可并存对账。
    """
    obj = {
        "unit_id": unit_id,
        "unit_revision": unit_revision,
        "question": question,
        "gold": {"gold_doc_ids": gold_doc_ids, "answer_points": answer_points},
        "gold_spans": gold_spans,
    }
    canonical = json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def identity_manifest(
    revisions: list[dict[str, Any]],
    *,
    file_digests_map: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """身份清单：revision/摘要（含 paraphrases）/来源 run/血缘/文件指纹三元组。

    file_digests_map：{unit_id: file_digests(...)}——任何影响验证的字段变化
    （题面/改写/要点/证据）经单元摘要或文件指纹之一可被检测。
    """
    rows: list[dict[str, Any]] = []
    for r in revisions:
        q = r.get("new_question") or r.get("question")
        rows.append(
            {
                "unit_id": r["unit_id"],
                "unit_revision": r["unit_revision"],
                "digest_algo": DIGEST_ALGO_VERSION,
                "revision_content_sha256": digest_spec_sha256(
                    unit_id=r["unit_id"],
                    unit_revision=r["unit_revision"],
                    question=q,
                    gold_doc_ids=r.get("gold_doc_ids", []),
                    answer_points=r.get("new_facts", []),
                    gold_spans=r.get("new_gold_spans", []),
                    paraphrases=r.get("new_paraphrases"),
                ),
                "origin_run_id": r.get("origin_run_id"),
                "prior_revision": r.get("prior_revision"),
                "validation_id": r.get("validation_id"),
                "file_digests": (file_digests_map or {}).get(r["unit_id"]),
            }
        )
    return rows


def pack_revision_checks(
    revisions: list[dict[str, Any]],
    manifest_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """修订打包检查（③）：确定性核对；语义保留人工（见 docstring）。"""
    issues: list[dict[str, str]] = []
    by_id = {r["unit_id"]: r for r in revisions}
    man_by_id = {m["unit_id"]: m for m in manifest_rows}
    for uid, r in by_id.items():
        m = man_by_id.get(uid)
        if m is None:
            issues.append({"unit": uid, "check": "identity_manifest_missing"})
            continue
        # revision/hash 一致：复算 vs 清单
        q = r.get("new_question") or r.get("question")
        recalc = digest_spec_sha256(
            unit_id=uid,
            unit_revision=r["unit_revision"],
            question=q,
            gold_doc_ids=r.get("gold_doc_ids", []),
            answer_points=r.get("new_facts", []),
            gold_spans=r.get("new_gold_spans", []),
        )
        if recalc != m["revision_content_sha256"]:
            issues.append({"unit": uid, "check": "revision_hash_mismatch"})
        # 95953-② 阶段化：仅「未验证修订包」阶段禁非空；已验证回填阶段放行
        stage = r.get("stage", "unverified_revision_pack")
        if stage == "unverified_revision_pack" and r.get("validation_id") is not None:
            issues.append(
                {
                    "unit": uid,
                    "check": "validation_id_not_empty",
                    "detail": "仅适用于未验证修订包阶段（stage=unverified_revision_pack）",
                }
            )
        # 逐年覆盖（针对含逐年要求的修订）
        if r.get("yearly_required"):
            joined = "；".join(r.get("new_facts", []))
            has_first = bool(re.search(r"首年[^\d]{0,6}[\d,，]+\s*元", joined))
            has_second = bool(re.search(r"第二年[^\d]{0,6}[\d,，]+\s*元", joined))
            has_third = bool(re.search(r"第三年[^\d]{0,6}[\d,，]+\s*元", joined))
            has_fourth = "第四年起" in joined and "全额" in joined
            for ok, name in (
                (has_first, "首年"),
                (has_second, "第二年"),
                (has_third, "第三年"),
                (has_fourth, "第四年全额"),
            ):
                if not ok:
                    issues.append({"unit": uid, "check": f"yearly_missing:{name}"})
        # 移除的题外 span 不残留
        for banned in r.get("removed_spans_must_absent", []):
            if banned in r.get("new_gold_spans", []):
                issues.append({"unit": uid, "check": "removed_span_residual"})
        # 要求改 question 的须已改
        if r.get("question_must_update"):
            nq = r.get("new_question")
            if not nq or nq == r.get("question"):
                issues.append({"unit": uid, "check": "question_not_updated"})
    return {"deterministic_issues": issues, "semantic_review": "pending_all_unverified"}


__all__ = [
    "DIGEST_ALGO_VERSION",
    "DIGEST_ALGO_VERSION_V1",
    "digest_spec_sha256",
    "digest_spec_sha256_v1",
    "file_digests",
    "identity_manifest",
    "pack_revision_checks",
]
