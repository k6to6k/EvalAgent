"""95945-③：用本次反例做针对性回归——摘要统一入口/题外 span 残留/逐年覆盖/
question 未改/身份清单一致/pending 口径。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.revision_pack import (  # noqa: E402
    DIGEST_ALGO_VERSION,
    digest_spec_sha256,
    identity_manifest,
    pack_revision_checks,
)


def _rev(**over):
    base = {
        "unit_id": "T",
        "unit_revision": "r3",
        "gold_doc_ids": ["d"],
        "new_facts": [
            "首年为5,000元",
            "第二年为10,000元",
            "第三年为15,000元",
            "第四年起为全额理赔",
        ],
        "new_gold_spans": ["span1"],
        "origin_run_id": "run-x",
        "prior_revision": "r2",
        "validation_id": None,
        "question": "逐年额度？",
        "new_question": None,
    }
    base.update(over)
    return base


def test_digest_unified_entry_deterministic() -> None:
    """统一入口：同输入同摘要；对象差异（revision/question）→ 摘要必变——
    95945 双 hash 反例的根因防护。"""
    kw = dict(
        unit_id="T",
        unit_revision="r3",
        question="Q",
        gold_doc_ids=["d"],
        answer_points=["a"],
        gold_spans=["s"],
    )
    h1 = digest_spec_sha256(**kw)
    assert h1 == digest_spec_sha256(**kw)  # 确定性
    assert h1 != digest_spec_sha256(**{**kw, "unit_revision": "r4"})  # revision 参与
    assert h1 != digest_spec_sha256(**{**kw, "question": "Q2"})  # 题面参与


def test_removed_span_residual_detected() -> None:
    revs = [
        _rev(
            new_gold_spans=["span1", "0免赔，100%赔付。"],
            removed_spans_must_absent=["0免赔，100%赔付。"],
        )
    ]
    man = identity_manifest(revs)
    res = pack_revision_checks(revs, man)
    assert any(i["check"] == "removed_span_residual" for i in res["deterministic_issues"])


def test_yearly_missing_detected_and_full_pass() -> None:
    # 缺第三年 → 检出
    revs = [
        _rev(
            new_facts=["首年为5,000元", "第二年为10,000元", "第四年起为全额理赔"],
            yearly_required=True,
        )
    ]
    res = pack_revision_checks(revs, identity_manifest(revs))
    assert any(i["check"] == "yearly_missing:第三年" for i in res["deterministic_issues"])
    # 全覆盖 → 通过（确定性层）
    res2 = pack_revision_checks(
        [_rev(yearly_required=True)], identity_manifest([_rev(yearly_required=True)])
    )
    assert not res2["deterministic_issues"]


def test_question_not_updated_detected() -> None:
    revs = [_rev(question_must_update=True, new_question=None)]
    res = pack_revision_checks(revs, identity_manifest(revs))
    assert any(i["check"] == "question_not_updated" for i in res["deterministic_issues"])
    # 已改 → 通过
    revs2 = [_rev(question_must_update=True, new_question="同一被保险人可以…？")]
    res2 = pack_revision_checks(revs2, identity_manifest(revs2))
    assert not any(i["check"] == "question_not_updated" for i in res2["deterministic_issues"])


def test_hash_consistency_and_validation_gate() -> None:
    revs = [_rev()]
    man = identity_manifest(revs)
    assert pack_revision_checks(revs, man)["deterministic_issues"] == []
    # 篡改清单摘要 → 检出
    man[0]["revision_content_sha256"] = "0" * 64
    res = pack_revision_checks(revs, man)
    assert any(i["check"] == "revision_hash_mismatch" for i in res["deterministic_issues"])
    # validation_id 非空 → 检出（S2 不得绑定）
    revs2 = [_rev(validation_id="fake")]
    res2 = pack_revision_checks(revs2, identity_manifest(revs2))
    assert any(i["check"] == "validation_id_not_empty" for i in res2["deterministic_issues"])
    # 算法版本登记（95959 升 /2：对象新增 paraphrases；/1 常量保留）
    assert DIGEST_ALGO_VERSION == "s2-revision-canonical/2"
    from openkb_eval.datasets.builder.s2_generate.revision_pack import DIGEST_ALGO_VERSION_V1

    assert DIGEST_ALGO_VERSION_V1 == "s2-revision-canonical/1"


def test_semantic_review_pending_not_pass() -> None:
    """④：未命中程序提示 ≠ 语义合格——检查器恒返 pending 口径。"""
    revs = [_rev()]
    res = pack_revision_checks(revs, identity_manifest(revs))
    assert res["semantic_review"] == "pending_all_unverified"


# 95953-①：paraphrases 纳入摘要 + 文件指纹三元组 + 阶段化 validation 规则
def test_paraphrases_in_digest_and_file_digests() -> None:
    from openkb_eval.datasets.builder.s2_generate.revision_pack import file_digests

    kw = dict(
        unit_id="T",
        unit_revision="r3",
        question="Q",
        gold_doc_ids=["d"],
        answer_points=["a"],
        gold_spans=["s"],
    )
    h = digest_spec_sha256(**kw)
    # paraphrases 变化 → 摘要必变（题面层改写可被检测）
    assert h != digest_spec_sha256(**{**kw, "paraphrases": ["改写一"]})
    # 文件指纹三元组：候选/facts/证据映射各自独立、字节级
    fd = file_digests(candidates_bytes=b"A", facts_bytes=b"B", evidence_bytes=b"C")
    assert len(set(fd.values())) == 3 and all(len(v) == 64 for v in fd.values())
    fd2 = file_digests(candidates_bytes=b"A2", facts_bytes=b"B", evidence_bytes=b"C")
    assert fd2["candidates_sha256"] != fd["candidates_sha256"]
    assert fd2["verification_facts_sha256"] == fd["verification_facts_sha256"]


def test_validation_id_rule_is_stage_scoped() -> None:
    """② 未验证修订包阶段禁非空；已验证回填阶段放行。"""
    revs = [_rev(validation_id="V-S3-001", stage="unverified_revision_pack")]
    res = pack_revision_checks(revs, identity_manifest(revs))
    assert any(i["check"] == "validation_id_not_empty" for i in res["deterministic_issues"])
    revs2 = [_rev(validation_id="V-S3-001", stage="verified_backfill")]
    res2 = pack_revision_checks(revs2, identity_manifest(revs2))
    assert not any(i["check"] == "validation_id_not_empty" for i in res2["deterministic_issues"])
