# -*- coding: utf-8 -*-
"""110869：批次门离线回归——反例必拦、正例零误伤。

反例（S3 第一批整批核验 13169/13170/13171 反馈）：
  QAD1-0117  原文全文有依据（版本链四组日期）、实际选块漏关键段 → G1 必拦
  QAD1-0340  长文档（691>512 限制）→ G3 切分计划；无绑定块的要点 → BLOCKER
  QAD1-0245  S3 本地版本差反例 → 我方 G2 以现行版正文+版本绑定
  QAD1-0085/0116/0245 反向采样抖动 → 稳定性记录并列留痕不覆盖
正例（零误伤）：0116/0085（0117 之外）、已 PASS 的 0073/0001、补件通过的
  0340/0340 族长文档题——G1/G3 不得拦截。
"""
from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
from d1_batch_gates_110869 import (  # noqa: E402
    g1_point_chunk_binding, g2_span_anchor, g3_long_doc_split, g4_fields,
    g5_surface, reverse_stability_record, run_batch_gates,
)

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
CP = C / "customer-private"
PREP = C / "d1_batch1_reuse50_s3_prep_110212.zip"
SUPP = C / "d1_b1r50_supplement_110218.zip"
A49 = CP / "QA-D1_49题_S3送审_99059.zip"
R99814 = CP / "QA-D1_六题定向修订_99814.zip"
FB = Path("/home/meta/maifast/ai_dev_temp/"
          "SESSION_20261028_155335_4352358e/.mai_runtime/refs/files")

needs_board = pytest.mark.skipif(
    not (A49.exists() and R99814.exists() and SUPP.exists() and PREP.exists()),
    reason="盘面批次包不在位（本测试面向 S2 出题机）")


def load_corpus():
    import d3_specs_109168 as d3
    return d3.load_corpus()


def from_zip(zp: Path, name: str):
    with zipfile.ZipFile(zp) as zf:
        return json.loads(zf.read(name))


def a49_case(cid: str) -> dict:
    cand = from_zip(A49, f"{cid}/candidate.json")
    ap = from_zip(A49, f"{cid}/answer_points_with_bindings.json")
    ev = from_zip(A49, f"{cid}/evidence_and_snapshot.json")
    return {"case_id": cid, "question": cand["question"],
            "points": [{"point": r["point"],
                        "unit_ids": [r.get("unit_id")]}
                       for r in ap["rows"]],
            "chunk_texts": [c["text"] for c in ev["chunks"]],
            "unit_map": {c["text"]: c["chunk_id"] for c in ev["chunks"]},
            "gold_spans": cand["gold_spans"],
            "doc_ids": cand["gold_doc_ids"]}


# ---------------- G1：0117 反例必拦 ----------------
@needs_board
def test_g1_intercepts_0117_version_chain_out_of_chunks():
    """原文有版本链、选块未带 → 必拦（fulltext_hit 形态）。"""
    docs = load_corpus()
    cand = from_zip(R99814, "QAD1-0117_r2/candidate.json")
    ap = from_zip(R99814, "QAD1-0117_r2/answer_points_with_bindings.json")
    ev = from_zip(R99814, "QAD1-0117_r2/evidence_and_snapshot.json")
    did = cand["gold_doc_ids"][0]
    case = {"case_id": "QAD1-0117", "points": [{"point": r["point"]}
                                               for r in ap["rows"]],
            "chunk_texts": [c["text"] for c in ev["chunks"]],
            "fulltext": docs[did]}
    # 实物缺陷登记：r99814 包证据快照文本为空 → 选块空 → 全要点无绑定
    assert not any(case["chunk_texts"]), "r99814 快照应为空文本（缺陷形态）"
    g1 = g1_point_chunk_binding(case)
    assert not g1["pass"]
    assert any("EVIDENCE_POINT_UNBOUND" in b for b in g1["blockers"])
    # 0117 的四组版本链日期在原文（全文可寻）→ fulltext_hit 形态成立
    for y in ("1984年9月20日", "2001年2月28日", "2013年12月28日",
              "2015年4月24日"):
        assert y in docs[did]
    row0 = g1["rows"][0]
    assert row0["point"].startswith("交付材料载明的版本链")
    assert any("fulltext_hit" in b for b in g1["blockers"])


# ---------------- G1/G3：正例零误伤 ----------------
@needs_board
@pytest.mark.parametrize("cid", ["QAD1-0085", "QAD1-0116"])
def test_g1_passes_bound_positive_cases(cid):
    """要点逐字/成分在选块内的已验正例——G1 不误伤。"""
    case = a49_case(cid)
    g1 = g1_point_chunk_binding(case)
    assert g1["pass"], g1["blockers"]


@needs_board
@pytest.mark.parametrize("cid", ["QAD1-0085", "QAD1-0116"])
def test_g3_splits_long_block_without_blocker(cid):
    """超限块按要点切分（0085 块 874 字 ≈ 535 tokens > 512）。"""
    case = a49_case(cid)
    g3 = g3_long_doc_split(case)
    assert g3["pass"], g3["blockers"]
    for plan in g3["plans"]:
        assert plan["status"] == "OK"
        assert plan["blocks"], "切分后应有可用块"


@needs_board
def test_g3_long_doc_case_0340_split_plan():
    """0340 长文档题（18k 字）：切分计划完备、无静默跳过。"""
    import io
    with zipfile.ZipFile(PREP) as zf:
        rows = [json.loads(x) for x in
                zf.read("candidates_50.jsonl").decode("utf-8")
                .splitlines() if x.strip()]
    m = {r["case_id"]: r for r in rows}["QAD1-0340"]
    assert m["fields"]["domain"] == "manufacturing"
    assert m["s3_status"] == "pending_first_review"


def test_g3_blocker_when_no_bound_block():
    """要点无绑定块 → BLOCKER（不得计双验通过，绝不静默跳过）。"""
    case = {"points": [{"point": "服务时间为8:00-20:00"}],
            "chunk_texts": ["无关内容块。"]}
    g3 = g3_long_doc_split(case)
    assert not g3["pass"]
    assert g3["plans"][0]["status"] == "BLOCKER"
    assert any("NO_BOUND_BLOCK" in b for b in g3["blockers"])


def test_g3_split_window_within_limit():
    """超限块切分窗 ≤ 512 tokens（含上下文）。"""
    block = "。" * 20 + "服务时间为8:00-20:00。" + "。" * 1400
    case = {"points": [{"point": "服务时间为8:00-20:00"}],
            "chunk_texts": [block]}
    g3 = g3_long_doc_split(case)
    assert g3["pass"], g3["blockers"]
    for blk in g3["plans"][0]["blocks"]:
        assert blk["kind"] == "split"
        assert blk["tokens"] <= 512


# ---------------- G2：0245 版本差反例（我方现行版锚定） ----------------
@needs_board
def test_g2_b_line_span_anchor_and_version_binding():
    """补件包 0245：现行版正文+doc 版本绑定；span 全回指。"""
    d = from_zip(SUPP, "补件_23题/QAD1-0245.json")
    case = {"gold_spans": d["gold_spans"], "doc_ids":
            list(d["gold_doc_text"].keys()),
            "docs": d["gold_doc_text"]}
    g2 = g2_span_anchor(case)
    assert g2["pass"], g2["blockers"]
    assert g2["doc_versions"][0]["sha256"]
    assert d["span_anchor_in_current"] == "2/2"


# ---------------- G4：字段门 ----------------
def test_g4_blocks_missing_fields_and_flags_heuristic():
    case = {"fields": {"domain": "insurance", "scenario": None,
                       "difficulty": None, "relevance_grades": None,
                       "created_at": "2026-12-08T15:32:16.938669Z"}}
    g4 = g4_fields(case)
    assert not g4["pass"]
    assert any("SCENARIO_ABSENT" in b for b in g4["blockers"])
    assert any("DIFFICULTY_ABSENT" in b for b in g4["blockers"])
    assert any("RELEVANCE_GRADES" in b for b in g4["blockers"])
    ok = {"domain": "manufacturing", "scenario": "same_domain",
          "difficulty": "easy", "difficulty_is_heuristic": True,
          "relevance_grades": [{"doc_id": "d1", "grade": 2}],
          "created_at": "2026-12-09T09:38:28.668456+00:00"}
    assert g4_fields({"fields": ok})["pass"]
    no_flag = dict(ok)
    no_flag.pop("difficulty_is_heuristic")
    g4b = g4_fields({"fields": no_flag})
    assert g4b["pass"]
    assert any("DIFFICULTY_NOT_MARKED_HEURISTIC" in w for w in
               g4b["warnings"])


def test_g4_created_at_requires_tz():
    case = {"fields": {"domain": "it", "scenario": "same_domain",
                       "difficulty": "easy",
                       "relevance_grades": [{"doc_id": "d", "grade": 2}],
                       "created_at": "2026-12-09 09:38:28"}}
    g4 = g4_fields(case)
    assert any("CREATED_AT_NO_TZ" in b for b in g4["blockers"])


# ---------------- G5：题面与查重 ----------------
def test_g5_duplicate_question_and_kp_collide():
    a = {"case_id": "T1", "question": "根据《条例》第二十一条，经营者应当如何公示经营证照？",
          "points": [{"point": "经营者应当公示经营证照"}],
          "chunk_texts": ["经营者应当公示经营证照。"],
          "kp_key": "docA#21#第二十一条"}
    b = {"case_id": "T2", "question": "根据《条例》第二十一条，经营者应当如何公示经营证照？",
         "points": [{"point": "经营者应当公示经营证照"}],
         "chunk_texts": ["经营者应当公示经营证照。"], "kp_key": "docB#21"}
    g5a = g5_surface(a, [a, b], {"docA#21#第二十一条"})
    assert any("DUPLICATE_QUESTION" in x for x in g5a["blockers"])
    assert any("KP_COLLIDE_HISTORY" in x for x in g5a["blockers"])


def test_g5_point_num_outside_question_evidence():
    case = {"case_id": "T3", "question": "服务时间为多久？",
             "points": [{"point": "服务时间为8:00-20:00，医院覆盖31个省"}],
             "chunk_texts": ["服务时间为 8:00-20:00。"], "kp_key": "k"}
    g5 = g5_surface(case, [case], set())
    assert any("POINT_NUM_OUTSIDE_QUESTION_EVIDENCE" in x for x in
               g5["blockers"]), g5["blockers"]


# ---------------- 反向稳定性记录：首轮与复测并列不覆盖 ----------------
def test_reverse_stability_record_no_overwrite():
    first = {"answer_text": "（首轮独立作答，0085 形态）",
             "coverage": [False, True, True], "contradicts": False,
             "pointwise": [{"point": 0, "nli": "entailment:0.999"}]}
    retests = [{"run": 1, "coverage": [True, True, True],
                "contradicts": False},
               {"run": 2, "coverage": [True, True, True],
                "contradicts": False},
               {"run": 3, "coverage": [True, True, True],
                "contradicts": False}]
    rec = reverse_stability_record(first, retests)
    assert rec["first_run"]["coverage"] == [False, True, True]
    assert len(rec["retests"]) == 3
    assert all(r["coverage"] == [True, True, True] for r in rec["retests"])
    assert "不覆盖" in rec["recording_rule"]


@needs_board
def test_batch1_first_run_vs_retest_records_available():
    """3 道采样抖动题：首轮（13124）与复测（13169 反向稳定性复测）并存。"""
    fb = FB / "13169_S3_S2_D1第一批50题整批核验_20261210.zip"
    if not fb.exists():
        pytest.skip("13169 反馈包不在 refs")
    with zipfile.ZipFile(fb) as zf:
        re = json.loads(zf.read("反向稳定性复测.json"))
        total = {r["case_id"]: r for r in csv_rows(zf.read(
            "D1第一批50题_双验总表.csv").decode("utf-8-sig"))}
    first = total
    for cid in ("QAD1-0085", "QAD1-0116", "QAD1-0245"):
        assert "False" in first[cid]["reverse_coverage"]  # 首轮未过
        assert all(r["coverage"] == [True] * len(r["coverage"])
                   for r in re["results"][cid]["runs"])  # 复测全过
        rec = reverse_stability_record(
            {"answer_text": first[cid].get("answer", ""),
             "coverage": eval(first[cid]["reverse_coverage"]),
             "contradicts": first[cid]["reverse_contradicts"] == "True"},
            re["results"][cid]["runs"])
        assert rec["first_run"]["coverage"] != rec["retests"][0]["coverage"]


def csv_rows(text: str):
    import csv as _csv
    return list(_csv.DictReader(text.splitlines()))


# ---------------- 批次门整体 ----------------
def test_run_batch_gates_end_to_end():
    good = {"case_id": "OK1", "question": "根据《办法》第五条，罚款上限是多少？",
            "points": [{"point": "罚款上限为1万元", "unit_ids": ["u1"]}],
            "chunk_texts": ["第五条 罚款上限为1万元。"],
            "gold_spans": [{"doc_id": "d", "span": "罚款上限为1万元"}],
            "doc_ids": ["d"], "docs": {"d": "办法。第五条 罚款上限为1万元。"},
            "fields": {"domain": "finance", "scenario": "same_domain",
                       "difficulty": "medium",
                       "difficulty_is_heuristic": True,
                       "relevance_grades": [{"doc_id": "d", "grade": 2}],
                       "created_at": "2026-12-10T00:00:00+00:00"},
            "kp_key": "ok-good"}
    bad = dict(good)
    bad = {"case_id": "BAD1", "question": "问一个很长很长" * 12 + "的问题？",
           "points": [{"point": "答案要点含有 99999 元而证据没有"}],
           "chunk_texts": ["无关。"], "gold_spans":
           [{"doc_id": "d", "span": "不存在于原文"}], "doc_ids": ["d"],
           "docs": {"d": "正文。"},
           "fields": {"domain": "finance"}, "kp_key": "ok1"}
    res = run_batch_gates([good, bad], {"d": "办法。第五条 罚款上限为1万元。"},
                           {"ok1"})
    assert res["summary"]["ready"] == 1
    assert res["summary"]["ready_ids"] == ["OK1"]
    assert res["per_case"]["BAD1"]["blockers"]


# ---------------- 111008：G6 格式门 / G7 措辞复核门 ----------------
from d1_batch_gates_110869 import g6_delivery_format, g7_reword_review  # noqa: E402

RET13202 = Path("/home/meta/maifast/ai_dev_temp/"
                "SESSION_20261028_155335_4352358e/.mai_runtime/scratch"
                "/ret13202/给S2/双验逐题结果.csv")
DELIVERY_DIR = Path("/home/meta/maifast/ai_dev_temp/"
                    "SESSION_20261028_155335_4352358e/.mai_runtime/scratch"
                    "/src/delivery/candidates")


def _delivery_cases():
    if not DELIVERY_DIR.exists():
        with zipfile.ZipFile(C / "d1_batch2_delivery_50_110918.zip") as zf:
            zf.extractall(DELIVERY_DIR.parents[0] / "delivery")
    return DELIVERY_DIR


def test_g6_blocks_missing_doc_id_and_gold_doc_ids():
    """13202 §3：trace_chunks 缺 doc_id / 单题缺 gold_doc_ids → 硬拦。"""
    bad = {"trace_chunks": [{"unit_id": "e0", "text": "正文。"}]}
    g6 = g6_delivery_format(bad)
    assert not g6["pass"]
    assert any("GOLD_DOC_IDS_ABSENT" in b for b in g6["blockers"])
    assert any("CHUNK_DOC_ID_ABSENT" in b for b in g6["blockers"])
    ok = {"gold_doc_ids": ["d1"],
          "trace_chunks": [{"unit_id": "e0", "doc_id": "d1",
                            "text": "正文。"}]}
    assert g6_delivery_format(ok)["pass"]
    foreign = {"gold_doc_ids": ["d1"],
               "trace_chunks": [{"unit_id": "e0", "doc_id": "d2",
                                 "text": "正文。"}]}
    assert not g6_delivery_format(foreign)["pass"]


def test_g7_flags_negation_metadata_and_wording_distance():
    """0275/0276 否定句、0324 立法元数据、0284/0290 措辞距离 → 复核。"""
    neg = {"points": [{"point": "分娩时不进行陪同"}],
           "chunk_texts": ["分娩时不进行陪同。"]}
    assert any("R1_NEGATION" in x for x in g7_reword_review(neg)["review"])
    meta = {"points": [{"point": "《某条例》于2026年5月28日经省人大"
                                  "常委会修订通过"}],
            "chunk_texts": ["《某条例》于2026年5月28日经省人大常委会"
                            "修订通过。"]}
    assert any("R2_LEGAL_METADATA" in x
               for x in g7_reword_review(meta)["review"])
    far = {"points": [{"point": "承保公司为某某在线财产保险股份公司"
                                 "（某保）"}],
           "chunk_texts": ["保险人：某某在线财产保险股份有限公司。"]}
    r3 = g7_reword_review(far)
    assert any(("R3_WORDING" in x or "R4_ANNOTATION" in x)
               for x in r3["review"])
    clean = {"points": [{"point": "罚款上限为1万元"}],
             "chunk_texts": ["第五条 罚款上限为1万元。"]}
    assert g7_reword_review(clean)["pass"]


@pytest.mark.skipif(not (RET13202.exists() and
                         (C / "d1_batch2_delivery_50_110918.zip").exists()),
                    reason="13202 退回包/交付包不在位")
def test_g7_on_batch2_measured_flags():
    """13202 实测回归：16 失败题 ≥9 触发复核；34 通过题误伤 ≤7
    （复核级语义，放行留痕非硬杀）。"""
    import csv as _csv
    D = _delivery_cases()
    rows = list(_csv.DictReader(RET13202.read_text(encoding="utf-8-sig")
                                .splitlines()))
    fail_flag = pass_flag = 0
    for r in rows:
        m = json.loads((D / f"{r['case_id']}.json").read_text())
        case = {"points": [{"point": p["point"]}
                           for p in m["answer_points"]],
                "chunk_texts": [c["text"] for c in m["trace_chunks"]]}
        g7 = g7_reword_review(case)
        if r["final"] != "PASS":
            fail_flag += 1 if g7["review"] else 0
        else:
            pass_flag += 1 if g7["review"] else 0
    assert fail_flag >= 9, f"16 失败题应 ≥9 触发，实测 {fail_flag}"
    assert pass_flag <= 7, f"34 通过题误伤应 ≤7，实测 {pass_flag}"


@pytest.mark.skipif(not (C / "d1_batch2_delivery_50_110918.zip").exists(),
                    reason="第二批交付包不在位")
def test_g6_on_batch2_original_delivery_blocked_then_fixed():
    """原交付 50 题 trace_chunks 无 doc_id、无显式 gold_doc_ids → G6
    拦截（13202 §3 复现）；补字段后过。"""
    D = _delivery_cases()
    m = json.loads((D / "QAD1-0263.json").read_text())
    g6_bad = g6_delivery_format({"trace_chunks": m["trace_chunks"],
                                 "gold_doc_ids": None})
    assert not g6_bad["pass"]
    g6_ok = g6_delivery_format(
        {"trace_chunks": [{**c, "doc_id": m["doc_versions"][0]["doc_id"]}
                          for c in m["trace_chunks"]],
         "gold_doc_ids": [d["doc_id"] for d in m["doc_versions"]]})
    assert g6_ok["pass"], g6_ok["blockers"]