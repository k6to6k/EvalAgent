"""S2→S4 人工审核联调 demo 包映射回归（需求 87825）：零模型调用。

核心断言：
- 契约字段与题号/题面/难度/答案草案的映射保真；
- expected_refusal=false、ranking_annotations 恒空（不从 3/2 推导 0/1）；
- contexts 为授权快照 chunk 级原文，指纹=sha256(text)，多 chunk 按规则拼接；
- s3_report=null（诊断不转正）、source_type=null（不硬套枚举）、人工结论不预填；
- 数据守恒硬校验（span⊆原文 / 指纹一致 / grade∈{2,3} / 草案非空）；
- 输出通过李悦提供的 openkb.s3-s4.v2 JSON Schema（jsonschema 可选）。
"""

from __future__ import annotations

import filecmp
import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.s4_handoff import (
    CONTRACT_VERSION,
    HANDOFF_MODE,
    build_envelope,
    build_unit,
    sha256_text,
    validate_envelope,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO_ROOT / "data/s3_handover/s4_demo/source-envelope.schema.json"
DEMO_IMPORT_PATH = REPO_ROOT / "data/s3_handover/s4_demo/demo-import.example.json"


def _chunk(chunk_id: str, text: str) -> dict:
    return {
        "chunk_id": chunk_id,
        "doc_id": chunk_id.split("#")[0],
        "domain": "synthetic_semantic",
        "track": "PRIVATE",
        "text": text,
        "text_sha256": sha256_text(text),
        "provenance": {
            "kind": "authorized_snapshot",
            "license": "INTERNAL",
            "license_verified": True,
            "authorization_ref": "SYNTHETIC-SEMANTIC-DEMO",
            "classification": "synthetic",
            "snapshot_at": "2026-10-30T00:00:00Z",
            "source_url": f"synthetic://semantic-demo/{chunk_id.split('#')[0]}",
        },
    }


DOC_A = "semantic-hr-annual-leave"
DOC_B = "semantic-hr-training"
TEXT_A1 = "员工年假管理规定。入职满一年的员工，每年享受年假五天。"
TEXT_A2 = "年假须在当年内使用完毕。"
TEXT_B = "全体员工每年须完成不少于四十学时的培训。"
CHUNKS = [
    _chunk(f"{DOC_A}#c1", TEXT_A1),
    _chunk(f"{DOC_A}#c2", TEXT_A2),
    _chunk(f"{DOC_B}#c1", TEXT_B),
]


def _entry(
    case_id: str, doc: str, chunk_ids: list[str], *, batch_id: str, run_id: str | None
) -> dict:
    return {
        "case": {
            "case_id": case_id,
            "dataset_id": "QA-D1",
            "question": f"{case_id} 的题面？",
            "paraphrases": ["改写一"],
            "gold_doc_ids": [doc],
            "gold_spans": [{"doc_id": doc, "span": TEXT_A1 if doc == DOC_A else TEXT_B}],
            "relevance_grades": [{"doc_id": doc, "grade": 3}],
            "ranking_annotations": None,
            "scenario": "same_domain",
            "difficulty": "easy",
            "source": "synthetic",
            "evaluation_k": 5,
        },
        "trace": {
            "case_id": case_id,
            "seed_id": f"SEED-{case_id[-4:]}",
            "batch_id": batch_id,
            "run_id": run_id,
            "chunk_ids": chunk_ids,
            "doc_ids": [doc],
            "model_name": "GLM-5.3",
            "template_version": "0.5.0",
            "generated_at": "2026-11-07T10:00:00Z",
        },
    }


def _points(doc: str) -> list[dict]:
    span = TEXT_A1 if doc == DOC_A else TEXT_B
    return [{"point": span, "doc_id": doc, "span": span}]


def _make_run(
    tmp_path: Path, name: str, entries: list[dict], points_by_seed: dict[str, list[dict]]
) -> Path:
    run_dir = tmp_path / name
    run_dir.mkdir(parents=True)
    with open(run_dir / "candidates.jsonl", "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    with open(run_dir / "provider_calls.jsonl", "w", encoding="utf-8") as f:
        for seed_id, points in points_by_seed.items():
            f.write(
                json.dumps(
                    {
                        "seed_id": seed_id,
                        "raw_response": json.dumps(
                            {"status": "generated", "answer_points": points}, ensure_ascii=False
                        ),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    return run_dir


def _envelope(tmp_path: Path) -> dict:
    """run3 风格（单 chunk）+ run4 风格（同 doc 双 chunk）迷你双运行。"""
    corpus = tmp_path / "corpus.jsonl"
    with open(corpus, "w", encoding="utf-8") as f:
        for c in CHUNKS:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    e3 = _entry("QAD1-0015", DOC_B, [f"{DOC_B}#c1"], batch_id="input_snapshot", run_id=None)
    e4 = _entry("QAD1-0016", DOC_A, [f"{DOC_A}#c1", f"{DOC_A}#c2"], batch_id="B-X", run_id="run-x")
    run3 = _make_run(tmp_path, "run3", [e3], {e3["trace"]["seed_id"]: _points(DOC_B)})
    run4 = _make_run(tmp_path, "run4", [e4], {e4["trace"]["seed_id"]: _points(DOC_A)})
    return build_envelope(
        run_entries=[("run3", run3), ("run4", run4)],
        corpus_path=corpus,
        batch_id="B-X",
        source_revision="test@rev1",
        corpus_fingerprint={"sha256": "0" * 64},
        s3_manifest={"formal_report": None},
    )


# ① 契约字段与排序
def test_envelope_contract_fields(tmp_path: Path) -> None:
    env = _envelope(tmp_path)
    assert env["contract_version"] == CONTRACT_VERSION == "openkb.s3-s4.v2"
    assert env["mode"] == HANDOFF_MODE == "demo"
    assert env["batch_id"] == "B-X" and env["source_revision"] == "test@rev1"
    assert [u["unit_id"] for u in env["units"]] == ["QAD1-0015", "QAD1-0016"]
    assert env["s3_report"] is None


# ② 题号/题面/难度/数据集保真
def test_unit_fields_preserved(tmp_path: Path) -> None:
    env = _envelope(tmp_path)
    for u in env["units"]:
        assert u["question"] == f"{u['unit_id']} 的题面？"
        assert u["dataset"] == "QA-D1" and u["difficulty"] == "easy"
        assert u["seed_id"] == f"SEED-{u['unit_id'][-4:]}"
        assert u["evaluation_k"] == 5 and u["track"] == "PRIVATE"


# ③ 答案草案来自 provider 原始响应（非 S3/NLI 改写）
def test_answer_points_from_provider_draft(tmp_path: Path) -> None:
    env = _envelope(tmp_path)
    by_id = {u["unit_id"]: u for u in env["units"]}
    assert by_id["QAD1-0015"]["gold"]["answer_points"] == [TEXT_B]
    assert by_id["QAD1-0016"]["gold"]["answer_points"] == [TEXT_A1]


# ④ 可回答题拒答=false；ranking 空对象且不从 relevance_grades 推导
def test_refusal_false_and_ranking_not_derived(tmp_path: Path) -> None:
    env = _envelope(tmp_path)
    for u in env["units"]:
        assert u["gold"]["expected_refusal"] is False
        assert u["gold"]["absence_reason"] is None
        assert u["gold"]["ranking_annotations"] == {}
        # 不从 3/2 推导 0/1：ranking 键不得复现 gold doc
        for doc in u["gold"]["gold_doc_ids"]:
            assert doc not in u["gold"]["ranking_annotations"]
        assert set(u["gold"]["relevance_grades"]) == set(u["gold"]["gold_doc_ids"])


# ⑤ 单 chunk：原文直通 + 指纹口径 + 授权与"非完整文档"标注
def test_context_single_chunk_verbatim(tmp_path: Path) -> None:
    env = _envelope(tmp_path)
    u = env["units"][0]
    ctx = u["contexts"][0]
    assert ctx["text"] == TEXT_B and ctx["doc_id"] == DOC_B
    assert ctx["sha256"] == sha256_text(TEXT_B)
    assert ctx["license"] == "INTERNAL" and ctx["source_url"].startswith("synthetic://")
    assert ctx["acl_context"]["seed_chunks"] == [f"{DOC_B}#c1"]
    assert ctx["acl_context"]["completeness"] == "chunk_level_not_full_document"


# ⑥ 多 chunk：按 chunk_id 字典序拼接，指纹为拼接文本 sha256
def test_multi_chunk_assembly_rule(tmp_path: Path) -> None:
    env = _envelope(tmp_path)
    u = env["units"][1]
    ctx = u["contexts"][0]
    expected_text = f"{TEXT_A1}\n{TEXT_A2}"  # #c1 < #c2
    assert ctx["text"] == expected_text
    assert ctx["sha256"] == sha256_text(expected_text)
    assert u["metadata"]["context_assembly"]["mode"] == "multi_chunk_rule"
    assert u["metadata"]["context_assembly"]["seed_chunks"] == [f"{DOC_A}#c1", f"{DOC_A}#c2"]


# ⑦ 诊断不转正 + 关键声明写入 warnings
def test_s3_report_null_and_warnings(tmp_path: Path) -> None:
    env = _envelope(tmp_path)
    assert env["s3_report"] is None
    text = json.dumps(env["warnings"], ensure_ascii=False)
    for kw in [
        "未正式放行",
        "pass_rate=null",
        "ranking_annotations",
        "chunk 级原文",
        "S2 生成草案",
        "不预填",
    ]:
        assert kw in text, kw


# ⑧ source_type 不硬套枚举 + 合成来源写入 manifest
def test_source_type_null_and_manifest(tmp_path: Path) -> None:
    env = _envelope(tmp_path)
    assert all(u["source_type"] is None for u in env["units"])
    sm = json.dumps(env["source_manifest"], ensure_ascii=False)
    assert "synthetic" in sm and "不硬套枚举" in sm
    assert env["source_manifest"]["converter"]["model_calls"] == 0


# ⑨ 人工审核结论不预填：仅 pending 状态，无结论字段
def test_human_review_not_prefilled(tmp_path: Path) -> None:
    env = _envelope(tmp_path)
    for u in env["units"]:
        md = u["metadata"]
        assert md["human_review_status"] == "pending"
        assert md["is_test_output"] is True
        for banned in ("human_review", "review_conclusion", "verdict", "annotation_result"):
            assert banned not in md or md[banned] in (None, "pending"), banned


# ⑩ 数据守恒硬校验：坏数据直接拒绝，不带病出包
def test_invariants_reject_bad_data(tmp_path: Path) -> None:
    entry = _entry("QAD1-0015", DOC_B, [f"{DOC_B}#c1"], batch_id="B-X", run_id="run-x")
    good_points = _points(DOC_B)

    bad_span = json.loads(json.dumps(entry, ensure_ascii=False))
    bad_span["case"]["gold_spans"][0]["span"] = "不存在的原文片段"
    with pytest.raises(ValueError, match="不在持有原文内"):
        build_unit(bad_span, good_points, [CHUNKS[2]], "run")

    bad_fp = json.loads(json.dumps(entry, ensure_ascii=False))
    chunks_bad = [json.loads(json.dumps(CHUNKS[2]))]
    chunks_bad[0]["text_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="text_sha256"):
        build_unit(bad_fp, good_points, chunks_bad, "run")

    bad_grade = json.loads(json.dumps(entry, ensure_ascii=False))
    bad_grade["case"]["relevance_grades"] = [{"doc_id": DOC_B, "grade": 1}]
    with pytest.raises(ValueError, match="relevance_grades"):
        build_unit(bad_grade, good_points, [CHUNKS[2]], "run")

    with pytest.raises(ValueError, match="缺少答案草案"):
        build_unit(entry, [], [CHUNKS[2]], "run")


# ⑪ 接收 Schema 校验：生成包与李悦 demo 示例均通过（jsonschema 可选依赖）
def test_validate_against_received_schema(tmp_path: Path) -> None:
    jsonschema = pytest.importorskip("jsonschema")  # noqa: F841
    if not SCHEMA_PATH.exists() or not DEMO_IMPORT_PATH.exists():
        pytest.skip("接收 Schema 归档文件不存在（data/s3_handover/s4_demo/）")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert validate_envelope(_envelope(tmp_path), schema) == []
    assert validate_envelope(json.loads(DEMO_IMPORT_PATH.read_text(encoding="utf-8")), schema) == []


# ⑫ 仓库内正式 demo 包回归（存在即校验，防止后续改动破坏已交付包）
def test_repo_demo_package_still_valid() -> None:
    jsonschema = pytest.importorskip("jsonschema")  # noqa: F841
    pkg = REPO_ROOT / "data/s3_handover/s4_demo/QA-D1_B-2026-11-02_demo_20261107.json"
    if not pkg.exists():
        pytest.skip("正式 demo 包尚未生成")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    env = json.loads(pkg.read_text(encoding="utf-8"))
    assert validate_envelope(env, schema) == []
    assert len(env["units"]) == 7
    for u in env["units"]:
        assert u["gold"]["expected_refusal"] is False
        assert u["gold"]["ranking_annotations"] == {}
        for span in u["gold"]["gold_spans"]:
            ctx = next(c for c in u["contexts"] if c["doc_id"] == span["doc_id"])
            assert span["span"] in ctx["text"]


# ⑬ 归档副本 = 接收原件（Schema 未被本地改写）
def test_schema_archive_matches_source(tmp_path: Path) -> None:
    src = Path(
        "/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/refs/files"
    )
    schema_src = src / "9040_source-envelope.schema(1).json"
    if not (schema_src.exists() and SCHEMA_PATH.exists()):
        pytest.skip("refs 原件不在本环境（非生成环境运行）")
    assert filecmp.cmp(schema_src, SCHEMA_PATH, shallow=False)


# ===== 修订版 v1_r1（需求 88157：补接收记录缺件，7 题零修改）=====

R1_PATH = REPO_ROOT / "data/s3_handover/s4_demo/QA-D1_B-2026-11-02_demo_20261107_r1.json"
V1_PATH = REPO_ROOT / "data/s3_handover/s4_demo/QA-D1_B-2026-11-02_demo_20261107.json"


def _load_r1() -> dict:
    if not R1_PATH.exists():
        pytest.skip("修订版 v1_r1 尚未生成")
    return json.loads(R1_PATH.read_text(encoding="utf-8"))


# ⑭ 修订版过接收 Schema；units 与 v1 逐题一致（不修改原 7 题）
def test_r1_schema_valid_and_units_unchanged() -> None:
    jsonschema = pytest.importorskip("jsonschema")  # noqa: F841
    env = _load_r1()
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert validate_envelope(env, schema) == []
    v1 = json.loads(V1_PATH.read_text(encoding="utf-8"))
    assert env["units"] == v1["units"]
    assert env["s3_report"] is None
    assert env["source_revision"] == v1["source_revision"]  # 数据源版本未被当前 HEAD 替换
    assert env["checksums"] == v1["checksums"] and env["warnings"] == v1["warnings"]


# ⑮ 附件完整关联：实体存在、ZIP 指纹逐项匹配、版本为历史提交、覆盖 run3 与 run4_r1
def test_r1_attachments_complete_with_sha_and_versions() -> None:
    env = _load_r1()
    atts = env["source_manifest"]["s3"]["attachments"]
    kinds = {a["kind"] for a in atts}
    assert {
        "s3_diagnostic_zip_original",
        "s3_diagnostic_reports_unpacked",
        "run3_s3_conclusion_registry",
        "s2_handoff_package",
    } <= kinds
    for a in atts:
        target = REPO_ROOT / a["path"]
        assert target.exists(), a["path"]
        assert a["version_commit"], a["path"]
        if a["path"].endswith(".zip"):
            from openkb_eval.datasets.builder.s2_generate.s4_handoff import sha256_file

            assert a["sha256"] == sha256_file(target), a["path"]
        if "file_manifest" in a:
            for item in a["file_manifest"]:
                assert (target / item["file"]).exists(), f"{a['path']}/{item['file']}"
    # run3 佐证链：v0.1 登记在列，且明确"无独立题级双验 ZIP"
    run3_reg = next(a for a in atts if a["kind"] == "run3_s3_conclusion_registry")
    assert "无独立题级双验 ZIP" in run3_reg.get("note", "")
    assert env["source_manifest"]["s3"]["status"] == "diagnostic_only_not_released"


# ⑯ 发包记录：实际提交人祖堃；不代造账号/签名
def test_r1_delivery_record_sender_zukun() -> None:
    env = _load_r1()
    dr = env["source_manifest"]["delivery_record"]
    assert dr["sender"] == "祖堃"
    for banned in ("sender_account", "sender_id", "signature", "receiver_account"):
        assert banned not in dr, banned
    assert "李悦" in dr["receiver_side_note"]
    assert dr["package_versions"]["v1"]["commit"] == "487b1fb"


# ⑰ 审核范围：7 主问题/17 要点/10 span 锚点；改写排除；T0 待组长确认不自行承诺
def test_r1_review_scope_and_t0_pending() -> None:
    env = _load_r1()
    rs = env["source_manifest"]["review_scope"]
    inc = rs["included"]
    assert inc["main_questions"] == 7 and len(inc["case_ids"]) == 7
    assert inc["answer_points"] == 17 and inc["span_anchors"] == 10
    # 与 units 实测对账
    assert sum(len(u["gold"]["answer_points"]) for u in env["units"]) == 17
    assert sum(len(u["gold"]["gold_spans"]) for u in env["units"]) == 10
    assert "排除" in rs["excluded"]["paraphrases"]
    t0 = rs["formal_T0"]["scope_and_timing"]
    assert "待组长确认" in t0 and "暂缓" in t0


# ===== 修订版 v1_r2（需求 88181：run3 双验原始证据升级为 NLI复验v2 ZIP）=====

R2_PATH = REPO_ROOT / "data/s3_handover/s4_demo/QA-D1_B-2026-11-02_demo_20261107_r2.json"


def _load_r2() -> dict:
    if not R2_PATH.exists():
        pytest.skip("修订版 v1_r2 尚未生成")
    return json.loads(R2_PATH.read_text(encoding="utf-8"))


# ⑱ r2：schema 通过、7 题与 r1 一致（零修改）、修订历史保留 v1/v1_r1/v1_r2
def test_r2_schema_units_unchanged_and_history() -> None:
    jsonschema = pytest.importorskip("jsonschema")  # noqa: F841
    env = _load_r2()
    assert validate_envelope(env, json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))) == []
    assert env["units"] == _load_r1()["units"]
    assert env["s3_report"] is None
    hist = [h["version"] for h in env["source_manifest"]["revision"]["history"]]
    assert hist == ["v1", "v1_r1", "v1_r2"]
    assert env["source_manifest"]["revision"]["current"] == "v1_r2"


# ⑲ r2：run3 原始证据为 NLI复验v2 ZIP，草案降为历史登记（不再作双验原始证据）
def test_r2_run3_original_evidence_is_nli_v2_zip() -> None:
    env = _load_r2()
    s3 = env["source_manifest"]["s3"]
    atts = {a["kind"]: a for a in s3["attachments"]}
    v2 = [a for a in s3["attachments"] if "NLI复验回传_v2" in a["path"]]
    assert v2 and v2[0]["kind"] == "s3_diagnostic_zip_original"
    assert v2[0]["sha256"].startswith("0b9a92e4")
    draft = atts["run3_conclusion_draft_registry_historical"]
    assert "不再作为" in draft["covers"] or "历史登记" in draft["covers"]
    assert "NLI复验回传_v2" in s3["run3"]["original_evidence"]
    assert s3["run3"]["nli_point_passed"] == 8 and s3["run3"]["accepted"] is False
    assert s3["run3"]["pass_rate"] is None
    assert s3["status"] == "diagnostic_only_not_released"
    # run4 附件不受影响
    assert any(
        "run4_r1" in a["path"] and a["kind"] == "s3_diagnostic_zip_original"
        for a in s3["attachments"]
    )
