"""103038 D6→S4 v2 统一转换回归：顶层契约/实体ID引用/回读/真实拒收形态。

背景：李悦真实预检（HTTP200/业务0/5）——顶层 difficulty_is_placeholder 被拒；
此前本地镜像 10/10 未覆盖该拒收形态（验证范围不足，不再宣称等价线上预检）。
103391 追加：第二次预检顶层 language 被拒 0/5；李悦 5/5 成功兼容载荷实测映射
= metadata.language（顶层不出现）——language 位置按实测修正并回归。
"""

from __future__ import annotations

import pytest

from openkb_eval.datasets.builder.s2_generate.qad6 import (  # noqa: E402
    V2_UNIT_TOP_LEVEL_FIELDS,
    D6V2ConversionError,
    build_s4_v2_envelope,
    build_s4_v2_unit,
)


def _export(rels=None, names=None):
    names = names or ["本办法", "2012年4月1日", "安全监管部门"]
    text = "".join(names)
    spans, off = [], 0
    for n in names:
        spans.append([off, off + len(n)])
        off += len(n)
    ents = [{"name": n, "type": t, "span": sp}
            for n, t, sp in zip(names, ["POLICY", "DATE", "ORG"], spans, strict=True)]
    return {
        "sample_id": "QA-D6-S0000", "corpus_id": "doc-x#c1",
        "text": text, "text_digest": "0" * 64,
        "schema_version": "1.0",
        "gold_entities": ents,
        "gold_relations": rels if rels is not None else [{"head": "本办法", "tail": "2012年4月1日", "type": "EFFECTIVE_FROM"}],
        "metadata": {"diagnostic_note": "AI_ASSISTED_DRAFT_PENDING_HUMAN_REVIEW", "provenance": {"doc_id": "doc-x", "lang": "zh", "domain": "manufacturing"}},
    }


def test_top_level_contract_fields_only():
    u = build_s4_v2_unit(_export())
    assert set(u.keys()) <= set(V2_UNIT_TOP_LEVEL_FIELDS)
    assert "difficulty_is_placeholder" not in u
    assert "language" not in u  # 103391：顶层 language 为实测拒收形态
    assert u["difficulty"] == "medium"  # 值保留


# ===== 103391：language → metadata.language（李悦 5/5 成功兼容载荷实测映射） =====
def test_language_in_metadata_not_top_level():
    u = build_s4_v2_unit(_export())
    assert u["metadata"]["language"] == "zh"  # 值与来源（provenance.lang）不变
    assert "language" not in u


def test_top_level_language_injection_rejected():
    bad = build_s4_v2_unit(_export())
    bad["language"] = "zh"  # 手工注入第二次实测拒收形态（103231 请求 0e2fde3a… 0/5）
    with pytest.raises(D6V2ConversionError):
        build_s4_v2_envelope([bad], mode="demo", batch_id="B", source_revision="s")


def test_top_level_fields_match_confirmed_success_payload():
    # 成功载荷（103391 附件 12092，5/5 通过）单元顶层实测字段集合——白名单与其一致
    confirmed = {"unit_id", "dataset", "difficulty", "corpus_id", "text", "text_digest",
                 "domain", "schema_version", "gold", "metadata"}
    u = build_s4_v2_unit(_export())
    assert set(u.keys()) == confirmed
    assert set(V2_UNIT_TOP_LEVEL_FIELDS) == confirmed


def test_placeholder_info_moved_to_metadata_not_deleted():
    u = build_s4_v2_unit(_export())
    md = u["metadata"]
    assert md["difficulty_is_placeholder"] is True
    assert "诊断占位" in md["difficulty_basis"]
    assert md["annotation_source"] == "AI_ASSISTED" and md["pending"] is True
    assert md["source_field"].startswith("synthetic")
    assert "102866" in md["source_known_issue"]  # 来源说明保留


def test_relation_endpoints_reference_entity_ids():
    u = build_s4_v2_unit(_export())
    ids = {e["entity_id"] for e in u["gold"]["gold_entities"]}
    r = u["gold"]["gold_relations"][0]
    assert r["head"] in ids and r["tail"] in ids
    assert r["type"] == "EFFECTIVE_FROM"  # 类型与方向保留
    mapping = u["metadata"]["relation_id_mapping"][0]
    assert mapping["head_name"] == "本办法" and mapping["head_entity_id"] == "e1"
    assert mapping["tail_entity_id"] == "e2"


def test_empty_relations_preserved():
    u = build_s4_v2_unit(_export(rels=[]))
    assert u["gold"]["gold_relations"] == []
    assert u["metadata"]["relation_id_mapping"] == []


def test_duplicate_name_ambiguity_rejected_not_first_pick():
    with pytest.raises(D6V2ConversionError):
        build_s4_v2_unit(_export(names=["同名实体", "同名实体", "其他"], rels=[
            {"head": "同名实体", "tail": "其他", "type": "APPLIES_TO"}]))


def test_unresolvable_reference_rejected():
    with pytest.raises(D6V2ConversionError):
        build_s4_v2_unit(_export(rels=[{"head": "不存在实体", "tail": "2012年4月1日", "type": "EFFECTIVE_FROM"}]))


def test_span_and_digest_unchanged_readback():
    exp = _export()
    u = build_s4_v2_unit(exp)
    assert u["text_digest"] == exp["text_digest"]
    for e in u["gold"]["gold_entities"]:
        assert u["text"][e["span"][0]:e["span"][1]] == e["name"]  # 码点半开区间逐字回读
    assert u["gold"]["gold_entities"][0]["name"] == exp["gold_entities"][0]["name"]  # 标注不改


def test_envelope_shape_and_unit_contract():
    units = [build_s4_v2_unit(_export())]
    env = build_s4_v2_envelope(units, mode="demo", batch_id="B-1", source_revision="sr-1")
    assert env["contract_version"] == "openkb.s3-s4.v2"
    assert env["mode"] == "demo" and env["batch_id"] == "B-1"
    assert set(env["units"][0].keys()) <= set(V2_UNIT_TOP_LEVEL_FIELDS)


def test_envelope_rejects_unknown_top_level_field():
    bad = build_s4_v2_unit(_export())
    bad["difficulty_is_placeholder"] = True  # 手工注入拒收形态
    with pytest.raises(D6V2ConversionError):
        build_s4_v2_envelope([bad], mode="demo", batch_id="B", source_revision="s")
