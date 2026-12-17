# -*- coding: utf-8 -*-
"""110201：新规则 D1 第一批离线准备（零模型调用）。

- 池：35 道旧种复用规格（d1_reuse_freeze_110015，110063 已过统一预检）
  + 255 颗补源种子中筛余部分（扣除 d1_batch_109950 已冻 84 颗）重筛；
- 去重面更新：纳入 d1_supply_exec_109970/110015 已耗 chunk 与候选 gold
  span、复用 35 规格保留 chunk 记为预留；
- 冻结：合并规格（正式目标 50 + 备选单列），确定性打包，est/budget 同口径；
- 预检：runtime_precheck（与运行时同构）逐题零发送过门。
"""
from __future__ import annotations

import hashlib
import importlib.util as iu
import json
import math
import re
import sys
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec, _make_context, _render_prompt_for_est)
from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    build_evidence_unit_index)
from d1_precheck_common_110063 import runtime_precheck  # noqa: E402


def _score_unit(unit_text: str, kp: str) -> int:
    t = unit_text
    sc = 0
    if MARK_ART.search(t):
        sc += 2
    sc += min(len(NUM_UNIT.findall(t)), 4)
    k = re.sub(r"[\s　]+", "", kp)[:24]
    if k and k in re.sub(r"[\s　]+", "", t):
        sc += 4
    return sc

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
ROOT = Path.home() / "maifast/private_corpora"
SUPPLY = C / "D1补源种子包_255颗_给祖堃_20261206.zip"
BATCH = ROOT / "d1_batch1_110201"
PACK = C / "d1_batch1_newrules_freeze_110201.zip"
REUSE_ZIP = C / "d1_reuse_freeze_110015.zip"
FIXED_DT = (2026, 12, 10, 0, 0, 0)

MARK_ART = re.compile(r"第[零一二三四五六七八九十百千0-9]+条")
MARK_NUM = re.compile(r"\d+(?:\.\d+)?\s*(?:天|日|个月|年|次|倍|%|元|万元|人|份|笔)")
MARK_TERM = re.compile(r"[在不得超过多于满至少以内以上][^。；]{0,6}?(\d|一|二|三|四|五|六|七|八|九|十)[^。；]{0,4}?(天|日|日内|个月|年|次|倍|%|元)")
MARK_ORG = re.compile(r"(部门|机构|公司|银行|监管|管理局|委员会|中心|医院|法院|政府)")
NUM_UNIT = re.compile(r"\d+(?:\.\d+)?(?:天|日|个月|年|次|倍|%|元|万元)")


def norm(t): return re.sub(r"[\s　]+", "", t or "")


def markers(text):
    return sum(1 for p in (MARK_ART, MARK_TERM, MARK_NUM, MARK_ORG) if p.search(text))


def key_frags(text):
    fr = set(MARK_ART.findall(text))
    fr |= {m.group(0).replace(" ", "") for m in NUM_UNIT.finditer(text)}
    return {f for f in fr if len(f) >= 2}


def sha(t): return hashlib.sha256(t.encode("utf-8")).hexdigest()
def sha_b(b): return hashlib.sha256(b).hexdigest()


def load_side():
    spec = iu.spec_from_file_location("d3_specs_109168",
                                       REPO / "scripts/d3_specs_109168.py")
    m = iu.module_from_spec(spec)
    sys.modules.setdefault("d3_specs_109168", m)
    spec.loader.exec_module(m)
    docs = m.load_corpus()
    ndocs = {k: norm(v) for k, v in docs.items()}
    chunks, chunk_rows = {}, {}
    consumed = set()
    self_batches = {ROOT / "d1_batch1_110201", ROOT / "d1_batch_109950"}
    for q in ROOT.glob("**/seed_queue.jsonl"):
        if any(b in q.parents for b in self_batches):
            continue
        for line in q.read_text(encoding="utf-8").splitlines():
            if line.strip():
                consumed |= set(json.loads(line).get("chunk_ids") or [])
    for f in ROOT.glob("**/corpus.jsonl"):
        if any(b in f.parents for b in self_batches):
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                chunks.setdefault(r["chunk_id"], r.get("text", ""))
                chunk_rows.setdefault(r["chunk_id"], r)
    for zn in ("S2全量交付包_池内全部批次_给祖堃_20261206.zip",
               "S2增量交付包_四批_给祖堃_20261206.zip"):
        with zipfile.ZipFile(C / zn) as zf:
            for n in zf.namelist():
                cn = n.replace("\\", "/")
                if cn.endswith("seed_queue.jsonl"):
                    for line in zf.read(n).decode("utf-8").splitlines():
                        if line.strip():
                            consumed |= set(json.loads(line).get("chunk_ids") or [])
                elif cn.endswith("corpus.jsonl"):
                    for line in zf.read(n).decode("utf-8").splitlines():
                        if line.strip():
                            r = json.loads(line)
                            chunks.setdefault(r["chunk_id"], r.get("text", ""))
                            chunk_rows.setdefault(r["chunk_id"], r)
    # 已考证据 chunk：统一 registry + 两个执行批候选（110015/109970）
    examined_by_doc = defaultdict(set)
    cand_files = [ROOT / "registry_qad1/unified_registry/candidates.jsonl"]
    cand_files += [ROOT / "d1_supply_exec_110015/candidates.jsonl",
                   ROOT / "d1_supply_exec_109970/candidates.jsonl"]
    doc_chunks_map = defaultdict(list)
    for c_ in chunks:
        doc_chunks_map[c_.split("#")[0]].append(c_)
    for d_ in doc_chunks_map:
        doc_chunks_map[d_].sort(key=lambda x: int(x.rsplit("#c", 1)[1]))
    nchunk = {c_: norm(t) for c_, t in chunks.items()}
    for cf in cand_files:
        if not cf.exists():
            continue
        for line in cf.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            for g in r["case"].get("gold_spans") or []:
                sp = norm(g.get("span", ""))
                doc0 = (r["case"].get("gold_doc_ids") or [""])[0]
                for c_ in doc_chunks_map.get(doc0, []):
                    if sp and sp in nchunk.get(c_, ""):
                        examined_by_doc[doc0].add(c_)
                        break
    # 预留：旧种复用考点 + 复用 35 规格保留 chunk
    aud = json.loads((C / "customer-private/D1种子与考点盘点_109737.json")
                     .read_text(encoding="utf-8"))
    reserved = set()
    for d in aud["per_seed"]:
        reserved |= set(d.get("remaining_kp_chunks") or [])
        reserved |= set(d.get("remaining_kp_moderate_chunks") or [])
    with zipfile.ZipFile(REUSE_ZIP) as zf:
        rm = json.loads(zf.read("d1_reuse_freeze_110015_manifest.json")
                        .decode("utf-8"))
        reuse_tasks = rm["tasks"]
    for t in reuse_tasks:
        reserved |= set(t["keep_chunks"])
    # 已冻 84 颗种子（d1_batch_109950 input 组）
    frozen_950 = set()
    for q in (ROOT / "d1_batch_109950").glob("input_g*/seed_queue.jsonl"):
        for line in q.read_text(encoding="utf-8").splitlines():
            if line.strip():
                frozen_950.add(json.loads(line)["seed_id"])
    return (docs, ndocs, chunks, chunk_rows, consumed, examined_by_doc,
            reserved, frozen_950, reuse_tasks)


def main() -> int:
    (docs, ndocs, chunks, chunk_rows, consumed, examined_by_doc, reserved,
     frozen_950, reuse_tasks) = load_side()
    with zipfile.ZipFile(SUPPLY) as zf:
        rows = []
        for name in ("seed_queue_d1_supply_batch1.jsonl",
                     "seed_queue_d1_supply_batch2.jsonl"):
            rows += [json.loads(l) for l in
                     zf.read(name).decode("utf-8").splitlines() if l.strip()]
    assert len(rows) == 255
    pool = [r for r in rows if r["seed_id"] not in frozen_950]
    print(f"筛余池：255 − 已冻 {len(frozen_950)} = {len(pool)} 颗")

    doc_frag = defaultdict(set)
    for doc, cs in examined_by_doc.items():
        doc_frag[doc] = key_frags("".join(chunks[c] for c in cs if c in chunks))
    reserved_frag = defaultdict(set)
    for c in reserved:
        reserved_frag[c.split("#")[0]] |= key_frags(chunks.get(c, ""))
    combo_seen = set()
    for fr in list(doc_frag.values()) + list(reserved_frag.values()):
        arts = sorted(f for f in fr if f.startswith("第"))
        nums = sorted(f for f in fr if not f.startswith("第"))
        for a in arts:
            for n in nums[:6]:
                combo_seen.add(a + "|" + n)

    verdicts, passed = [], []
    elim = Counter()
    batch_frag, batch_combo = defaultdict(set), set()
    for r in sorted(pool, key=lambda x: x["seed_id"]):
        sid, doc, cs = r["seed_id"], r["doc_id"], r["chunk_ids"]
        nums = [int(c.rsplit("#c", 1)[1]) for c in cs]
        reasons = []
        if not (r.get("source_batch") and r.get("doc_id") and r.get("native_id")):
            reasons.append("TRACE_FIELDS_MISSING")
        if not all(c.split("#")[0] == doc for c in cs):
            reasons.append("DOC_MISMATCH")
        if nums != list(range(nums[0], nums[0] + 8)):
            reasons.append("CHUNK_NOT_CONTIGUOUS")
        if doc not in ndocs:
            reasons.append("DOC_NOT_IN_CURRENT")
        anchored = sum(1 for c in cs
                       if c in chunks and norm(chunks[c])
                       and norm(chunks[c]) in ndocs.get(doc, ""))
        if anchored < 8:
            reasons.append(f"ANCHOR_{anchored}/8")
        if float(r.get("quality_score") or 0) < 0.5:
            reasons.append("QUALITY")
        if r.get("track") != "PRIVATE" or "QA-D1" not in (r.get("target_datasets") or []):
            reasons.append("TRACK_TARGET")
        substantive = [c for c in cs
                       if c in chunks and len(chunks[c]) >= 200
                       and markers(chunks[c]) >= 2]
        free = [c for c in substantive
                if c not in examined_by_doc.get(doc, set())
                and c not in reserved]
        if len(free) < 3:
            reasons.append(f"NO_DISJOINT_KP(free={len(free)})")
        kp_sel = []
        if not reasons:
            for c in free:
                frs = key_frags(chunks[c])
                arts = {f for f in frs if f.startswith("第")}
                ns = frs - arts
                if ((frs & doc_frag.get(doc, set())) or
                        (frs & reserved_frag.get(doc, set())) or
                        (frs & batch_frag[doc])):
                    continue
                if any(a + "|" + n in combo_seen or a + "|" + n in batch_combo
                       for a in arts for n in sorted(ns)[:6]):
                    continue
                kp_sel.append(c)
            if len(kp_sel) < 3:
                reasons.append(f"KP_COLLIDE(kp={len(kp_sel)})")
        if reasons:
            elim[reasons[0].split("(")[0]] += 1
            verdicts.append({"seed_id": sid, "doc": doc,
                             "verdict": "eliminated", "reasons": reasons})
            continue
        for c in kp_sel:
            frs = key_frags(chunks[c])
            batch_frag[doc] |= frs
            for a in sorted(f for f in frs if f.startswith("第")):
                for n in sorted(f for f in frs if not f.startswith("第"))[:6]:
                    batch_combo.add(a + "|" + n)
        verdicts.append({"seed_id": sid, "domain": r["domain"], "doc": doc,
                         "verdict": "passed", "kp_chunks": kp_sel})
        passed.append({**r, "_kp_chunks": kp_sel})
    print(f"重筛：{len(pool)} → 通过 {len(passed)}｜淘汰 {len(pool)-len(passed)}"
          f"（{dict(elim)}）")

    # —— 落输入组（实际入口 _make_context 依赖 batch_dir）
    if BATCH.exists():
        for g in BATCH.glob("input_g*"):
            for f in g.iterdir():
                f.unlink()
    tasks, precheck_returned = [], []
    for i, s in enumerate(passed):
        g = BATCH / f"input_g{i // 10}"
        g.mkdir(parents=True, exist_ok=True)
        with (g / "seed_queue.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({k: v for k, v in s.items()
                                if not k.startswith("_")}, ensure_ascii=False) + "\n")
        with (g / "corpus.jsonl").open("a", encoding="utf-8") as f:
            for c in s["chunk_ids"]:
                f.write(json.dumps(chunk_rows.get(c) or {
                    "chunk_id": c, "doc_id": s["doc_id"],
                    "domain": s["domain"], "text": chunks.get(c, "")},
                    ensure_ascii=False) + "\n")
        tid = f"B1N-T{i + 1:03d}"
        keep = sorted(s["_kp_chunks"][:6], key=lambda x: int(x.rsplit("#c", 1)[1]))
        best = max(keep, key=lambda c: markers(chunks[c]))
        kp = _derive_kp(chunks[best])
        spec = TaskSpec(task_id=tid, batch_dir=g, seed_id=s["seed_id"],
                        run_id=f"run-110201-{tid}", keep_chunks=keep,
                        restriction_chunks=[], contextual_chunks=[],
                        knowledge_point=kp, angle="单事实核验", manual=True,
                        manual_reason="110201 新规则第一批筛题入批"
                                      "（S1 现行版回指+四层去重通过）",
                        est_input_tokens=1, target_unit_ids=[])
        try:
            ctx = _make_context(spec)
            idx = build_evidence_unit_index(ctx)
        except ValueError as exc:
            precheck_returned.append({"task_id": tid, "seed_id": s["seed_id"],
                                      "reason": str(exc)[:160]})
            continue
        scored = sorted(
            ((u.unit_id, _score_unit(u.text or "", kp))
             for eidx in idx.values() for u in eidx.units
             if u.chunk_id in set(keep)),
            key=lambda x: -x[1])
        unit_ids = [u for u, sc in scored[:3] if sc > 0] or \
            [u for u, _ in scored[:1]]
        if not unit_ids:
            precheck_returned.append({"task_id": tid, "seed_id": s["seed_id"],
                                      "reason": "NO_EVIDENCE_UNIT"})
            continue
        spec = TaskSpec(task_id=tid, batch_dir=g, seed_id=s["seed_id"],
                        run_id=f"run-110201-{tid}", keep_chunks=keep,
                        restriction_chunks=[], contextual_chunks=[],
                        knowledge_point=kp, angle="单事实核验", manual=True,
                        manual_reason="110201 新规则第一批筛题入批"
                                      "（S1 现行版回指+四层去重通过）",
                        est_input_tokens=1, target_unit_ids=unit_ids)
        try:
            prompt = _render_prompt_for_est(spec)
        except ValueError as exc:
            precheck_returned.append({"task_id": tid, "seed_id": s["seed_id"],
                                      "reason": str(exc)[:160]})
            continue
        # 构建期统一口径预检（与运行时同参）：真实退回不进冻结（v2 惯例）
        _idx = {}
        for line in (g / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                _r = json.loads(line)
                _idx[_r["chunk_id"]] = _r.get("text", "")
        rep = runtime_precheck(spec, lambda cid: _idx.get(cid, ""))
        _find = getattr(rep, "findings", None) or []
        if _find:
            precheck_returned.append(
                {"task_id": tid, "seed_id": s["seed_id"],
                 "reason": [f.get("code") for f in _find][:3]})
            continue
        est_t = math.ceil(len(prompt) / 2.2)
        budget = est_t + 8192 + math.ceil((est_t + 8192) * 0.05)
        tasks.append({"task_id": tid, "seed_id": s["seed_id"],
                      "group": g.name, "doc": s["doc_id"], "domain": s["domain"],
                      "keep_chunks": keep, "kp": kp, "angle": "单事实核验",
                      "target_unit_ids": unit_ids,
                      "prompt_chars": len(prompt), "est_input_tokens": est_t,
                      "budget_total": budget, "prompt_sha256": sha(prompt),
                      "origin": "supply_rescreen_110201"})

    # —— 复用 35 规格（预算沿用其冻结值；domain 从复用 seed_queue 回填）
    VOCAB = {"ecommerce", "education", "enterprise_mgmt", "finance",
             "healthcare", "insurance", "it", "manufacturing", "mobility",
             "research"}
    reuse_dom = {}
    for q in (ROOT / "d1_reuse_prep_110015/groups").glob("*/seed_queue.jsonl"):
        for line in q.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                dv = r.get("domain")
                # 归一：非词表值（产品名等）按文档语义归 insurance
                reuse_dom[r["seed_id"]] = (dv if dv in VOCAB else "insurance")
    reuse_rows = []
    for t in reuse_tasks:
        reuse_rows.append({**{k: t[k] for k in
                              ("task_id", "seed_id", "doc", "keep_chunks", "kp",
                               "prompt_chars", "est_input_tokens", "budget_total",
                               "prompt_sha256", "target_unit_ids")},
                           "group": t["group"],
                           "domain": reuse_dom.get(t["seed_id"]),
                           "domain_basis": "复用 seed_queue.domain；非受控词表"
                                           "值（保险产品名）按文档语义归 "
                                           "insurance（110099 同口径）",
                           "angle": "单事实核验", "origin": "reuse_freeze_110015"})
    all_tasks = reuse_rows + tasks
    plan = sum(t["budget_total"] for t in all_tasks)
    dom_mix = Counter(t["domain"] for t in tasks)
    manifest = {
        "schema_version": "d1-batch1-newrules-freeze/1", "demand": 110201,
        "model_calls": 0,
        "delivery_rules": {"batch_size_to_s3": 50, "min_pass_to_s4": 45,
                           "pass_rate_base": "本批 50 道",
                           "history_excluded": "历史题不计入新一轮交付数量"},
        "pool": {"reuse_specs": len(reuse_rows),
                 "supply_rescreen": {"pool": len(pool), "passed": len(passed),
                                     "eliminated": len(pool) - len(passed),
                                     "frozen_tasks": len(tasks),
                                     "by_reason": dict(elim)}},
        "final_tasks": len(all_tasks), "tasks": all_tasks,
        "selection_rule": "执行产出候选后按「结构门全过→语义门全过→证据绑"
                          "定最完整」排序取前 50 送审；不足 50 用备选顺序"
                          "递补；备选=supply 重筛通过但排位 50 之后的部分",
        "precheck_returned": {"count": len(precheck_returned),
                              "detail": precheck_returned},
        "numbering": {"rule": "冻结层用 B1N-T###/R#### 任务号；case_id 由统一"
                              "分配器在执行时扫描全量账（历史最大 QAD1-0346）"
                              "顺延分配"},
        "execution_version": {
            "model": "GLM-5.3", "temperature": 0.0, "seed": 20261029,
            "reasoning_effort": "low", "request_max_tokens": 8192,
            "sdk_max_retries": 0,
            "est_rule": "est=ceil(prompt_chars/2.2)；budget=est+8192+5% margin"},
        "budget": {"planned": plan, "hard_cap": plan + 1},
        "freeze_note": "确定性打包（FIXED_DT）；执行等单独授权；送审 50 道集"
                       "中一包（授权后执行完出包）",
        "created_at": "2026-12-10T00:00:00+00:00",
    }
    members = {"d1_batch1_newrules_freeze_manifest.json":
               json.dumps(manifest, ensure_ascii=False, indent=1) + "\n",
               "screen_verdicts_110201.json":
               json.dumps(verdicts, ensure_ascii=False, indent=1) + "\n"}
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
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
    print(f"冻结任务：复用 {len(reuse_rows)} + 重筛 {len(tasks)} = "
          f"{len(all_tasks)}（预检退回 {len(precheck_returned)}）")
    print(f"重筛域分布: {dict(sorted(dom_mix.items()))}")
    print(f"Σbudget={plan:,}｜硬上限 {plan + 1:,}")
    print(f"冻结件 SHA-256: {sha_b(PACK.read_bytes())}")
    _runtime_precheck_all(reuse_rows, tasks)
    return 0


def _runtime_precheck_all(reuse_rows, supply_tasks):
    """逐题 runtime_precheck（与运行时同构，零发送）。"""
    groups = set(t["group"] for t in supply_tasks) | {
        t["group"] for t in reuse_rows}
    bases = {BATCH: groups}
    rp = ROOT / "d1_reuse_prep_110015/groups"
    if rp.exists():
        bases[rp] = set(t["group"] for t in reuse_rows)
    idx = {}
    for base, gs in bases.items():
        for g in gs:
            f = base / g / "corpus.jsonl"
            if f.exists():
                for line in f.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        r = json.loads(line)
                        idx[r["chunk_id"]] = r.get("text", "")
    lookup = lambda cid: idx.get(cid, "")
    ok, bad = 0, []
    rp_base = ROOT / "d1_reuse_prep_110015/groups"
    for t in reuse_rows + supply_tasks:
        bdir = (rp_base / t["group"] if t.get("origin") == "reuse_freeze_110015"
                else BATCH / t["group"])
        spec = TaskSpec(task_id=t["task_id"], batch_dir=bdir,
                        seed_id=t["seed_id"], run_id=f"run-110201-{t['task_id']}",
                        keep_chunks=t["keep_chunks"], restriction_chunks=[],
                        contextual_chunks=[], knowledge_point=t["kp"],
                        angle=t["angle"], manual=True,
                        manual_reason="110201 预检", est_input_tokens=1,
                        target_unit_ids=t.get("target_unit_ids") or [])
        try:
            rep = runtime_precheck(spec, lookup)
            findings = rep.findings or []
        except Exception as exc:  # noqa: BLE001
            bad.append((t["task_id"], f"EXC:{str(exc)[:80]}"))
            continue
        if findings:
            bad.append((t["task_id"], [f.get("code") for f in findings][:3]))
        else:
            ok += 1
    print(f"runtime 预检：通过 {ok}/{len(reuse_rows) + len(supply_tasks)}"
          f"｜退回 {bad[:6]}")


def _derive_kp(text: str) -> str:
    for sent in re.split(r"(?<=[。；])", text):
        s = sent.strip()
        if len(s) >= 12 and (MARK_ART.search(s) or MARK_NUM.search(s)):
            return s[:60]
    return text.strip()[:60]


if __name__ == "__main__":
    sys.exit(main())