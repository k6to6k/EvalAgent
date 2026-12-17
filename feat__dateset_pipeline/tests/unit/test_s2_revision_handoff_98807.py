"""98807-④：修订终版 → 接收契约 Unit 最小适配（build_unit_from_revision）。

字段对应/证据守卫/状态口径逐项断言；不伪称正式验证通过。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.s4_handoff import (  # noqa: E402
    build_unit_from_revision,
)

DOC = "ins-rev-doc"

UNIT = {
    "unit_id": "QAD1-TEST",
    "effective_final_question": "某产品等待期是多少天？",
    "question_source": "原题面回落",
    "paraphrases": ["改写一", "改写二"],
    "answer_points": ["等待期九十天"],
    "gold_spans": ["等待期九十天"],
    "gold_doc_ids": [DOC],
    "unit_revision": "r2",
    "origin_run_id": "run-test-orig",
    "source_batch_id": "B-98807",
    "digest_algo": "s2-revision-canonical/2",
    "digest_sha256": "0" * 64,
}

CHUNK = {
    "chunk_id": f"{DOC}#c1",
    "doc_id": DOC,
    "domain": "insurance",
    "track": "PRIVATE",
    "text": "某产品条款。等待期九十天。基本保额上限五十万元。",
    "text_sha256": None,
    "provenance": {
        "kind": "authorized_private",
        "source_url": "internal://fixture",
        "license": "INTERNAL",
        "license_verified": False,
        "authorization_ref": "TEAM-LEAD-APPROVED",
        "classification": "synthetic",
        "snapshot_at": "2026-11-18T00:00:00Z",
    },
}


def test_revision_unit_field_mapping() -> None:
    u = build_unit_from_revision(UNIT, [CHUNK], "revision_run_98807")
    assert u["unit_id"] == "QAD1-TEST"
    assert u["question"] == UNIT["effective_final_question"]
    gold = u["gold"]
    assert gold["answer_points"] == ["等待期九十天"]
    assert gold["gold_spans"] == [{"span": "等待期九十天"}]
    assert gold["gold_doc_ids"] == [DOC]
    assert gold["relevance_grades"] == {DOC: 3}, "gold 档规则派生（grade=3）"
    assert gold["expected_refusal"] is False
    md = u["metadata"]
    assert md["origin"]["origin_run_id"] == "run-test-orig"
    assert md["origin"]["unit_revision"] == "r2"
    assert "revision_conversion_98807" in md
    assert "非 provider 原始草案" in md["answer_points_origin"]
    assert md["s3_diagnostic"]["reason"], "诊断接受不转正式 PASS"
    assert md["human_review_status"] == "pending"
    assert u["contexts"][0]["acl_context"]["completeness"] == "chunk_level_not_full_document"


def test_revision_span_outside_context_aborts() -> None:
    bad = dict(UNIT)
    bad["gold_spans"] = ["快照外的证据 span"]
    try:
        build_unit_from_revision(bad, [CHUNK], "revision_run_98807")
    except ValueError as exc:
        assert "不在持有原文内" in str(exc)
    else:
        raise AssertionError("span 不在持有原文内必须中止")
