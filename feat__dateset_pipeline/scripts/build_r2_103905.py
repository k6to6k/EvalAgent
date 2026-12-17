# -*- coding: utf-8 -*-
"""103905：组装 15 题定向修订包（零模型调用）。

输入：r1_intake/（v2b 三包中 15 题 r1 case+facts）、r2_content_103905.py（修订字典）
输出：staging r2_revision_103905/（后由 pack 脚本打 zip 并解压复验）
- 14 题 r2 单元（0173 保留 r1 单列未决）
- open_items / case_status / README / manifest / SHA256SUMS
"""
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from r2_content_103905 import REVISIONS, CASE_0173, OPEN_ITEMS, EV  # noqa: E402

R1 = HERE / "r1_intake"
STAGE = HERE / "r2_revision_103905"
( STAGE / "r2_units").mkdir(parents=True, exist_ok=True)


def sha256_text(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def canonical(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


ORDER = ["QAD1-0135", "QAD1-0138", "QAD1-0143", "QAD1-0147", "QAD1-0153", "QAD1-0156",
         "QAD1-0157", "QAD1-0160", "QAD1-0164", "QAD1-0165", "QAD1-0166", "QAD1-0173",
         "QAD1-0175", "QAD1-0185", "QAD1-0189"]

manifest_rows = []
for cid in ORDER:
    r1_row = json.loads((R1 / f"{cid}_row.json").read_text(encoding="utf-8"))["case"]
    r1_facts = json.loads((R1 / f"{cid}_facts.json").read_text(encoding="utf-8"))[cid]
    if cid == "QAD1-0173":
        manifest_rows.append({
            "case_id": cid, "severity": CASE_0173["severity"], "code": CASE_0173["code"],
            "revision": "r1-kept-open", "summary": "权威原件无法消除10次边界歧义——保留r1不冻结，单列未决（open_items.boundary_overlap_0173）",
        })
        continue
    rev = REVISIONS[cid]

    question = rev["question"] if rev.get("question") else r1_row["question"]
    paraphrases = rev["paraphrases"] if rev.get("paraphrases") else r1_row["paraphrases"]
    gold_doc_ids = list(r1_row["gold_doc_ids"]) + rev.get("gold_doc_ids_append", [])

    # facts
    if rev.get("facts") is not None:
        facts = list(rev["facts"])
        facts_op = "replaced"
    elif rev.get("facts_append"):
        facts = list(r1_facts) + list(rev["facts_append"])
        facts_op = f"kept {len(r1_facts)} + appended {len(rev['facts_append'])}"
    elif rev.get("facts_replace_idx"):
        facts = list(r1_facts)
        for idx, txt in rev["facts_replace_idx"].items():
            facts[int(idx)] = txt
        for idx in sorted(rev.get("facts_delete_idx", []), reverse=True):
            del facts[int(idx)]
        facts_op = "item-replaced"
    else:
        facts = list(r1_facts)
        facts_op = "kept"

    # spans
    act = rev["spans_action"]
    old_spans = list(r1_row["gold_spans"])
    if act == "keep":
        spans = old_spans
        spans_op = f"kept {len(spans)}"
    elif act == "append":
        spans = old_spans + rev["spans_append"]
        spans_op = f"kept {len(old_spans)} + appended {len(rev['spans_append'])}"
    elif act == "replace":
        spans = list(rev["spans_new"])
        spans_op = f"replaced {len(old_spans)} -> {len(spans)} (old kept in diff.old_spans)"
    else:
        raise ValueError(act)

    unit = {
        "schema_version": "qad1-r2-revision/1",
        "case_id": cid,
        "revision": {"rev": "r2", "base": "r1", "demand": 103905,
                     "s3_finding": {"severity": rev["severity"], "code": rev["code"]},
                     "run_dir_of_r1": None},
        "question": question,
        "paraphrases": paraphrases,
        "gold_doc_ids": gold_doc_ids,
        "gold_spans": spans,
        "verification_facts": facts,
        "diff": {
            "question": "replaced" if rev.get("question") else "kept",
            "paraphrases": "replaced" if rev.get("paraphrases") else "kept",
            "facts": facts_op,
            "gold_spans": spans_op,
            "note": rev["diff_note"],
            "old_spans": old_spans if act == "replace" else None,
        },
        "fact_bindings": [
            {"facts": "all", "evidence_file": "originals/" + e["file"], "evidence_raw_sha256": e["sha256"]}
            for e in rev["evidence"]
        ],
        "original_evidence": [
            {"file": "originals/" + e["file"], "raw_sha256": e["sha256"]} for e in rev["evidence"]
        ],
        "notes": rev.get("notes"),
        "unresolved_ref": rev.get("open_item_ref"),
        "model_calls": 0,
    }
    # r1 run 目录定位（留痕）
    trace = json.loads((R1 / f"{cid}_row.json").read_text(encoding="utf-8")).get("trace", {})
    unit["revision"]["run_dir_of_r1"] = trace.get("case_id_renumber", {}).get("original_run_dir")
    unit["recompute_digest"] = {
        "algorithm": "sha256(canonical_json({question, paraphrases, verification_facts, gold_spans, gold_doc_ids}))",
        "digest": sha256_text(canonical({
            "question": question, "paraphrases": paraphrases, "verification_facts": facts,
            "gold_spans": spans, "gold_doc_ids": gold_doc_ids})),
    }
    (STAGE / "r2_units" / f"{cid}.json").write_text(
        json.dumps(unit, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    manifest_rows.append({
        "case_id": cid, "severity": rev["severity"], "code": rev["code"], "revision": "r2",
        "facts": facts_op, "gold_spans": spans_op,
        "question": "replaced" if rev.get("question") else "kept",
        "unresolved_ref": rev.get("open_item_ref"),
    })

# ---- 包级文件 ----
now = datetime.now(timezone.utc).isoformat()
case_status = {
    "schema_version": "qad1-103905-case-status/1",
    "demand": 103905,
    "generated_at": now,
    "scope": "S3 离线复核点名 15 题；其余 57 题沿用本轮审阅结论，不改动",
    "r2_count": 14,
    "r1_kept_open": ["QAD1-0173"],
    "status": "testing-diagnostic（72 题整体保持 is_test_output=true，正式 PASS=0，validation_id=0）",
    "cases": manifest_rows,
}
(STAGE / "case_status_103905.json").write_text(
    json.dumps(case_status, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")

(STAGE / "open_items_103905.json").write_text(
    json.dumps({"schema_version": "qad1-103905-open-items/1", "generated_at": now,
                "items": OPEN_ITEMS, "note_0173_detail": CASE_0173},
               ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")

readme = f"""# QA-D1 103493 批次 S3 定向修订包（103905）

- 范围：仅 S3 离线复核点名的 15 题（6 阻断 + 9 定向）；其余 57 题沿用本轮审阅结论，未改动。
- 产出：14 题 r2 修订单元（r2_units/）+ 1 题保留 r1 单列未决（QAD1-0173，边界歧义待来源负责人确认，确认前不冻结）。
- 零模型调用：全部修订依据 B-2026-11-25_r1 受控原件包逐字人工核对（fact_bindings.original_evidence 登记原件相对路径与 raw_sha256）。
- 每题 r2 单元含：新题面/改写、verification_facts、gold_spans、与 r1 的修订差异（diff，含被替换的旧 span 留痕）、答案点与原件绑定、可复算摘要（recompute_digest=sha256(canonical(question+paraphrases+facts+spans+doc_ids))）。
- 未决单列（open_items_103905.json）：0173 十次边界、0189 基因检测比例可疑、0185 原文语序冗余、0165 受控原件条款区段"月交"字样系统性缺失（r2 已按同原件 FAQ 交叉印证补齐）。
- 五份补交文件见 five_files_supplement/（v2b 三包均未实际包含，本次原样补交并附 SHA 与对应关系）。
- 72 题整体保持测试诊断状态：is_test_output=true、正式 PASS=0、validation_id=0。
- 生成时间（UTC）：{now}
"""
(STAGE / "README.md").write_text(readme, encoding="utf-8", newline="\n")

rev_manifest = {
    "schema_version": "qad1-103905-revision-manifest/1",
    "demand": 103905, "generated_at": now,
    "base_packages": [
        {"zip": "d1_103695_subbatch_v2_1.zip", "sha256": "ce4c29fb69d53f04a6304077648d8f7a295020d200f77cba1c001d8a3e8aec45", "cases": "QAD1-0122..0146"},
        {"zip": "d1_103695_subbatch_v2_2.zip", "sha256": "75f166625d55bb5869e9c886a95374e6a193315e12de63f7c064f54be3e593c0", "cases": "QAD1-0147..0171"},
        {"zip": "d1_103695_subbatch_v2_3.zip", "sha256": "33fb30257f2bd5a0b5382b30a87ded9ba88841a9a55fa9dcfc8821ba5722ca42", "cases": "QAD1-0172..0193"},
    ],
    "review_source": "QA-D1_103493_v2b_72题离线复核_20261202（附件12194）targeted_findings.json 15 条",
    "r2_units": sorted(p.name for p in (STAGE / "r2_units").glob("*.json")),
    "cases": manifest_rows,
    "model_calls": 0,
}
(STAGE / "revision_manifest.json").write_text(
    json.dumps(rev_manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")

print("staged:", STAGE)
print("r2 units:", len(list((STAGE / 'r2_units').glob('*.json'))), "| 0173:", "kept r1 open")
for r in manifest_rows:
    print(f"  {r['case_id']} [{r['severity'][:4]}] {r.get('revision')}: facts={r.get('facts')} spans={r.get('gold_spans')} q={r.get('question')}")
