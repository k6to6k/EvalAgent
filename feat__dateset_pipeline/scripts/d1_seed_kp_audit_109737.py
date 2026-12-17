# -*- coding: utf-8 -*-
"""109737：D1 262 道候选种子溯源 + 逐颗剩余考点盘点（零模型调用，v2）。

v2 修订（对 v1 的两处口径修正）：
- 副本合并：同 case_id 多副本（登记副本 vs 运行侧副本）取含 seed_id 的
  trace，chunk_ids 取并集——98689 登记副本缺 seed 不再误判无源；
- 已考粒度：以 gold_spans 证据文本定位所在 chunk（归一化包含）为准；
  trace.chunk_ids ≤2 时视为单证据直载；103965 N### 行用 est target/keep。
  上下文 chunk（多 chunk 行）不再整体计为已考。

口径：
- 可追溯：case→seed_id ∈ 种子索引（盘面队列 + S1 池包）；
- 材料可定位：seed_id 有值但无队列行（早期实验批 S2-EXP），按 chunk doc 归材料；
- 同材料异 seed：不同 seed_id 绑定同一 doc_id；
- 剩余可用考点：种子 chunk ①现行版归一化锚定 ②未被任何候选证据覆盖
  ③实质门（len≥200 且 ≥2 类实质标记）④考点差异门（第X条+数值单位片段
  不与全局已考片段集重复）。
"""
from __future__ import annotations

import importlib.util as iu
import json
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
ROOT = Path.home() / "maifast/private_corpora"
POOL_ZIP = C / "S2全量交付包_池内全部批次_给祖堃_20261206.zip"
OUT = C / "customer-private/D1种子与考点盘点_109737.json"

MARK_ART = re.compile(r"第[零一二三四五六七八九十百千0-9]+条")
MARK_TERM = re.compile(r"[在不得超过多于满至少以内以上][^。；]{0,6}?(\d|一|二|三|四|五|六|七|八|九|十)[^。；]{0,4}?(天|日|日内|个月|年|次|倍|%|元)")
MARK_NUM = re.compile(r"\d+(?:\.\d+)?\s*(?:天|日|个月|年|次|倍|%|元|万元|人|份|笔)")
MARK_ORG = re.compile(r"(部门|机构|公司|银行|监管|管理局|委员会|中心|医院|法院|政府)")
NUM_UNIT = re.compile(r"\d+(?:\.\d+)?(?:天|日|个月|年|次|倍|%|元|万元)")


def norm(t: str) -> str:
    return re.sub(r"[\s　]+", "", t or "")


def markers(text: str) -> int:
    n = 0
    for pat in (MARK_ART, MARK_TERM, MARK_NUM, MARK_ORG):
        if pat.search(text):
            n += 1
    return n


def key_frags(text: str) -> set[str]:
    frags = set(MARK_ART.findall(text))
    frags |= {m.group(0).replace(" ", "") for m in NUM_UNIT.finditer(text)}
    return {f for f in frags if len(f) >= 2}


def load_all():
    cands: dict[str, dict] = {}
    for f in ROOT.glob("**/candidates.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            cid = r["case"]["case_id"]
            if not cid.startswith("QAD1-"):
                continue
            if cid in cands:  # 副本合并：保 seed 信息更全的 trace
                old = cands[cid]
                if not (old["trace"].get("seed_id")) and r["trace"].get("seed_id"):
                    r["_src_file"] = str(f.relative_to(ROOT))
                    keep_chunks = set(old["trace"].get("chunk_ids") or [])
                    keep_chunks |= set(r["trace"].get("chunk_ids") or [])
                    r["trace"]["chunk_ids"] = sorted(keep_chunks)
                    cands[cid] = r
                    continue
                old["trace"]["chunk_ids"] = sorted(
                    set(old["trace"].get("chunk_ids") or [])
                    | set(r["trace"].get("chunk_ids") or []))
                continue
            r["_src_file"] = str(f.relative_to(ROOT))
            cands[cid] = r
    seeds: dict[str, dict] = {}
    chunks: dict[str, str] = {}
    with zipfile.ZipFile(POOL_ZIP) as zf:
        for name in zf.namelist():
            if name.endswith(("seed_queue.jsonl", "corpus.jsonl")):
                for line in zf.read(name).decode("utf-8").splitlines():
                    if not line.strip():
                        continue
                    r = json.loads(line)
                    if name.endswith("seed_queue.jsonl"):
                        seeds.setdefault(r["seed_id"], r)
                    else:
                        chunks.setdefault(r["chunk_id"], r.get("text", ""))
    for f in ROOT.glob("**/seed_queue.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                seeds.setdefault(r["seed_id"], r)
    for f in ROOT.glob("**/corpus.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                chunks.setdefault(r["chunk_id"], r.get("text", ""))
    return cands, seeds, chunks


def main() -> int:
    cands, seeds, chunks = load_all()
    print(f"候选 {len(cands)}｜种子索引 {len(seeds)}｜chunk 文本 {len(chunks)}")
    est = json.loads((ROOT / "d1_batch_103965/est_plan_103965.json")
                     .read_text(encoding="utf-8"))["tasks"]
    est_by_task = {r["task_id"]: r for r in est}

    per_seed_cases: dict[str, list[str]] = defaultdict(list)
    used_chunks_by_seed: dict[str, set[str]] = defaultdict(set)
    mat_only: list[dict] = []   # seed_id 有值但无队列行（材料可定位）
    no_trace: list[dict] = []   # 完全无 seed 线索
    evidence_pairs: list[tuple[str, str]] = []  # (seed/doc, span text)
    for cid in sorted(cands):
        r = cands[cid]
        t = r.get("trace") or {}
        sid = t.get("seed_id")
        used = set(t.get("chunk_ids") or [])
        if not sid:
            task = str(t.get("task") or "")
            if re.fullmatch(r"N\d{3}", task) and task in est_by_task:
                er = est_by_task[task]
                sid = er["seed_id"]
                used |= {er["target_chunk"]} if er.get("target_chunk") else set()
                used |= set(er.get("keep_chunks") or [])
        case = r["case"]
        spans = [g.get("span", "") for g in (case.get("gold_spans") or [])]
        if sid and sid in seeds:
            per_seed_cases[sid].append(cid)
            if len(used) <= 2:
                used_chunks_by_seed[sid] |= used
            for sp in spans:
                if sp:
                    evidence_pairs.append((sid, sp))
        elif sid:
            mat_only.append({"case_id": cid, "seed_field": sid,
                             "src": r["_src_file"],
                             "doc": (t.get("doc_ids") or [""])[0]})
        else:
            no_trace.append({"case_id": cid, "src": r["_src_file"],
                             "task": str(t.get("task") or "")[:12]})
    # gold span → 所在 chunk（证据粒度）
    doc_chunks: dict[str, list[str]] = defaultdict(list)
    for c_, txt in chunks.items():
        doc_chunks[c_.split("#")[0]].append(c_)
    for d_ in doc_chunks:
        doc_chunks[d_].sort(key=lambda x: int(x.rsplit("#c", 1)[1]))
    nchunk_text = {c_: norm(t) for c_, t in chunks.items()}
    span_resolved = 0
    for sid, sp in evidence_pairs:
        row = seeds.get(sid) or {}
        doc = next(iter({c.split("#")[0] for c in (row.get("chunk_ids") or [])}
                        ), None)
        if not doc:
            continue
        nsp = norm(sp)
        for c_ in doc_chunks.get(doc, []):
            if nsp and nsp in nchunk_text.get(c_, ""):
                used_chunks_by_seed[sid].add(c_)
                span_resolved += 1
                break
    traceable = sum(len(v) for v in per_seed_cases.values())
    print(f"可追溯 {traceable}/{len(cands)}｜独立种子 {len(per_seed_cases)}"
          f"｜材料可定位 {len(mat_only)}｜无线索 {len(no_trace)}"
          f"｜span→chunk 命中 {span_resolved}")

    seed_doc: dict[str, str] = {}
    for sid, row in seeds.items():
        ds = {c.split("#")[0] for c in (row.get("chunk_ids") or [])}
        seed_doc[sid] = next(iter(ds)) if len(ds) == 1 else "|".join(sorted(ds))
    doc_seeds = defaultdict(list)
    for sid in per_seed_cases:
        doc_seeds[seed_doc[sid]].append(sid)
    multi = {d: sorted(s) for d, s in doc_seeds.items() if len(s) > 1}

    spec = iu.spec_from_file_location("d3_specs_109168",
                                       REPO / "scripts/d3_specs_109168.py")
    m = iu.module_from_spec(spec)
    sys.modules.setdefault("d3_specs_109168", m)
    spec.loader.exec_module(m)
    docs = m.load_corpus()
    ndocs = {k: norm(v) for k, v in docs.items()}

    # 同文档已考并集（跨 seed 覆盖同材料）+ 文档域考点片段集
    doc_examined: dict[str, set[str]] = defaultdict(set)
    for sid, ucs in used_chunks_by_seed.items():
        doc_examined[seed_doc[sid]] |= {c for c in ucs if c in chunks}
    doc_examined_frags: dict[str, set[str]] = defaultdict(set)
    for doc, cs in doc_examined.items():
        doc_examined_frags[doc] = key_frags("".join(chunks[c] for c in cs))

    seed_details = []
    for sid in sorted(per_seed_cases):
        row = seeds[sid]
        scs = [c for c in (row.get("chunk_ids") or []) if c in chunks]
        doc = seed_doc[sid]
        anchored = [c for c in scs
                    if doc in ndocs and norm(chunks[c]) and
                    norm(chunks[c]) in ndocs[doc]]
        examined = {c for c in used_chunks_by_seed[sid] if c in chunks}
        doc_cov = doc_examined.get(doc, set())
        rem = [c for c in anchored if c not in doc_cov]
        seed_details.append({
            "seed_id": sid, "doc": doc,
            "questions": len(per_seed_cases[sid]),
            "case_ids": per_seed_cases[sid],
            "seed_chunks": len(scs), "anchored": len(anchored),
            "version_lost": len(scs) - len(anchored),
            "examined_evidence_chunks": len(examined),
            "doc_covered_chunks": len(doc_cov),
            "remaining_raw": len(rem), "_rem": rem, "_doc": doc,
        })
    for d in seed_details:
        kept_strict, kept_mod = [], []
        for c in d["_rem"]:
            txt = chunks[c]
            if len(txt) < 200 or markers(txt) < 2:
                continue
            frs = key_frags(txt)
            ef = doc_examined_frags.get(d["_doc"], set())
            arts = {f for f in frs if f.startswith("第")}
            nums = frs - arts
            hit_a = arts & ef
            hit_n = nums & ef
            # 严格口径：任一考点片段与同文档已考重复即剔除
            if not (hit_a or hit_n):
                kept_strict.append(c)
            # 适度口径：条款号命中或 ≥2 数值片段重复才判同考点
            if not (hit_a or len(hit_n) >= 2):
                kept_mod.append(c)
        d["remaining_kp"] = len(kept_strict)
        d["remaining_kp_chunks"] = kept_strict
        d["remaining_kp_moderate"] = len(kept_mod)
        d["remaining_kp_moderate_chunks"] = kept_mod
        del d["_rem"], d["_doc"]
    total_rem = sum(d["remaining_kp"] for d in seed_details)
    total_rem_mod = sum(d["remaining_kp_moderate"] for d in seed_details)
    reusable = sum(1 for d in seed_details if d["remaining_kp"] > 0)
    reusable_mod = sum(1 for d in seed_details if d["remaining_kp_moderate"] > 0)
    exam_total = sum(d["examined_evidence_chunks"] for d in seed_details)
    q_per_chunk = traceable / exam_total if exam_total else 0.0

    report = {
        "schema_version": "d1-seed-kp-audit/2", "demand": 109737,
        "model_calls": 0,
        "totals": {
            "candidates": len(cands), "traceable": traceable,
            "independent_seeds": len(per_seed_cases),
            "material_locatable_only": len(mat_only),
            "no_trace_listed": len(no_trace),
            "same_material_doc_groups": len(multi),
            "reusable_seeds": reusable,
            "remaining_kp_total": total_rem,
            "reusable_seeds_moderate": reusable_mod,
            "remaining_kp_total_moderate": total_rem_mod,
            "examined_evidence_chunks_total": exam_total,
            "questions_per_evidence_chunk": round(q_per_chunk, 3),
            "expected_questions_raw": total_rem,
            "expected_questions_at_0_85": int(total_rem * 0.85),
            "expected_questions_moderate_at_0_85": int(total_rem_mod * 0.85),
        },
        "material_locatable_only_cases": mat_only,
        "no_trace_cases": no_trace,
        "same_material_multi_seed": multi,
        "consumed_reconciliation": {
            "claim_114": "109631 补源清单实测：登记根含 seed_id 79 + 103965 "
                         "输入组 35 = 114（账面已耗）",
            "audit_result": f"262 题实际落在 {len(per_seed_cases)} 颗种子"
                            f"（+{len(mat_only)} 题挂在 {len({x['seed_field'] for x in mat_only})}"
                            f" 个早期实验 seed，无队列行）",
        },
        "per_seed": seed_details,
        "criteria": "已考=gold span 所在 chunk（归一化包含）∪ 单证据直载 ∪ est "
                    "target/keep；剩余可用考点=①现行版锚定②未考③实质门（len≥200"
                    " 且 ≥2 类标记）④全局考点片段不重复；预计再出=每考点 1 题，"
                    "按 0.85 历史接收率折算；适度口径=条款号命中或 ≥2 数值片段重复才判同考点",
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8", newline="\n")
    print(f"复用种子 {reusable}/{len(per_seed_cases)}｜剩余考点 严格 {total_rem}"
          f"｜适度 {total_rem_mod}（复用 {reusable_mod} 颗）"
          f"｜已考证据 chunk {exam_total}｜题/证据chunk={q_per_chunk:.2f}")
    print(f"报告：{OUT.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
