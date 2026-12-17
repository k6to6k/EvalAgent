# -*- coding: utf-8 -*-
"""105097 收尾单测：qad7 ①顶层 source ②固定源逐值核对 ③等级验收排除
④runner 幂等三情况（同源重放/新源追加/损坏报错）+ D1b 四元组消费骨架。

零真实模型调用——全部为离线结构/血缘断言。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.qad7 import (
    CASE_SOURCE_VALUES,
    D1B_CONSUMPTION_KEYS,
    D7DerivationError,
    D7SourceCase,
    GRADE_EXCLUDED_FROM,
    INHERITED_REVIEW_NOTE,
    build_d1b_consumption_rows,
    compute_d7_content_digest,
    derive_d7_case,
    fetch_d1b_rows,
    run_qad7_offline,
    validate_d1b_rows,
    validate_d7_case,
)

VERSIONS = {
    "QA-D1": "82题集@98699链（0001=r2 ACCEPT_R2_OFFLINE）",
    "QA-D2": "99836包 r1（semantic_check=pending——派生恒诊断标记）",
    "QA-D3": "99830增量包（0015=r2 OFFLINE_ACCEPT）",
}


def _d1_source() -> D7SourceCase:
    # 102893 QAD7-0001 源：synthetic，等级继承 3（review=pending 待审）
    return D7SourceCase(
        case_id="QAD1-0001", dataset_id="QA-D1", revision="r2",
        question="某保险产品涵盖哪三种先进疗法？",
        gold_doc_ids=["insurance-98408a17e7eb1dd597a9f988"],
        answer_points=["质子重离子", "硼中子俘获", "光免疫疗法"],
        gold_spans=["覆盖以下三种先进疗法："],
        paraphrases=None,  # 源题 null——人工补齐走 manual_paraphrases
        source_enum="synthetic",
        source_fact="gen_run/run-20261118T093902Z-f9261f36（字段实际值逐字继承原件）",
        relevance_grades_source={"insurance-98408a17e7eb1dd597a9f988": 3},
        source_path="98689/QA-D1_全部题目_最新完整版.jsonl（QAD1-0001 行，固定 r2）",
        content_sha256="e15800ba" + "0" * 56,
        evaluation_k_basis="source_explicit_inherited（显式登记 K=5）",
    )


def _d2_source() -> D7SourceCase:
    # 102893 QAD7-0002 源：SELF_GEN 原始事实保留；顶层映射 synthetic
    return D7SourceCase(
        case_id="QAD2-0035", dataset_id="QA-D2", revision="r1",
        question="公立医疗机构向患者提供服务并收取费用须遵循哪些规定？",
        gold_doc_ids=["PUBBJ-49e47a82c13e"],
        answer_points=["按规定提供服务", "不得收取未列明费用"],
        gold_spans=[{"doc_id": "PUBBJ-49e47a82c13e", "span": "严格按照价格政策规定"}],
        paraphrases=["变体一"],
        source_enum="SELF_GEN",
        source_fact="gen_run/batch_exec_99836_d2public/QAD2-0035（字段实际值逐字继承原件）",
        relevance_grades_source=None,  # 源题无等级登记——占位排除
        source_path="102849 接入件 源题快照/QAD2-0035.json",
        content_sha256="5e4aaa45" + "0" * 56,
    )


def _d3_source() -> D7SourceCase:
    # 102893 QAD7-0003 源：原始 synthetic（不以修订方式定 source）+ 人工修订另记
    return D7SourceCase(
        case_id="QAD3-0015", dataset_id="QA-D3", revision="r2",
        question="某用户注册账号名称含违禁言论是否被禁止？",
        gold_doc_ids=["insurance-45245616cb71b46ffc517a70", "insurance-4ff11d4a5992064065c5b5bf"],
        answer_points=["hop1", "hop2"],
        gold_spans=[{"doc_id": "insurance-45245616cb71b46ffc517a70", "span": "第八条"}],
        paraphrases=["变体一", "变体二"],
        hop_count=2,
        source_enum="synthetic",
        source_fact="原始生成候选 case.source=synthetic（99813 T2）——不以修订方式定 source",
        source_revision_record="99830 D3三题_补正 r2=离线人工修订（零模型调用）",
        relevance_grades_source=None,
        source_path="99830/D3三题_补正/QAD3-0015_r2/candidate.json + hops_and_checks.json",
        content_sha256="77ec7c85" + "0" * 56,
        source_explicit_k=10,
    )


# ===== ① 顶层 source =====
@pytest.mark.parametrize("src", [_d1_source(), _d2_source(), _d3_source()],
                         ids=["QAD1-synthetic", "QAD2-SELF_GEN", "QAD3-synthetic修订"])
def test_top_source_synthetic_three_paths(src):
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    # 三条已确认模型生成路径顶层 source 统一 synthetic
    assert rec["source"] == "synthetic"
    assert rec["source"] in CASE_SOURCE_VALUES
    md = rec["metadata"]
    # 原始来源事实保留：SELF_GEN 不丢
    assert md["source"] == src.source_enum
    assert md["source_fact"]
    assert md["source_top_level"]["value"] == "synthetic"
    assert md["source_top_level"]["target_enum"] == list(CASE_SOURCE_VALUES)


def test_top_source_revision_recorded_separately():
    rec = derive_d7_case(_d3_source(), source_dataset_versions=VERSIONS)
    # D3 人工修订方式另记（不以修订方式定 source）
    assert rec["metadata"]["source_revision_record"].startswith("99830")
    assert rec["source"] == "synthetic" and rec["metadata"]["source"] == "synthetic"


def test_top_source_invalid_enum_rejected():
    raw = _d1_source().model_dump()
    raw["top_source"] = "SELF_GEN"  # 非目标枚举——报错
    with pytest.raises((D7DerivationError, Exception), match="不在目标枚举"):
        derive_d7_case(D7SourceCase(**raw), source_dataset_versions=VERSIONS)


def test_top_source_missing_mapping_flagged():
    # human 无默认映射（未确认路径）——validate 须报 issue（不静默猜映射）
    src = _d1_source().model_copy(update={"source_enum": "human"})
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    assert any("⑧" in i and "无默认顶层映射" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


# ===== ② 固定源逐值核对 =====
def test_fixed_binding_swap_version_nonempty_rejected():
    src = _d1_source()
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    # 换成另一个非空版本值——必须报错（105097-蔡②）
    rec["source_dataset_versions"]["QA-D1"] = "另一个非空版本描述"
    issues = validate_d7_case(rec, {"QAD1-0001": src}, fixed_dataset_versions=VERSIONS)
    assert any("⑤" in i and "逐值不一致" in i for i in issues)


def test_fixed_binding_change_content_sha_rejected():
    src = _d1_source()
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    rec["metadata"]["source_content_sha256"] = "ffff0000" + "0" * 56
    issues = validate_d7_case(rec, {"QAD1-0001": src}, fixed_dataset_versions=VERSIONS)
    assert any("⑤" in i and "内容指纹逐值不一致" in i for i in issues)


def test_fixed_binding_extra_sha_without_source_rejected():
    src = _d1_source().model_copy(update={"content_sha256": None})
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    rec["metadata"]["source_content_sha256"] = "多出" + "0" * 60
    issues = validate_d7_case(rec, {"QAD1-0001": src})
    assert any("多出未经固定源登记" in i for i in issues)


def test_fixed_binding_case_id_and_revision_checked():
    src = _d1_source()
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    rec["source_case_ids"] = ["QAD1-0099"]
    issues = validate_d7_case(rec, {"QAD1-0001": src, "QAD1-0099": src})
    assert any("⑤" in i and "源题号逐值不一致" in i for i in issues)
    rec2 = derive_d7_case(src, source_dataset_versions=VERSIONS)
    rec2["metadata"]["source_revision"] = "r3"
    assert any("source_revision 与源题固定 revision 不一致" in i
               for i in validate_d7_case(rec2, {"QAD1-0001": src}))


def test_fixed_binding_correct_values_pass():
    for src in (_d1_source(), _d2_source(), _d3_source()):
        rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
        assert not validate_d7_case(rec, {src.case_id: src}, fixed_dataset_versions=VERSIONS)


# ===== ③ 等级标记对齐 =====
def test_inherited_grade_keeps_pending_review_exact_text():
    rec = derive_d7_case(_d1_source(), source_dataset_versions=VERSIONS)
    g = rec["relevance_grades"][0]
    assert g["basis"] == "inherited_from_source" and g["grade"] == 3
    assert g["review"] == INHERITED_REVIEW_NOTE
    # 汇总 basis 与逐项同源（0001 型残留清理——不再写 placeholder）
    assert rec["metadata"]["relevance_grades_basis"] == ["inherited_from_source"]


def test_placeholder_grades_excluded_from_formal_and_denominator():
    rec = derive_d7_case(_d2_source(), source_dataset_versions=VERSIONS)
    acc = rec["metadata"]["relevance_grades_acceptance"]
    # 占位等级不视为真实继承：排除在正式等级与验收分母之外
    assert acc["excluded_docs"] == ["PUBBJ-49e47a82c13e"]
    assert acc["formal_grade_docs"] is None
    assert set(GRADE_EXCLUDED_FROM).issubset(set(acc["excluded_from"]))
    assert rec["relevance_grades"][0]["grade"] == 3  # 数值 3 仅占位事实
    assert rec["relevance_grades"][0].get("review") is None  # 占位无待审继承语义


def test_acceptance_metadata_drift_detected():
    src = _d1_source()
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    rec["metadata"]["relevance_grades_acceptance"]["formal_grade_docs"] = None
    issues = validate_d7_case(rec, {"QAD1-0001": src})
    assert any("formal_grade_docs 与逐项继承集合不一致" in i for i in issues)
    # 继承条目缺 review 待审标记 → 报 issue
    rec2 = derive_d7_case(src, source_dataset_versions=VERSIONS)
    rec2["relevance_grades"][0].pop("review")
    assert any("缺 review 待审标记" in i for i in validate_d7_case(rec2, {"QAD1-0001": src}))


# ===== ④ runner 幂等三情况（真实入口） =====
def test_runner_replay_reuses_and_append_allocates(tmp_path: Path):
    sources = [_d1_source(), _d2_source(), _d3_source()]
    manual = {"QAD1-0001": ["人工补齐变体一？"]}
    s1 = run_qad7_offline(sources, tmp_path, source_dataset_versions=VERSIONS,
                          manual_paraphrases=manual, fixed_dataset_versions=VERSIONS)
    assert s1["derived"] == 3 and s1["validation_fail"] == 0
    before = {d: (tmp_path / d / "d7_candidate.json").read_text(encoding="utf-8")
              for d in ("QAD7-0001", "QAD7-0002", "QAD7-0003")}
    # 情况一：同一固定源重放——复用原题，不新增、不覆盖
    s2 = run_qad7_offline(sources, tmp_path, source_dataset_versions=VERSIONS,
                          manual_paraphrases=manual, fixed_dataset_versions=VERSIONS)
    assert s2["identity_reused"] == 3 and s2["derived"] == 0
    assert not any(pc.get("replay_drift_issues") for pc in s2["per_case"])
    assert all((tmp_path / d / "d7_candidate.json").read_text(encoding="utf-8") == t
               for d, t in before.items())
    assert not (tmp_path / "QAD7-0004").exists()
    # 情况二：新源追加——正常分配下一号，不误跳
    extra = D7SourceCase(
        case_id="QAD2-0036", dataset_id="QA-D2", revision="r1",
        question="新源追加题？", gold_doc_ids=["PUBBJ-xx"],
        answer_points=["点"], gold_spans=[{"doc_id": "PUBBJ-xx", "span": "证据"}],
        paraphrases=None, source_enum="SELF_GEN", source_fact="新源事实",
        source_path="新源路径", content_sha256="a" * 64)
    s3 = run_qad7_offline(sources + [extra], tmp_path, source_dataset_versions=VERSIONS,
                          manual_paraphrases=manual, fixed_dataset_versions=VERSIONS)
    assert s3["derived"] == 1 and s3["identity_reused"] == 3
    assert (tmp_path / "QAD7-0004" / "d7_candidate.json").exists()
    assert s3["per_case"][-1]["case_id"] == "QAD7-0004"


@pytest.mark.parametrize("mode", ["unparsable", "missing_file", "no_identity"])
def test_runner_corrupted_dir_raises(tmp_path: Path, mode: str):
    src = _d1_source()
    run_qad7_offline([src], tmp_path, source_dataset_versions=VERSIONS)
    target = tmp_path / "QAD7-0001" / "d7_candidate.json"
    if mode == "unparsable":
        target.write_text("{ broken", encoding="utf-8")
    elif mode == "missing_file":
        target.unlink()
    else:  # 身份字段缺失
        rec = json.loads(target.read_text(encoding="utf-8"))
        rec["source_case_ids"] = []
        target.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    # 情况三：损坏产物——明确报错（不静默跳过、不覆盖）
    with pytest.raises(D7DerivationError, match="损坏"):
        run_qad7_offline([src], tmp_path, source_dataset_versions=VERSIONS)


# ===== ⑤ D1b 消费键（陈宇契约 105181：doc/block_id/sub_table/window_id） =====
def test_d1b_rows_chenyu_key_and_defaults():
    sources = [_d1_source(), _d2_source(), _d3_source()]
    rows = build_d1b_consumption_rows(sources, unit_revision="r2")
    assert tuple(D1B_CONSUMPTION_KEYS) == ("doc", "block_id", "sub_table", "window_id")
    assert len(rows) == 4  # doc 级展开：QAD1 1doc + QAD2 1doc + QAD3 2doc
    for r in rows:
        assert set(r["key"]) == set(D1B_CONSUMPTION_KEYS)
        assert r["usage"] is None  # 零模型调用——usage 恒 None 不补造
        assert "pending_authorized_batch_full_text" in r["usage_status"]
        assert r["kind"] == "text" and r["key"]["sub_table"] == 0  # 文本块 sub_table 恒 0
        assert r["key"]["window_id"] == 0
    # doc = gold_doc_ids 语料文档标识（非 case_id/dataset_id）
    assert {r["key"]["doc"] for r in rows} == {
        "insurance-98408a17e7eb1dd597a9f988", "PUBBJ-49e47a82c13e",
        "insurance-45245616cb71b46ffc517a70", "insurance-4ff11d4a5992064065c5b5bf"}
    assert not validate_d1b_rows(rows)


# ===== 回归例 1：同一块多个子表各有 window_id=0（分别取回） =====
def test_d1b_regress_same_block_multiple_subtables_window0():
    src = _d2_source()  # 单 doc PUBBJ-49e47a82c13e
    doc = "PUBBJ-49e47a82c13e"
    wins = [
        {"block_id": 7, "sub_table": 0, "window_id": 0, "kind": "text"},
        {"block_id": 7, "sub_table": 1, "window_id": 0, "kind": "table",
         "header_confidence": "confirmed_by_separator",
         "header_row_start": 120, "header_row_end": 145,
         "header_row_text": "| 序号 | 项目 | 收费标准 |"},
        {"block_id": 7, "sub_table": 2, "window_id": 0, "kind": "table",
         "header_confidence": None, "header_row_start": None,
         "header_row_end": None, "header_row_text": None},
    ]
    rows = build_d1b_consumption_rows([src], unit_revision="r2", windows_by_doc={doc: wins})
    assert not validate_d1b_rows(rows)
    # 三个子表各 window_id=0——按四元组分别取回，互不合并
    r0 = fetch_d1b_rows(rows, doc=doc, block_id=7, sub_table=0, window_id=0)
    r1 = fetch_d1b_rows(rows, doc=doc, block_id=7, sub_table=1, window_id=0)
    r2 = fetch_d1b_rows(rows, doc=doc, block_id=7, sub_table=2, window_id=0)
    assert len(r0) == 1 and len(r1) == 1 and len(r2) == 1
    assert r0[0]["kind"] == "text" and r0[0]["key"]["sub_table"] == 0
    # 表格窗原样保留枚举与坐标对（未登记 None——不补造）
    assert r1[0]["header_confidence"] == "confirmed_by_separator"
    assert r1[0]["header_row_start"] == 120 and r1[0]["header_row_end"] == 145
    assert r1[0]["header_row_text"] == "| 序号 | 项目 | 收费标准 |"
    assert r2[0]["header_confidence"] is None and r2[0]["header_row_start"] is None
    # 取回的三个是不同行
    assert len({id(r0[0]), id(r1[0]), id(r2[0])}) == 3


# ===== 回归例 2：同一子表同时有 window_id=0 和 1（分别取回） =====
def test_d1b_regress_same_subtable_window0_and_1():
    src = _d1_source()  # 单 doc insurance-98408…
    doc = "insurance-98408a17e7eb1dd597a9f988"
    wins = [
        {"block_id": 12, "sub_table": 0, "window_id": 0, "kind": "table",
         "header_confidence": "derived",
         "header_row_start": 40, "header_row_end": 88,
         "header_row_text": "恶性肿瘤先进疗法保险金费率表（引导段推导表头）"},
        {"block_id": 12, "sub_table": 0, "window_id": 1, "kind": "table",
         "header_confidence": "derived",
         "header_row_start": 40, "header_row_end": 88,
         "header_row_text": "恶性肿瘤先进疗法保险金费率表（引导段推导表头）"},
    ]
    rows = build_d1b_consumption_rows([src], unit_revision="r2", windows_by_doc={doc: wins})
    assert not validate_d1b_rows(rows)
    w0 = fetch_d1b_rows(rows, doc=doc, block_id=12, sub_table=0, window_id=0)
    w1 = fetch_d1b_rows(rows, doc=doc, block_id=12, sub_table=0, window_id=1)
    # 同一子表两个窗口——window_id 在键内，各自取回互不合并
    assert len(w0) == 1 and len(w1) == 1 and w0[0] is not w1[0]
    assert w0[0]["key"]["window_id"] == 0 and w1[0]["key"]["window_id"] == 1
    assert w0[0]["usage"] is None and w1[0]["usage"] is None  # usage 恒 None
    # 两行表头枚举与坐标信息均原样保留
    assert all(r["header_confidence"] == "derived" and r["header_row_start"] == 40
               and r["header_row_end"] == 88 for r in (w0[0], w1[0]))


def test_d1b_validate_rejects_key_violations():
    src = _d1_source()
    doc = "insurance-98408a17e7eb1dd597a9f988"
    # 文本块 sub_table≠0 → 报错
    rows = build_d1b_consumption_rows(
        [src], unit_revision="r2",
        windows_by_doc={doc: [{"block_id": 1, "sub_table": 2, "window_id": 0, "kind": "text"}]})
    assert any("文本块 sub_table 须为 0" in i for i in validate_d1b_rows(rows))
    # 数值置信度（105181 夹具倒退形态）→ 枚举外报错
    rows_num = build_d1b_consumption_rows(
        [src], unit_revision="r2",
        windows_by_doc={doc: [{"block_id": 2, "sub_table": 0, "window_id": 0, "kind": "table",
                               "header_confidence": 0.98, "header_row_start": 1,
                               "header_row_end": 9, "header_row_text": "表头"}]})
    assert any("不在对接口径枚举" in i for i in validate_d1b_rows(rows_num))
    # 坐标对只出现一半 → 报错
    rows_half = build_d1b_consumption_rows(
        [src], unit_revision="r2",
        windows_by_doc={doc: [{"block_id": 3, "sub_table": 0, "window_id": 0, "kind": "table",
                               "header_confidence": "derived", "header_row_start": 5,
                               "header_row_end": None, "header_row_text": None}]})
    assert any("坐标对须同现" in i for i in validate_d1b_rows(rows_half))
    # usage 非 None → 报错（仅未来已授权批次登记）
    rows2 = build_d1b_consumption_rows([src], unit_revision="r2")
    rows2[0]["usage"] = {"prompt_tokens": 1}
    assert any("usage 须恒 None" in i for i in validate_d1b_rows(rows2))
    # 键重复 → 报错
    rows3 = build_d1b_consumption_rows(
        [src], unit_revision="r2",
        windows_by_doc={doc: [{"block_id": 1, "sub_table": 0, "window_id": 0, "kind": "text"},
                              {"block_id": 1, "sub_table": 0, "window_id": 0, "kind": "text"}]})
    assert any("消费键重复" in i for i in validate_d1b_rows(rows3))


# ===== 105215：导出回读后两种枚举各核一次（表头字段原样保留） =====
def test_d1b_export_roundtrip_header_enums(tmp_path: Path):
    src = _d1_source()
    doc = "insurance-98408a17e7eb1dd597a9f988"
    wins = [
        {"block_id": 12, "sub_table": 0, "window_id": 0, "kind": "table",
         "header_confidence": "confirmed_by_separator",
         "header_row_start": 40, "header_row_end": 88,
         "header_row_text": "| 疗法 | 医院 | 次数限额 |"},
        {"block_id": 12, "sub_table": 0, "window_id": 1, "kind": "table",
         "header_confidence": "derived",
         "header_row_start": 40, "header_row_end": 88,
         "header_row_text": "| 疗法 | 医院 | 次数限额 |"},
    ]
    rows = build_d1b_consumption_rows([src], unit_revision="r2", windows_by_doc={doc: wins})
    out = tmp_path / "d1b_consumption.jsonl"
    out.write_text("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n"
                           for r in rows), encoding="utf-8", newline="\n")
    # 导出回读：两种枚举行各核一次（枚举/坐标/文本逐字原样）
    back = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    assert not validate_d1b_rows(back)
    r_conf = fetch_d1b_rows(back, doc=doc, block_id=12, sub_table=0, window_id=0)
    r_derived = fetch_d1b_rows(back, doc=doc, block_id=12, sub_table=0, window_id=1)
    assert len(r_conf) == 1 and r_conf[0]["header_confidence"] == "confirmed_by_separator"
    assert len(r_derived) == 1 and r_derived[0]["header_confidence"] == "derived"
    for r in (r_conf[0], r_derived[0]):
        assert r["header_row_start"] == 40 and r["header_row_end"] == 88
        assert r["header_row_text"] == "| 疗法 | 医院 | 次数限额 |"
        assert r["usage"] is None


def test_runner_emits_d1b_consumption(tmp_path: Path):
    s1 = run_qad7_offline([_d1_source(), _d2_source(), _d3_source()], tmp_path,
                          source_dataset_versions=VERSIONS)
    lines = (tmp_path / "d1b_consumption.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4  # doc 级展开（4 个 gold doc）
    rows = [json.loads(x) for x in lines]
    # 取键位置：行内 key 字段（doc/block_id/sub_table/window_id 四元组）
    assert all(set(json.loads(x)["key"]) == {"doc", "block_id", "sub_table", "window_id"}
               for x in lines)
    assert all(r["usage"] is None for r in rows)
    assert s1["d1b_consumption"]["rows"] == 4
    assert s1["d1b_consumption"]["keys"] == ["doc", "block_id", "sub_table", "window_id"]
    assert not s1["d1b_consumption"]["validation_issues"]
    # 实际取回：默认占位窗 (doc, 0, 0, 0) 每文档一条
    for r in rows:
        got = fetch_d1b_rows(rows, **r["key"])
        assert len(got) == 1 and got[0] is r
