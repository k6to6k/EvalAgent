"""S3 回传补正增强件回归（需求 91906）：零模型调用；原始产物零改动。

校验：0013 字符偏移复算（Unicode 码点/0 起/左闭右开/指纹一致）；0009/0010
完整响应与 usage 存在且原样补交（非候选重建）；D4 视图 v2 更正口径与摘要/
变更位置；S3 审阅结论 accepted=false 且未独立双验。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FB = REPO / "data/s2_integration/qad3_d4_s3_feedback_20261115"
D3_RUN = REPO / "data/s2_integration/qad3_selected4_real_run"
D3_BATCH = REPO / "data/s2_integration/qad3_selected4_20261115"
D4_MATS = REPO / "data/s2_integration/qad4_offline_pairs_20261115/materials.jsonl"


def jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


# ① 0013 偏移复算：text[start:end]==span、指纹与随包原文一致、口径声明齐备
def test_0013_char_offsets_recomputable() -> None:
    e = json.loads((FB / "QAD3-0013_char_offsets_enriched.json").read_text(encoding="utf-8"))
    assert e["case_id"] == "QAD3-0013" and e["original_case_id"] == "QAD3-0009"
    b = e["offset_basis"]
    assert "Unicode" in b["unit"] and "0" in b["counting"] or "zero" in b["counting"]
    assert "left-closed right-open" in b["interval"]
    corpus = {c["chunk_id"]: c for c in jl(D3_BATCH / "corpus.jsonl")}
    assert len(e["spans"]) == 2
    for sp in e["spans"]:
        chunk = corpus[sp["doc"]["chunk_id"]]
        text = chunk["text"]
        assert sp["doc"]["text_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
        assert sp["doc"]["text_sha256"] == sp["doc"]["declared_text_sha256"]
        assert text[sp["start"] : sp["end"]] == sp["span"]  # 切片等值复算
        assert sp["end"] - sp["start"] == sp["length_codepoints"] == len(sp["span"])
        assert sp["occurrences_in_text"] >= 1


# ② 0009/0010 响应核查：存在且原样（与 summary.outcomes 逐字一致，非重建）
def test_responses_present_and_verbatim() -> None:
    v = json.loads((FB / "QAD3-0009_0010_responses_verification.json").read_text(encoding="utf-8"))
    assert v["result"] == "present" and v["missing_ids"] == []
    assert "维持" in v["conclusion_on_four_responses"]  # 结论维持，未撤回
    summary = json.loads((D3_RUN / "summary.json").read_text(encoding="utf-8"))
    by_id = {o["case_id"]: o for o in summary["outcomes"]}
    assert {i["case_id"] for i in v["items"]} == {"QAD3-0009", "QAD3-0010"}
    for item in v["items"]:
        o = by_id[item["case_id"]]
        assert item["raw_response_full"] == o["raw_response_full"]  # 逐字原样
        assert item["provider_report"]["usage"] == o["provider_report"]["usage"]
        assert item["provider_report"]["finish_reason"] == "stop"
        assert "summary.json#outcomes" in item["source"]  # 来源注明
        assert "重建" in item["source"]  # 明示非重建


# ③ D4 视图 v2：更正口径 + 摘要 + 变更位置复算；原配对材料零改动
def test_d4_views_v2_correction_and_digests() -> None:
    doc = json.loads((FB / "D4_pair_views_v2.json").read_text(encoding="utf-8"))
    mats = {m["pair_id"]: m for m in jl(D4_MATS)}
    assert len(doc["views"]) == 3
    for v in doc["views"]:
        m = mats[v["pair_id"]]
        assert v["view_version"] == "v2"
        assert "删除文档内的必要证据 span" in v["correction"]  # 更正为删除 span
        assert "不是删除文档" in v["correction"]
        assert v["doc_ids_unchanged"] is True
        for k, dig in v["sufficient_digests"].items():  # 摘要与材料复算一致
            assert dig == hashlib.sha256(m["sufficient_corpus"][k].encode("utf-8")).hexdigest()
        for k, dig in v["missing_digests"].items():
            assert dig == hashlib.sha256(m["missing_corpus"][k].encode("utf-8")).hexdigest()
        for ch in v["changes"]:  # 变更位置复算
            s_text = m["sufficient_corpus"][ch["doc_id"]]
            pos = ch["position_in_sufficient"]
            assert s_text[pos["start"] : pos["end"]] == ch["removed_span"]
            assert pos["interval"].startswith("left-closed")
            assert (
                m["missing_corpus"][ch["doc_id"]] == s_text[: pos["start"]] + s_text[pos["end"] :]
            )  # 删 span 复现缺失版


# ④ S3 审阅结论：全量 accepted=false + 未独立模型双验
def test_s3_review_conclusions_not_accepted() -> None:
    c = json.loads((FB / "s3_review_conclusions.json").read_text(encoding="utf-8"))
    assert c["independent_model_dual_verification"] is False
    assert len(c["conclusions"]) == 7
    verdicts = {x["case_id"]: x["verdict"] for x in c["conclusions"]}
    assert verdicts["QAD3-0013"] == verdicts["QAD3-0010"] == verdicts["QAD3-0011"] == "两跳有效"
    assert verdicts["QAD3-0012"] == "拒绝合理"
    assert all(verdicts[f"QAD4-000{i}"] == "在给定快照内应拒答" for i in (1, 2, 3))
    for x in c["conclusions"]:
        assert x["accepted"] is False and "尚未独立模型双验" in x["note"]
    assert "pass_rate=null" in c["scope_note"]  # 不转正式 PASS


# ⑤ 原始产物零改动（本轮仅追加增强件目录）
def test_original_artifacts_untouched() -> None:
    import subprocess

    status = subprocess.run(
        [
            "git",
            "status",
            "--porcelain",
            "--",
            "data/s2_integration/qad3_selected4_real_run",
            "data/s2_integration/qad4_offline_pairs_20261115",
            "data/s2_integration/qad4_offline_run_20261115",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert status == "", status  # 原候选/材料/运行零改动
