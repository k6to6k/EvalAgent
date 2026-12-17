"""103965：BLOCK 题定向修订 r2（零模型调用；修订不计新增题数）。

两题均属「证据在授权 keep chunk 内、但 r1 所选 gold span 未覆盖」：
- QAD1-0213（run-103965-N001）：要点「保障期限为1年，不保证续保」的数字锚（1年）
  在 chunk 内紧邻 span 之后（**保障期限**：1年（**不保证续保**））→ r2 扩展 span。
- QAD1-0212（run-103965-N020）：要点「职业病、医疗事故属于责任免除条目」中
  「责任免除」分类语不在 span；chunk 内条目 10/11 之后有逐字句
  「完整除外责任以保险条款《平安产险中端医疗费用保险2026版A款》为准」→
  r2 扩展 span 并把要点分类语收敛为文档用语「除外责任」+逐字括注。

每题：保留 r1 → r2 修订（span/facts）→ presubmit R1-R11 复核须 PASS →
差异与复算摘要（coverage_map 要点↔证据映射）落 r2_units；r1 BLOCK 留痕不覆盖。
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))
BATCH = Path("/home/meta/maifast/private_corpora/d1_batch_103965")

from openkb_eval.datasets.builder.s2_generate.presubmit_review import review_case  # noqa: E402


def _load_r1(run: str) -> tuple[dict, list[str], str]:
    rd = BATCH / "runs" / run
    row = json.loads([l for l in (rd / "candidates.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()][0])
    facts = list(json.loads((rd / "verification_facts.json").read_text(encoding="utf-8"))[row["case"]["case_id"]])
    return row, facts, str(rd)


def _chunk_of(run: str) -> str:
    plan = json.loads((BATCH / "est_plan_103965.json").read_text(encoding="utf-8"))
    r = next(t for t in plan["tasks"] if f"run-103965-{t['task_id']}" == run)
    g = BATCH / r["group"]
    corpus = {json.loads(l)["chunk_id"]: json.loads(l).get("text", "")
              for l in (g / "corpus.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()}
    return "".join(corpus[c] for c in r["keep_chunks"])


def main() -> int:
    out_dir = BATCH / "r2_units"
    out_dir.mkdir(parents=True, exist_ok=True)
    units = []

    # ---- QAD1-0213：span 扩展（保障期限/续保段在 span 尾部紧邻处） ----
    row, facts, rd = _load_r1("run-103965-N001")
    chunk = _chunk_of("run-103965-N001")
    span = row["case"]["gold_spans"][0]["span"]
    assert chunk.startswith(span), "0213: r1 span 应为 chunk 前缀"
    end_mark = "（**不保证续保**）"
    cut = chunk.find(end_mark, len(span)) + len(end_mark)
    assert cut > len(end_mark), "0213: 保障期限段定位失败"
    span_r2 = chunk[:cut]
    ext = span_r2[len(span):]
    r2 = {
        "case_id": row["case"]["case_id"],
        "question": row["case"]["question"],
        "paraphrases": row["case"]["paraphrases"],
        "gold_spans": [dict(row["case"]["gold_spans"][0], span=span_r2)],
        "verification_facts": list(facts),
        "revision": {
            "kind": "span_extension", "zero_model_calls": True,
            "r1_gap": "要点[2]「保障期限为1年，不保证续保」数字锚（1,年）不在 r1 span",
            "r2_fix": f"gold span 扩展 {len(span)}→{len(span_r2)} 字，追加原文（逐字出自 keep chunk）：{ext[:120]}…",
            "facts_changed": False,
        },
    }
    units.append(("QAD1-0213", r2, row, facts, rd))

    # ---- QAD1-0212：span 扩展（条目 10/11+「完整除外责任…为准」句）+ 要点收敛 ----
    row2, facts2, rd2 = _load_r1("run-103965-N020")
    chunk2 = _chunk_of("run-103965-N020")
    span2 = row2["case"]["gold_spans"][0]["span"]
    assert chunk2.startswith(span2), "0212: r1 span 应为 chunk 前缀"
    end_mark2 = "完整除外责任以保险条款《平安产险中端医疗费用保险2026版A款》为准。"
    cut2 = chunk2.find(end_mark2, len(span2)) + len(end_mark2)
    assert cut2 > len(end_mark2), "0212: 除外责任句定位失败"
    span2_r2 = chunk2[:cut2]
    ext2 = span2_r2[len(span2):]
    old_fact = facts2[1]
    assert old_fact.startswith("职业病、医疗事故属于"), "0212: 要点[1] 形态与预期不符"
    facts2_r2 = list(facts2)
    facts2_r2[1] = (f"职业病、医疗事故属于除外责任条目（{end_mark2[:-1]}）")
    r2_2 = {
        "case_id": row2["case"]["case_id"],
        "question": row2["case"]["question"],
        "paraphrases": row2["case"]["paraphrases"],
        "gold_spans": [dict(row2["case"]["gold_spans"][0], span=span2_r2)],
        "verification_facts": facts2_r2,
        "revision": {
            "kind": "span_extension+fact_convergence", "zero_model_calls": True,
            "r1_gap": "要点[1]「…属于责任免除条目」分类语不在 r1 span（LCS 8<9）",
            "r2_fix": f"gold span 扩展 {len(span2)}→{len(span2_r2)} 字（条目10/11+逐字句「{end_mark2[:-1]}」）；"
                      "要点分类语收敛为文档用语「除外责任」并附逐字括注（原文在 keep chunk 内）",
            "facts_changed": True,
            "fact_diff": [{"idx": 1, "r1": old_fact, "r2": facts2_r2[1]}],
        },
    }
    units.append(("QAD1-0212", r2_2, row2, facts2, rd2))

    manifest = {"schema_version": "qad1-103965-r2/1", "demand": 103965,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "model_calls": 0, "units": []}
    for cid, unit, r1_row, r1_facts, rd in units:
        rv = review_case(
            case_id=cid, question=unit["question"], paraphrases=unit["paraphrases"],
            facts=unit["verification_facts"], gold_spans=unit["gold_spans"])
        record = rv.to_record()
        assert rv.disposition == "PASS", f"{cid}: r2 复核未过 {record['findings']}"
        digest = hashlib.sha256(json.dumps(
            {"question": unit["question"], "facts": unit["verification_facts"],
             "spans": [s["span"] for s in unit["gold_spans"]]},
            ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        unit["presubmit_r2"] = record
        unit["recompute_digest_sha256"] = digest
        (out_dir / f"{cid}.json").write_text(
            json.dumps(unit, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
        manifest["units"].append({
            "case_id": cid, "run": rd.split("runs/")[-1],
            "r1_disposition": "BLOCK", "r2_disposition": "PASS",
            "kind": unit["revision"]["kind"], "digest": digest,
        })
        print(f"{cid}: r1 BLOCK → r2 PASS | {unit['revision']['kind']} | digest={digest[:16]}…")
    (BATCH / "r2_revision_103965.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print("r2 清单:", BATCH / "r2_revision_103965.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
