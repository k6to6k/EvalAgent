# -*- coding: utf-8 -*-
"""109196：陈宇 149 条定版落账 + 三批冻结件影响核查（零模型调用）。

判定（附件 12955，s1-id-collision-verdict/1）：149 条一律 adopt=S1_POOL_CURRENT
（S1 池现行版权威，沿用原 doc_id）；gen_run 旧版（v2_input_97777/batch_input_96257
链）标 superseded——历史输入、坐标与审计记录原样保留（本脚本不改动任何
gen_run 文件，仅落版本账）。

步骤：
1) 逐条核对：S1 现行版全文 sha（自 S1 包按 conflict_batches 重建）==
   我方 109168 对账清单登记值；与旧 gen_run 版 sha 必须不同（冲突成立）；
2) 落账：customer-private/S2语料版本记录_149定版_109196.json（每条含
   old superseded sha / S1 current sha / 批次 / native_id）；
3) 三批冻结件影响（静态核查，不改冻结件）：
   D5 三批 specs doc ∩ 149；D1 est_plan doc ∩ 149；D3 定批 222 题的
   a/b doc ∩ 149——命中题逐条：证据锚句在 S1 现行版中的再锚定（命中与否
   +新坐标）、实际 prompt 重渲染 sha 对比；
4) 原冻结件保全快照（.preserved_109196 副本，不动原件）。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import zipfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
import sys  # noqa: E402
sys.path.insert(0, str(REPO / "src"))

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
CP = CWD / "customer-private"
ATT = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
           "/.mai_runtime/refs/files/12955_S1同ID冲突判定回执_149条_20261206.json")
S1_ZIP = CWD / "S2全量交付包_池内全部批次_给祖堃_20261206.zip"
LEDGER_109168 = next(p for p in CWD.iterdir()
                     if "同ID不同文本" in p.name and "109168" in p.name)
OUT_LEDGER = CP / "S2语料版本记录_149定版_109196.json"


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def load_old_corpus() -> dict[str, str]:
    docs: dict[str, str] = {}
    for cf in sorted(CP.glob("gen_run/v2_input_97777/*/corpus.jsonl")) + sorted(
            CP.glob("gen_run/batch_input_96257/*/corpus.jsonl")):
        for r in jl(cf):
            docs.setdefault(r["doc_id"], "")
            docs[r["doc_id"]] += r.get("text") or ""
    return docs


def load_s1_docs() -> dict[str, dict[str, str]]:
    """S1 包各批 doc → concat 文本（batch → {doc_id: text}）。"""
    out: dict[str, dict[str, str]] = {}
    with zipfile.ZipFile(S1_ZIP) as zf:
        batches = sorted({n.split("/")[1] for n in zf.namelist()
                          if n.startswith("corpus_pool/B-")})
        for b in batches:
            by_doc: dict[str, list[dict]] = {}
            for c in [json.loads(x) for x in
                      zf.read(f"corpus_pool/{b}/corpus.jsonl").decode("utf-8")
                      .splitlines() if x.strip()]:
                by_doc.setdefault(c["doc_id"], []).append(c)
            texts = {}
            for did, cs in by_doc.items():
                cs.sort(key=lambda c: (c.get("token_start") or 0, c["chunk_id"]))
                texts[did] = "".join(c.get("text") or "" for c in cs)
            out[b] = texts
    return out


def main() -> int:
    att = json.loads(ATT.read_text(encoding="utf-8"))
    judgments = att["judgments"]
    assert len(judgments) == 149
    old = load_old_corpus()
    s1 = load_s1_docs()
    mine168 = {e["doc_id"]: e for e in json.loads(
        LEDGER_109168.read_text(encoding="utf-8"))["entries"]}

    # —— 1+2) 逐条核对与落账 ——
    entries, problems = [], []
    for j in judgments:
        did = j["doc_id"]
        batches = j["conflict_batches"]
        s1_texts = {b: s1.get(b, {}).get(did) for b in batches}
        present = {b: t for b, t in s1_texts.items() if t is not None}
        if not present:
            problems.append({"doc_id": did, "issue": "S1_POOL_MISSING"})
            continue
        shas = {sha(t) for t in present.values()}
        if len(shas) != 1:
            problems.append({"doc_id": did, "issue": "S1_BATCH_TEXT_DIVERGED",
                             "batches": sorted(present)})
            continue
        s1_sha = shas.pop()
        if did not in old:
            problems.append({"doc_id": did, "issue": "OLD_GEN_RUN_MISSING"})
            continue
        old_sha = sha(old[did])
        if old_sha == s1_sha:
            problems.append({"doc_id": did, "issue": "CONFLICT_NOT_REAL(same sha)"})
            continue
        ref = mine168.get(did)
        xcheck = ref and ref["s1_text_sha256"] == s1_sha and \
            ref["old_text_sha256"] == old_sha
        entries.append({
            "doc_id": did, "native_id": j["native_id"],
            "adopt": j["adopt"], "adopt_batch": j["adopt_batch"],
            "conflict_batches": batches,
            "old_gen_run_text_sha256": old_sha,
            "old_status": "superseded（历史输入/坐标/审计保留，gen_run 文件不动）",
            "s1_current_text_sha256": s1_sha,
            "s1_current_chars": len(present[min(present)]),
            "old_chars": len(old[did]),
            "crosscheck_109168_ledger": bool(xcheck),
            "attachment_s2_verify_claim": j.get("s2_verify_concat_sha_match"),
        })
    print(f"落账 {len(entries)}/149 | 异常 {len(problems)}：{problems[:3]}")
    assert len(entries) == 149, f"应 149 全落账，异常 {len(problems)}"
    assert all(e["crosscheck_109168_ledger"] for e in entries), \
        "存在与我方 109168 清单 sha 不一致条目"
    ledger = {
        "schema_version": "s2-corpus-version-ledger/1", "demand": 109196,
        "basis": {"attachment": "12955_S1同ID冲突判定回执_149条_20261206.json",
                  "verdict_rule": att["verdict_rule"],
                  "s1_package_sha256": att["s1_package_sha256"]},
        "supersede_policy": "gen_run 旧版（v2_input_97777/batch_input_96257）标 "
                            "superseded；历史输入、坐标、审计记录原样保留；"
                            "新任务一律取 S1 现行版（沿用原 doc_id）",
        "count": 149, "entries": entries}
    OUT_LEDGER.write_text(json.dumps(ledger, ensure_ascii=False, indent=1) + "\n",
                          encoding="utf-8", newline="\n")
    print("版本账:", OUT_LEDGER)
    adopt_ids = {e["doc_id"]: e["s1_current_text_sha256"] for e in entries}
    s1_texts_all = {}
    for b, texts in s1.items():
        for did, t in texts.items():
            s1_texts_all.setdefault(did, t)

    # —— 3) 三批冻结件影响（静态） ——
    impact = {}
    # D5 三批：S1 11-20 docs
    with zipfile.ZipFile(CWD / "d5_freeze_108836.zip") as zf:
        d5_docs = {t["doc_id"] for t in
                   json.loads(zf.read("d5_freeze_108836_manifest.json"))["tasks"]}
    d5_hit = d5_docs & set(adopt_ids)
    impact["d5_batch3"] = {"docs_total": len(d5_docs), "hits": len(d5_hit),
                           "hit_doc_ids": sorted(d5_hit),
                           "note": "D5 三批语料=S1 11-20 enterprise（与冲突批次 "
                                   "11-28/29/30/12-01 无交集则零命中）"}

    # D1 批：est_plan 35 任务的 doc
    est = json.loads((Path.home() / "maifast/private_corpora/d1_batch_108836"
                      / "est_plan_108836.json").read_text(encoding="utf-8"))
    d1_rows = [r for r in est["tasks"]
               if r.get("status") == "READY_FOR_AUTHORIZATION"]
    d1_docs = {r["doc"] for r in d1_rows}
    d1_hit = d1_docs & set(adopt_ids)
    sent = set()
    tl = json.loads((Path.home() / "maifast/private_corpora/d1_batch_108836"
                     / "runs" / "task_ledger.json").read_text(encoding="utf-8"))
    for tid, e in tl["tasks"].items():
        if e.get("status") == "DONE" and (e.get("accepted") or e.get("requests_made")):
            sent.add(tid)
    impact["d1_batch"] = {"docs_total": len(d1_docs), "hits": len(d1_hit),
                          "hit_doc_ids": sorted(d1_hit),
                          "pending_unsent": ["D1R108836-T005", "D1R108836-T023",
                                             "D1R108836-T006"],
                          "sent_keep_as_is": len(sent)}

    # D3 定批 222：a/b doc 命中 → 证据再锚定 + prompt 重渲染
    with zipfile.ZipFile(CWD / "d3_batch_final_109185.zip") as zf:
        d3_tasks = json.loads(
            zf.read("d3_batch_final_109185_tasks_detail.json"))["tasks"]
    hits, rerender_changed = [], 0
    for t in d3_tasks:
        hit_sides = [side for side, did in (("a", t["doc_a_id"]),
                                            ("b", t["doc_b_id"]))
                     if did in adopt_ids]
        if not hit_sides:
            continue
        row = {"task_id": t["task_id"], "chain_id": t["chain_id"],
               "hit_sides": hit_sides,
               "doc_a": t["doc_a_id"], "doc_b": t["doc_b_id"],
               "anchors": {}, "prompt_changed": None}
        new_a = adopt_ids.get(t["doc_a_id"]) and s1_texts_all.get(t["doc_a_id"]) \
            or None
        new_b = adopt_ids.get(t["doc_b_id"]) and s1_texts_all.get(t["doc_b_id"]) \
            or None
        # 证据再锚定（S1 现行版全文中找原锚句；坐标=新文本偏移）
        for side, span, old_text_key in (
                ("a", t["a_criterion"], "doc_a_id"),
                ("b", t["b_consume"], "doc_b_id")):
            new_text = adopt_ids.get(t[old_text_key]) and \
                s1_texts_all.get(t[old_text_key])
            if not new_text:
                continue
            off = new_text.find(span)
            old_off = (old.get(t[old_text_key]) or "").find(span)
            row["anchors"][side] = {
                "anchored_in_s1_current": off >= 0,
                "offset_s1_current": off, "offset_old_gen_run": old_off,
                "span_head": span[:24]}
        # 实际 prompt 重渲染（命中侧 excerpt 换 S1 现行版窗口）
        from openkb_eval.datasets.builder.s2_generate.qad3 import (
            build_qad3_gen_prompt)

        def window(text: str, span: str, before=200, after=400, cap=900) -> str:
            i = text.find(span)
            if i < 0:
                return span
            return text[max(0, i - before):i + len(span) + after][:cap]

        ea = window(new_a, t["a_criterion"]) if (new_a and "a" in hit_sides) \
            else t["hop1_excerpt"]
        eb = window(new_b, t["b_consume"]) if (new_b and "b" in hit_sides) \
            else t["hop2_excerpt"]
        new_prompt = build_qad3_gen_prompt(t["task_id"], t["doc_a_id"], ea,
                                           t["doc_b_id"], eb)
        new_sha = hashlib.sha256(new_prompt.encode("utf-8")).hexdigest()
        row["prompt_changed"] = new_sha != t["prompt_sha256"]
        if row["prompt_changed"]:
            rerender_changed += 1
        hits.append(row)
    unanchored = [r["task_id"] for r in hits
                  if any(not v["anchored_in_s1_current"]
                         for v in r["anchors"].values())]
    impact["d3_batch"] = {
        "tasks_total": len(d3_tasks), "hit_tasks": len(hits),
        "prompt_changed": rerender_changed,
        "unanchored_in_s1_current": unanchored,
        "hits_detail": hits,
        "note": "D3 222 全部未发送（109191 阻断中）；命中题证据锚句需在 S1 现行版"
                "重锚——锚不住的链（unanchored）按 109185 复核门应退回；prompt "
                "变化题需重冻结+重新授权"}

    # —— 4) 原冻结件保全快照 ——
    snaps = []
    for src in (CWD / "d3_batch_final_109185.zip", CWD / "d1_freeze_108836.zip",
                CWD / "d5_freeze_108836.zip"):
        dst = src.with_name(src.name + ".preserved_109196")
        if not dst.exists():
            shutil.copy2(src, dst)
        snaps.append({"file": dst.name,
                      "sha256": hashlib.sha256(dst.read_bytes()).hexdigest()})
        assert hashlib.sha256(src.read_bytes()).hexdigest() == snaps[-1]["sha256"]

    report = {"ledger_count": len(entries), "problems": problems,
              "impact": {k: {kk: vv for kk, vv in v.items() if kk != "hits_detail"}
                         for k, v in impact.items()},
              "d3_hits_detail_count": len(hits),
              "preserved": snaps}
    (CP / "S2语料版本记录_149定版_109196_影响报告.json").write_text(
        json.dumps({"schema_version": "s2-version-impact/1", "demand": 109196,
                    **report, "d3_hits_detail": hits}, ensure_ascii=False,
                   indent=1) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: report[k] for k in
                      ("ledger_count", "problems")}, ensure_ascii=False))
    print("D5 命中:", impact["d5_batch3"]["hits"], "| D1 命中:",
          impact["d1_batch"]["hits"], "| D3 命中题:", impact["d3_batch"]["hit_tasks"],
          "| prompt 变化:", rerender_changed,
          "| S1 现行版锚不住:", len(unanchored))
    print("保全快照:", [s["file"] for s in snaps])
    print("影响报告:", CP / "S2语料版本记录_149定版_109196_影响报告.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
