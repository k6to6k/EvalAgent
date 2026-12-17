# -*- coding: utf-8 -*-
"""109950：255 颗 D1 补源种子离线筛题 + 大批冻结（零模型调用，走实际入口口径）。

门（全部确定性）：
- G1 回指：source_batch/doc_id/native_id 在案；8 chunk 同 doc==doc_id、
  连续编号；chunk 文本归一化逐字∈现行版原文（版本账感知）；
- G2 质量：quality_score≥0.5、track=PRIVATE、target 含 QA-D1；
- G3 已耗去重（doc#chunk+考点）：对照 ①池内 38 颗绑定 ②盘面队列 148 行
  ③262 候选证据 chunk（109737 审计）④旧种复用考点 22（严格）——
  同 doc 不一票否决：保留 ≥3 条实质 chunk 与已耗/预留面不相交的种子；
- G4 考点差异（批内+对已考）：实质 chunk 的考点片段（第X条+数值单位，
  doc 域判重；跨 doc 同「条款号+数值」组合也判重）不与已考片段集/
  预留复用片段集/批内先选种子冲突。

统筹：D1 候选口径缺口 238 − 旧种复用 37（109737 适度口径，另行冻结）
= 新种目标 201；通过数超出部分列替补。编号自 QAD1-0263（0262 已占）。
冻结：est=ceil(prompt_chars/2.2)、budget=est+8192+5% margin、prompt 指纹
_sha256 用 pack_runner._render_prompt_for_est 复算（实际入口同构）。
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
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec, _render_prompt_for_est)

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
ROOT = Path.home() / "maifast/private_corpora"
SUPPLY = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
              "/.mai_runtime/refs/files/13053_D1补源种子包_255颗_给祖堃_20261206(1).zip")
SUPPLY_SHA = ("fa2e453d955452c5136de65a8c4b3fd8012d22214c386b466d9665de547"
              "5b741")
AUDIT = C / "customer-private/D1种子与考点盘点_109737.json"
PACK = C / "d1_supply_freeze_109950.zip"
BATCH = ROOT / "d1_batch_109950"
FIXED_DT = (2026, 12, 10, 0, 0, 0)
GAP = 238
REUSE_MODERATE = 37
TARGET_NEW = GAP - REUSE_MODERATE
NEXT_ID = 263

MARK_ART = re.compile(r"第[零一二三四五六七八九十百千0-9]+条")
MARK_NUM = re.compile(r"\d+(?:\.\d+)?\s*(?:天|日|个月|年|次|倍|%|元|万元|人|份|笔)")
MARK_TERM = re.compile(r"[在不得超过多于满至少以内以上][^。；]{0,6}?(\d|一|二|三|四|五|六|七|八|九|十)[^。；]{0,4}?(天|日|日内|个月|年|次|倍|%|元)")
MARK_ORG = re.compile(r"(部门|机构|公司|银行|监管|管理局|委员会|中心|医院|法院|政府)")
NUM_UNIT = re.compile(r"\d+(?:\.\d+)?(?:天|日|个月|年|次|倍|%|元|万元)")


def norm(t: str) -> str:
    return re.sub(r"[\s　]+", "", t or "")


def markers(text: str) -> int:
    return sum(1 for p in (MARK_ART, MARK_TERM, MARK_NUM, MARK_ORG) if p.search(text))


def key_frags(text: str) -> set[str]:
    fr = set(MARK_ART.findall(text))
    fr |= {m.group(0).replace(" ", "") for m in NUM_UNIT.finditer(text)}
    return {f for f in fr if len(f) >= 2}


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def load_side():
    """我方已耗/预留面 + chunk 文本索引 + 现行版语料。"""
    spec = iu.spec_from_file_location("d3_specs_109168",
                                       REPO / "scripts/d3_specs_109168.py")
    m = iu.module_from_spec(spec)
    sys.modules.setdefault("d3_specs_109168", m)
    spec.loader.exec_module(m)
    docs = m.load_corpus()
    ndocs = {k: norm(v) for k, v in docs.items()}
    chunks: dict[str, str] = {}
    chunk_rows: dict[str, dict] = {}
    consumed_chunks: set[str] = set()
    self_batch = ROOT / "d1_batch_109950"
    for q in ROOT.glob("**/seed_queue.jsonl"):
        if self_batch in q.parents:
            continue
        for line in q.read_text(encoding="utf-8").splitlines():
            if line.strip():
                consumed_chunks |= set(json.loads(line).get("chunk_ids") or [])
    for f in ROOT.glob("**/corpus.jsonl"):
        if self_batch in f.parents:
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                chunks.setdefault(r["chunk_id"], r.get("text", ""))
                chunk_rows.setdefault(r["chunk_id"], r)
    for zn in ("S2全量交付包_池内全部批次_给祖堃_20261206.zip",
               "S2增量交付包_四批_给祖堃_20261206.zip"):
        zf = zipfile.ZipFile(C / zn)
        for n in zf.namelist():
            cn = n.replace("\\", "/")
            if cn.endswith("seed_queue.jsonl"):
                for line in zf.read(n).decode("utf-8").splitlines():
                    if line.strip():
                        consumed_chunks |= set(json.loads(line).get("chunk_ids") or [])
            elif cn.endswith("corpus.jsonl"):
                for line in zf.read(n).decode("utf-8").splitlines():
                    if line.strip():
                        r = json.loads(line)
                        chunks.setdefault(r["chunk_id"], r.get("text", ""))
                        chunk_rows.setdefault(r["chunk_id"], r)
        zf.close()
    aud = json.loads(AUDIT.read_text(encoding="utf-8"))
    examined_by_doc: dict[str, set[str]] = defaultdict(set)
    # 已考证据 chunk：轻量重放 109737 口径（gold span→chunk + 单证据直载）
    est = json.loads((ROOT / "d1_batch_103965/est_plan_103965.json")
                     .read_text(encoding="utf-8"))["tasks"]
    est_by_task = {r["task_id"]: r for r in est}
    seeds_index: dict[str, dict] = {}
    for q in ROOT.glob("**/seed_queue.jsonl"):
        if self_batch in q.parents:
            continue
        for line in q.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                seeds_index.setdefault(r["seed_id"], r)
    used_by_seed: dict[str, set[str]] = defaultdict(set)
    for line in (ROOT / "registry_qad1/unified_registry/candidates.jsonl").read_text(
            encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        t = r.get("trace") or {}
        sid = t.get("seed_id")
        used = set(t.get("chunk_ids") or [])
        if not sid:
            tk = str(t.get("task") or "")
            if re.fullmatch(r"N\d{3}", tk) and tk in est_by_task:
                er = est_by_task[tk]
                sid = er["seed_id"]
                used |= {er["target_chunk"]} if er.get("target_chunk") else set()
                used |= set(er.get("keep_chunks") or [])
        if sid and sid in seeds_index:
            if len(used) <= 2:
                used_by_seed[sid] |= used
    doc_chunks_map: dict[str, list[str]] = defaultdict(list)
    for c_ in chunks:
        doc_chunks_map[c_.split("#")[0]].append(c_)
    for d_ in doc_chunks_map:
        doc_chunks_map[d_].sort(key=lambda x: int(x.rsplit("#c", 1)[1]))
    nchunk = {c_: norm(t) for c_, t in chunks.items()}
    for line in (ROOT / "registry_qad1/unified_registry/candidates.jsonl").read_text(
            encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        for g in r["case"].get("gold_spans") or []:
            sp = norm(g.get("span", ""))
            if not sp:
                continue
            t = r.get("trace") or {}
            sid = t.get("seed_id")
            doc0 = None
            if sid in seeds_index:
                ds = {c.split("#")[0] for c in seeds_index[sid].get("chunk_ids") or []}
                doc0 = next(iter(ds)) if len(ds) == 1 else None
            doc0 = doc0 or (r["case"].get("gold_doc_ids") or [""])[0]
            for c_ in doc_chunks_map.get(doc0, []):
                if sp in nchunk.get(c_, ""):
                    used_by_seed[sid or "?"] |= {c_}
                    examined_by_doc[doc0].add(c_)
                    break
    for sid, ucs in used_by_seed.items():
        if sid in seeds_index:
            ds = {c.split("#")[0] for c in seeds_index[sid].get("chunk_ids") or []}
            if len(ds) == 1:
                examined_by_doc[next(iter(ds))] |= {c for c in ucs if c in chunks}
    # 预留：旧种复用考点（严格 22 + 适度 37 的并集 chunk）
    reserved_chunks: set[str] = set()
    for d in aud["per_seed"]:
        reserved_chunks |= set(d.get("remaining_kp_chunks") or [])
        reserved_chunks |= set(d.get("remaining_kp_moderate_chunks") or [])
    return (docs, ndocs, chunks, chunk_rows, consumed_chunks,
            examined_by_doc, reserved_chunks)


def main() -> int:
    assert sha_b(SUPPLY.read_bytes()) == SUPPLY_SHA
    (docs, ndocs, chunks, chunk_rows, consumed, examined_by_doc,
     reserved) = load_side()
    with zipfile.ZipFile(SUPPLY) as zf:
        rows = []
        for name in ("seed_queue_d1_supply_batch1.jsonl",
                     "seed_queue_d1_supply_batch2.jsonl"):
            rows += [json.loads(l) for l in
                     zf.read(name).decode("utf-8").splitlines() if l.strip()]
    assert len(rows) == 255
    # 已考片段集（doc 域）+ 预留片段集
    doc_frag: dict[str, set[str]] = defaultdict(set)
    for doc, cs in examined_by_doc.items():
        doc_frag[doc] = key_frags("".join(chunks[c] for c in cs if c in chunks))
    reserved_frag: dict[str, set[str]] = defaultdict(set)
    for c in reserved:
        reserved_frag[c.split("#")[0]] |= key_frags(chunks.get(c, ""))
    # 跨 doc 组合键（条款号+首个数值）判重
    combo_seen: set[str] = set()
    for doc, fr in doc_frag.items():
        arts = sorted(f for f in fr if f.startswith("第"))
        nums = sorted(f for f in fr if not f.startswith("第"))
        for a in arts:
            for n in nums[:6]:
                combo_seen.add(a + "|" + n)
    for fr in reserved_frag.values():
        arts = sorted(f for f in fr if f.startswith("第"))
        nums = sorted(f for f in fr if not f.startswith("第"))
        for a in arts:
            for n in nums[:6]:
                combo_seen.add(a + "|" + n)

    verdicts = []
    batch_frag: dict[str, set[str]] = defaultdict(set)  # doc 域批内
    batch_combo: set[str] = set()
    passed: list[dict] = []
    elim = Counter()
    for r in sorted(rows, key=lambda x: x["seed_id"]):
        sid, doc = r["seed_id"], r["doc_id"]
        cs = r["chunk_ids"]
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
        anchored = 0
        for c in cs:
            if c in chunks and norm(chunks[c]) and norm(chunks[c]) in ndocs.get(doc, ""):
                anchored += 1
        if anchored < 8:
            reasons.append(f"ANCHOR_{anchored}/8")
        if float(r.get("quality_score") or 0) < 0.5:
            reasons.append("QUALITY")
        if r.get("track") != "PRIVATE" or "QA-D1" not in (r.get("target_datasets") or []):
            reasons.append("TRACK_TARGET")
        # 实质 chunk 与选择
        substantive = [c for c in cs
                       if c in chunks and len(chunks[c]) >= 200
                       and markers(chunks[c]) >= 2]
        # 已耗去重用证据级（109737 口径）：gold span 所在 chunk + 单证据直载；
        # 队列绑定级（如 108836 整文档绑定）不代表已考，不作淘汰依据
        free = [c for c in substantive
                if c not in examined_by_doc.get(doc, set())
                and c not in reserved]
        if len(free) < 3:
            reasons.append(f"NO_DISJOINT_KP(free={len(free)})"
                           if not reasons else f"NO_DISJOINT_KP(free={len(free)})")
        kp_sel: list[str] = []
        if not reasons:
            for c in free:
                frs = key_frags(chunks[c])
                arts = {f for f in frs if f.startswith("第")}
                ns = frs - arts
                hit_doc = (frs & doc_frag.get(doc, set())) or \
                    (frs & reserved_frag.get(doc, set())) or \
                    (frs & batch_frag[doc])
                hit_combo = any(a + "|" + n in combo_seen or a + "|" + n in batch_combo
                                for a in arts for n in sorted(ns)[:6])
                if hit_doc or hit_combo:
                    continue
                kp_sel.append(c)
            if len(kp_sel) < 3:
                reasons.append(f"KP_COLLIDE(kp={len(kp_sel)})")
        if reasons:
            elim[reasons[0].split("(")[0]] += 1
            verdicts.append({"seed_id": sid, "domain": r["domain"], "doc": doc,
                             "verdict": "eliminated", "reasons": reasons})
            continue
        # 入批：登记片段防批内/跨批重复
        for c in kp_sel:
            frs = key_frags(chunks[c])
            batch_frag[doc] |= frs
            arts = sorted(f for f in frs if f.startswith("第"))
            ns = sorted(f for f in frs if not f.startswith("第"))
            for a in arts:
                for n in ns[:6]:
                    batch_combo.add(a + "|" + n)
        verdicts.append({"seed_id": sid, "domain": r["domain"], "doc": doc,
                         "verdict": "passed", "kp_chunks": kp_sel,
                         "source_batch": r["source_batch"],
                         "quality_score": r.get("quality_score")})
        passed.append({**r, "_kp_chunks": kp_sel})
    # 冻结：目标 201，超出列替补
    selected = passed[:TARGET_NEW]
    substitutes = passed[TARGET_NEW:]
    print(f"筛题：255 → 通过 {len(passed)}｜淘汰 {255 - len(passed)}（{dict(elim)}）")
    print(f"统筹：缺口 {GAP} = 旧种复用 {REUSE_MODERATE}（另冻）+ 新种目标 "
          f"{TARGET_NEW}｜实选 {len(selected)}｜替补 {len(substitutes)}")
    dom = Counter(s["domain"] for s in selected)
    print("各领域题量:", dict(sorted(dom.items())))

    # —— 输入组先落盘（实际入口 _make_context 依赖 batch_dir），再渲染冻结 ——
    for g in sorted(BATCH.glob("input_g*")):
        for f in g.iterdir():
            f.unlink()
    for i, s in enumerate(selected):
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
    tasks = []
    precheck_returned = []
    n_ok = 0
    for i, s in enumerate(selected):
        tid = f"QAD1-{NEXT_ID + n_ok:04d}"
        keep = sorted(s["_kp_chunks"][:6],
                      key=lambda x: int(x.rsplit("#c", 1)[1]))
        best = max(keep, key=lambda c: markers(chunks[c]))
        kp = _derive_kp(chunks[best])
        spec = TaskSpec(
            task_id=tid, batch_dir=BATCH / f"input_g{i // 10}",
            seed_id=s["seed_id"], run_id=f"run-109950-{tid}",
            keep_chunks=keep, restriction_chunks=[], contextual_chunks=[],
            knowledge_point=kp, angle="单事实核验", manual=True,
            manual_reason="109950 补源筛题入批（S1 现行版回指+四层去重通过）",
            est_input_tokens=1, target_unit_ids=[])
        try:
            prompt = _render_prompt_for_est(spec)
        except ValueError as exc:
            # 实际入口预检退回（如 94865 表格归属歧义）：不冻结、留原因
            precheck_returned.append({"task_id": tid, "seed_id": s["seed_id"],
                                      "doc": s["doc_id"], "group": spec.batch_dir.name,
                                      "reason": str(exc)[:160]})
            continue
        est_t = math.ceil(len(prompt) / 2.2)
        budget = est_t + 8192 + math.ceil((est_t + 8192) * 0.05)
        tasks.append({
            "task_id": tid, "seed_id": s["seed_id"], "group": f"input_g{i // 10}",
            "doc": s["doc_id"], "domain": s["domain"],
            "keep_chunks": keep, "kp": kp, "angle": "单事实核验",
            "prompt_chars": len(prompt), "est_input_tokens": est_t,
            "budget_total": budget, "prompt_sha256": sha(prompt)})
        n_ok += 1
    plan = sum(t["budget_total"] for t in tasks)
    manifest = {
        "schema_version": "d1-supply-freeze/1", "demand": 109950,
        "model_calls": 0,
        "basis": "255 颗补源种子离线筛题（回指/质量/四层去重）→ 统筹缺口冻结",
        "supply_package": {"file": SUPPLY.name, "sha256": SUPPLY_SHA},
        "gap_orchestration": {
            "candidate_gap": GAP,
            "old_seed_reuse_reserved": REUSE_MODERATE,
            "new_seed_target": TARGET_NEW, "selected": len(selected),
            "substitutes": len(substitutes),
            "substitutes_spec_only": [s["seed_id"] for s in substitutes],
        },
        "final_tasks": len(tasks), "tasks": tasks,
        "precheck_returned": {"count": len(precheck_returned),
                              "detail": precheck_returned},
        "numbering": {"start": f"QAD1-{NEXT_ID:04d}",
                      "rule": "0262 已占（109631）；新号顺延"},
        "eliminated": {"count": 255 - len(passed), "by_reason": dict(elim),
                       "detail": [v for v in verdicts
                                  if v["verdict"] == "eliminated"]},
        "domain_mix_selected": dict(sorted(dom.items())),
        "execution_version": {
            "model": "GLM-5.3", "temperature": 0.0, "seed": 20261029,
            "reasoning_effort": "low", "request_max_tokens": 8192,
            "sdk_max_retries": 0,
            "est_rule": "est=ceil(prompt_chars/2.2)；budget=est+8192+5% margin"},
        "budget": {"planned": plan, "hard_cap": plan + 1},
        "freeze_note": "确定性打包（FIXED_DT）；执行等单独授权"
                       "（建议 auth-qad1-109950-{n}-20261210）",
        "created_at": "2026-12-10T00:00:00+00:00",
    }
    members = {"d1_supply_freeze_109950_manifest.json":
               json.dumps(manifest, ensure_ascii=False, indent=1) + "\n",
               "screen_verdicts_109950.json":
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
    # 输入组已在渲染前落盘（供实际入口执行）
    print(f"预检退回 {len(precheck_returned)}（表格归属歧义等）")
    print(f"Σbudget={plan:,}｜硬上限 {plan + 1:,}｜冻结件 {PACK.name}｜"
          f"SHA-256 {sha_b(PACK.read_bytes())}")
    return 0


def _derive_kp(text: str) -> str:
    for sent in re.split(r"(?<=[。；])", text):
        s = sent.strip()
        if len(s) >= 12 and (MARK_ART.search(s) or MARK_NUM.search(s)):
            return s[:60]
    return text.strip()[:60]


if __name__ == "__main__":
    sys.exit(main())
