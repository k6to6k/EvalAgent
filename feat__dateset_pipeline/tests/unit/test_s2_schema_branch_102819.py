"""102819：schema 分支正反例——1.0 拒 POLICY 尾；候选 2.0 允法规 POLICY 尾+保留 DOC_ID；
错类型/虚构标识不放行；pending 不入分母且排除数显式报告。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.schema_branch import (  # noqa: E402
    DEFAULT_SCHEMA_VERSION,
    SCHEMA_2_0_PENDING,
    check_references_endpoint,
    has_freeze_record,
    split_relations_by_schema,
)

ET = {"河南省邮政条例": "POLICY", "中华人民共和国邮政法": "POLICY", "快递暂行条例": "POLICY",
        "12 U.S.C. 1813": "DOC_ID", "财务部": "ORG", "2026年3月1日": "DATE"}


# ===== schema 1.0（生产默认） =====

def test_v1_policy_tail_rejected():
    ok, reason = check_references_endpoint("REFERENCES", "POLICY", "POLICY", schema_version="1.0")
    assert not ok and "sidecar" in reason


def test_v1_doc_id_tail_allowed():
    ok, _ = check_references_endpoint("REFERENCES", "POLICY", "DOC_ID", schema_version="1.0")
    assert ok


def test_default_is_1_0():
    assert DEFAULT_SCHEMA_VERSION == "1.0"
    ok, _ = check_references_endpoint("REFERENCES", "POLICY", "POLICY")  # 默认参数
    assert not ok


# ===== 候选 schema 2.0（未冻结） =====

def test_v2_policy_tail_allowed_but_pending():
    ok, reason = check_references_endpoint("REFERENCES", "POLICY", "POLICY", schema_version="2.0")
    assert ok and "未冻结" in reason


def test_v2_doc_id_tail_still_allowed():
    ok, _ = check_references_endpoint("REFERENCES", "POLICY", "DOC_ID", schema_version="2.0")
    assert ok


def test_v2_wrong_type_rejected():
    ok, _ = check_references_endpoint("REFERENCES", "POLICY", "ORG", schema_version="2.0")
    assert not ok
    ok, _ = check_references_endpoint("REFERENCES", "POLICY", "DATE", schema_version="2.0")
    assert not ok


def test_v2_fabricated_id_rejected():
    ok, reason = check_references_endpoint("REFERENCES", "POLICY", "DOC_ID",
                                            schema_version="2.0", tail_resolvable=False)
    assert not ok and "虚构" in reason or "解析" in reason


def test_no_freeze_record():
    assert has_freeze_record() is False
    assert "冻结" in SCHEMA_2_0_PENDING


# ===== sidecar 拆分 =====

def test_split_1_0_moves_policy_tail_to_sidecar():
    rels = [
        {"head": "河南省邮政条例", "tail": "2026年3月1日", "type": "EFFECTIVE_FROM"},
        {"head": "河南省邮政条例", "tail": "中华人民共和国邮政法", "type": "REFERENCES"},
        {"head": "河南省邮政条例", "tail": "快递暂行条例", "type": "REFERENCES"},
    ]
    r = split_relations_by_schema(rels, ET, schema_version="1.0")
    assert len(r["relations"]) == 1  # EFFECTIVE_FROM 保留（REFERENCES 由调用方矩阵处理——本函数只分流 REFERENCES）
    assert r["excluded_count"] == 2
    assert all(p["status"] == "SCHEMA_PENDING" for p in r["pending_schema_relations"])
    pp = r["pending_schema_relations"][0]
    assert pp["original_relation_index"] == 1 and pp["head_type"] == "POLICY" and pp["tail_type"] == "POLICY"
    assert "排除 2 条" in r["denominator_note"]


def test_split_2_0_keeps_policy_tail_formal():
    rels = [{"head": "河南省邮政条例", "tail": "中华人民共和国邮政法", "type": "REFERENCES"}]
    r = split_relations_by_schema(rels, ET, schema_version="2.0")
    assert len(r["relations"]) == 1 and r["excluded_count"] == 0
