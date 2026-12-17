# -*- coding: utf-8 -*-
"""109545-③：81 条 accepted 候选按修订后桥接规则离线复筛 + S3 送审包。

零模型调用。复筛面（全部离线确定性）：
- 桥接消费门（109545 修订，d3_mining.bridge_consumption_verdict）：
  KEY_HYGIENE / ENUM_MENTION / SELF_SCOPED_APPLY / HOMONYM_COMPOUND；
- 证据核验（S1 定版语料）：hop1/hop2 excerpt 逐字∈现行版、重渲染 prompt
  sha==冻结指纹、题面卫生硬门、a_yields←a_criterion 支撑（同 109491 口径）；
- 通过者备 S3 送审包（deterministic，解压复验）；
- 下一批可验证新规格数：修订门后挖掘池（S1 定版语料）− 本批已消耗 220 链。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import zipfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    bridge_consumption_verdict, mine_explicit_reference_chains,
    mine_term_definition_chains)
from openkb_eval.datasets.builder.s2_generate.presubmit_review import (  # noqa: E402
    clause_supported, review_question_hygiene)
from openkb_eval.datasets.builder.s2_generate.qad3 import (  # noqa: E402
    build_qad3_gen_prompt)
from openkb_eval.datasets.builder.s2_generate.d3_mining import _key_fragments  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "d3_specs_109168", REPO / "scripts/d3_specs_109168.py")
m109168 = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("d3_specs_109168", m109168)
_spec.loader.exec_module(m109168)  # noqa: PLC2801
load_corpus = m109168.load_corpus

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
FREEZE = CWD / "d3_batch_final_109491.zip"
RUN = CWD / "customer-private/gen_run/batch_exec_d3_108836"
PACK = CWD / "qad3_s3_submission_109545.zip"
FIXED_DT = (2026, 12, 9, 0, 0, 0)


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> int:
    with zipfile.ZipFile(FREEZE) as zf:
        tasks = {t["task_id"]: t for t in json.loads(
            zf.read("d3_batch_final_109491_tasks_detail.json"))["tasks"]}
    cands = [json.loads(x) for x in
             sorted(RUN.glob("run-d3-108836-*/candidates.jsonl"))[-1]
             .read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(cands) == 81, f"accepted 候选应 81，实际 {len(cands)}"
    docs = load_corpus()
    assert len(docs) == 1023

    kept, culled = [], []
    for row in cands:
        tid = row["trace"]["task_id"]
        t = tasks[tid]
        reasons: list[str] = []
        v = bridge_consumption_verdict(t["bridge_key"], t["a_criterion"],
                                       t["b_consume"])
        reasons += v["reasons"]
        a_text, b_text = docs.get(t["doc_a_id"], ""), docs.get(t["doc_b_id"], "")
        if t["hop1_excerpt"] not in a_text or t["hop2_excerpt"] not in b_text:
            reasons.append("EVIDENCE_ANCHOR")
        if sha(build_qad3_gen_prompt(tid, t["doc_a_id"], t["hop1_excerpt"],
                                     t["doc_b_id"], t["hop2_excerpt"])) \
                != t["prompt_sha256"]:
            reasons.append("PROMPT_FINGERPRINT")
        for f in review_question_hygiene(t["question"]):
            if f.severity in ("hard", "BLOCK"):
                reasons.append(f.code)
        for frag in _key_fragments(t["b_consume"]):
            if frag and frag in t["question"]:
                reasons.append("HOP2_FRAGMENT_LEAK")
                break
        sup = clause_supported(t["a_yields"], t["a_criterion"],
                               re.sub(r"[\s\*|#>`]+", "", t["a_criterion"]))
        if not sup["supported"]:
            reasons.append("HOP1_CONCLUSION_UNSUPPORTED")
        (kept if not reasons else culled).append(
            {"case_id": row["case"]["case_id"], "task_id": tid,
             "chain_id": t["chain_id"], "reasons": reasons})
    print(f"复筛：81 → 保留 {len(kept)}｜淘汰 {len(culled)}")
    print("淘汰原因：", Counter(r for c in culled for r in c["reasons"]))
    for c in culled:
        print("  ✗", c["task_id"], c["case_id"], c["reasons"])
    uniq_chains = {c["chain_id"] for c in kept}
    print(f"独立链数：{len(uniq_chains)}")

    # —— S3 送审包 ——
    kept_ids = {c["case_id"] for c in kept}
    out_rows = [r for r in cands if r["case"]["case_id"] in kept_ids]
    members: dict[str, str] = {}
    for row in out_rows:
        tid = row["trace"]["task_id"]
        t = tasks[tid]
        members[f"context_snapshots/{row['case']['case_id']}.snapshot.txt"] = (
            f"[hop1|{t['doc_a_id']}]\n{t['hop1_excerpt']}\n\n"
            f"[hop2|{t['doc_b_id']}]\n{t['hop2_excerpt']}\n")
    members["candidates.jsonl"] = "\n".join(
        json.dumps(r, ensure_ascii=False) for r in
        sorted(out_rows, key=lambda r: r["case"]["case_id"])) + "\n"
    rescreen = {
        "schema_version": "qad3-109545-rescreen/1", "demand": 109545,
        "model_calls": 0, "input_candidates": 81,
        "kept": len(kept), "culled": len(culled),
        "independent_chains": len(uniq_chains),
        "gate": "bridge_consumption_verdict（109545）+ 证据核验（S1 定版锚定/"
                "prompt 指纹/卫生硬门/泄露/支撑）",
        "culled_detail": culled,
        "confirmed_examples": {
            "negatives": ["T104(SELF_SCOPED_APPLY)", "T098(KEY_HYGIENE)",
                          "T005(HOMONYM_COMPOUND)", "T212(ENUM_MENTION)",
                          "T193(ENUM_MENTION)"],
            "positives": ["T190", "T124", "T161", "T219"],
            "note": "T212（模型拒答）与 T217（模型通过）同段 consume——模型边界"
                    "不稳定，确定性门按形态一致拦截"},
    }
    members["rescreen_report_109545.json"] = json.dumps(
        rescreen, ensure_ascii=False, indent=1)

    # —— 下一批可验证新规格数（修订门后挖掘池 − 已消耗 220 链）——
    ref_chains = mine_explicit_reference_chains(docs)
    def_chains = mine_term_definition_chains(docs)
    pool_ids = {c.chain_id for c in ref_chains} | {c.chain_id for c in def_chains}
    consumed = {t["chain_id"] for t in tasks.values()}
    next_specs = len(pool_ids - consumed)
    pool_stat = {
        "explicit_reference": len(ref_chains),
        "term_definition_gated": len(def_chains),
        "pool_total": len(pool_ids),
        "consumed_220": len(pool_ids & consumed),
        "next_batch_specs_available": next_specs,
        "corpus": "S1 定版（版本账感知，1023 docs）",
        "note": "下一批规格等单独授权后经复核门成批",
    }
    members["next_batch_pool_109545.json"] = json.dumps(
        pool_stat, ensure_ascii=False, indent=1)

    batch_report = {
        "schema_version": "qad3-109514-batch-report/1", "demand": 109545,
        "basis": "109514 D3 220 题执行（220 调用/346,314 tokens/零补试）→ "
                 "81 accepted → 109545 桥接规则复筛",
        "候选数量": len(out_rows),
        "题号段": "accepted 候选原号保留（QAD3-0029..0248 内散布；淘汰 5 题号"
                 "不回填）",
        "independent_chains": len(uniq_chains),
        "rescreen": "rescreen_report_109545.json（桥接门四形态+证据核验）",
        "usage": "本包构建零模型调用",
    }
    members["batch_report_109545.json"] = json.dumps(
        batch_report, ensure_ascii=False, indent=1)
    members["README.md"] = (
        "# 109545：QA-D3 108836 批 S3 送审包（81 accepted 复筛后）\n\n"
        f"- 109514 执行终态：220/220 调用、Σusage 346,314、零补试；accepted 81。\n"
        f"- 109545 修订桥接消费门后复筛：保留 {len(kept)}、淘汰 {len(culled)}"
        "（典型原因：ENUM_MENTION 枚举成员式提及、KEY_HYGIENE 桥键残缺、"
        "SELF_SCOPED_APPLY 自指适用；详见 rescreen_report_109545.json）。\n"
        f"- 独立链数 {len(uniq_chains)}；每候选附 hop1/hop2 实发上下文快照。\n"
        "- 下一批可验证新规格：见 next_batch_pool_109545.json（等单独授权）。\n")

    PACK.write_bytes(b"")
    with zipfile.ZipFile(PACK, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zi = zipfile.ZipInfo(name, date_time=FIXED_DT)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zi = zipfile.ZipInfo("SHA256SUMS.txt", date_time=FIXED_DT)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(zi, sums)
    with zipfile.ZipFile(PACK) as zf:
        bad_names = [n for n in zf.namelist() if not n.endswith("/")]
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in bad_names if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
        rows = [json.loads(x) for x in
                zf.read("candidates.jsonl").decode("utf-8").splitlines() if x.strip()]
        assert len(rows) == len(kept)
        n_snap = sum(1 for n in zf.namelist() if n.startswith("context_snapshots/"))
        assert n_snap == len(kept)
    full = sha_b(PACK.read_bytes())
    print(f"\n送审包：{PACK}")
    print(f"完整 SHA-256：{full}")
    print(f"候选 {len(kept)}｜独立链 {len(uniq_chains)}｜快照 {n_snap}｜"
          f"总成员 {len(members) + 1}")
    print("下一批池：", json.dumps(pool_stat, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
