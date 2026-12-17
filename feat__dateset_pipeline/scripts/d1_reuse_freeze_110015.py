# -*- coding: utf-8 -*-
"""110015：37 个旧种复用考点离线冻结（零模型调用，只冻结不执行）。

对 109737 盘点出的适度口径剩余考点（remaining_kp_moderate_chunks）逐个：
- 用实际入口同构构造证据单元（build_evidence_unit_index）；
- 证据绑定（kp/条款/数值打分取前 3）+ 103909 门 + 证据覆盖考点核对；
- 生成 est/budget/指纹（est=ceil(chars/2.2)+8192+5%）；
- 确定性打包 d1_reuse_freeze_110015.zip（FIXED_DT，双跑一致）。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec, _render_prompt_for_est, _make_context)
from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    build_evidence_unit_index)
sys.path.insert(0, str(REPO / "scripts"))
from d1_precheck_common_110063 import runtime_precheck  # noqa: E402

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
ROOT = Path.home() / "maifast/private_corpora"
AUDIT = C / "customer-private/D1种子与考点盘点_109737.json"
PACK = C / "d1_reuse_freeze_110015.zip"
FIXED_DT = (2026, 12, 10, 0, 0, 0)
MARK_ART = re.compile(r"第[零一二三四五六七八九十百千0-9]+条")
NUM_UNIT = re.compile(r"\d+(?:\.\d+)?(?:天|日|个月|年|次|倍|%|元|万元)")


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def norm(t: str) -> str:
    return re.sub(r"[\s　]+", "", t or "")


def _score(text: str) -> int:
    s = 2 if MARK_ART.search(text) else 0
    return s + min(len(NUM_UNIT.findall(text)), 4)


def main() -> int:
    aud = json.loads(AUDIT.read_text(encoding="utf-8"))
    # 输入组定位：旧种的 chunk 文本来自盘面 corpus（含其原批输入组）
    chunks: dict[str, str] = {}
    chunk_rows: dict[str, dict] = {}
    _skip = {ROOT / "d1_batch_109950", ROOT / "d1_supply_exec_109970",
             ROOT / "d1_supply_exec_110015"}
    for f in ROOT.glob("**/corpus.jsonl"):
        if any(s_ in f.parents for s_ in _skip):
            continue  # 供给批/执行批 chunk 不在复用面
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                chunks.setdefault(r["chunk_id"], r.get("text", ""))
                # 只收契约完备行（provenance/text_sha256 在案）——盘面遗留的
                # 最小化 corpus 行不得抢先生效
                if r.get("provenance") and r.get("text_sha256"):
                    chunk_rows.setdefault(r["chunk_id"], r)
    seeds_index: dict[str, dict] = {}
    for q in ROOT.glob("**/seed_queue.jsonl"):
        if ROOT / "d1_batch_109950" in q.parents:
            continue
        for line in q.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                seeds_index.setdefault(r["seed_id"], r)
    # 为 _make_context 建临时输入组（每颗种子一组，10 颗上限内）
    import tempfile
    _base = Path.home() / "maifast/private_corpora/d1_reuse_prep_110015"
    _base.mkdir(parents=True, exist_ok=True)
    staged = _base / "groups"
    if staged.exists():
        import shutil
        shutil.rmtree(staged)
    staged.mkdir(parents=True)
    tasks, returned = [], []
    no = 0
    for d in aud["per_seed"]:
        rem = d.get("remaining_kp_moderate_chunks") or []
        if not rem:
            continue
        seed = seeds_index.get(d["seed_id"])
        if not seed:
            returned.append({"seed_id": d["seed_id"], "reason": "SEED_ROW_MISS"})
            continue
        g = staged / f"g{d['seed_id']}"
        g.mkdir(parents=True, exist_ok=True)
        with (g / "seed_queue.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(seed, ensure_ascii=False) + "\n")
        with (g / "corpus.jsonl").open("a", encoding="utf-8") as f:
            for c in seed.get("chunk_ids") or []:
                if c in chunk_rows:
                    f.write(json.dumps(chunk_rows[c], ensure_ascii=False) + "\n")
        for c in rem:
            if c not in chunks:
                returned.append({"seed_id": d["seed_id"], "chunk": c,
                                 "reason": "CHUNK_TEXT_MISS"})
                continue
            if c not in chunk_rows:
                returned.append({"task": spec0.task_id, "chunk": c,
                                 "reason": "CHUNK_ROW_CONTRACT_MISS"})
                continue
            kp = next((s for s in re.split(r"(?<=[。；])", chunks[c])
                       if len(s.strip()) >= 12), chunks[c][:60]).strip()[:60]
            keep = [c]
            spec0 = TaskSpec(
                task_id=f"R{no:04d}", batch_dir=g, seed_id=d["seed_id"],
                run_id=f"run-110015-R{no:04d}", keep_chunks=keep,
                restriction_chunks=[], contextual_chunks=[],
                knowledge_point=kp, angle="单事实核验", manual=True,
                manual_reason="110015 旧种复用考点离线冻结", est_input_tokens=1,
                target_unit_ids=[])
            no += 1
            try:
                ctx = _make_context(spec0)
                idx = build_evidence_unit_index(ctx)
            except ValueError as exc:
                returned.append({"task": spec0.task_id, "chunk": c,
                                 "reason": str(exc)[:100]})
                continue
            scored = sorted(((u.unit_id, _score(u.text or ""))
                             for e in idx.values() for u in e.units
                             if u.chunk_id == c), key=lambda x: -x[1])
            unit_ids = [u for u, _ in scored[:3]]
            if not unit_ids:
                returned.append({"task": spec0.task_id, "chunk": c,
                                 "reason": "NO_UNIT"})
                continue
            spec = TaskSpec(
                task_id=spec0.task_id, batch_dir=g, seed_id=d["seed_id"],
                run_id=spec0.run_id, keep_chunks=keep,
                restriction_chunks=[], contextual_chunks=[],
                knowledge_point=kp, angle="单事实核验", manual=True,
                manual_reason="110015 旧种复用考点离线冻结",
                est_input_tokens=1, target_unit_ids=unit_ids)
            prompt = _render_prompt_for_est(spec)
            est_t = math.ceil(len(prompt) / 2.2)
            budget = est_t + 8192 + math.ceil((est_t + 8192) * 0.05)
            _lk_idx = {c: chunks[c]}
            rep = runtime_precheck(
                spec, lambda cid: _lk_idx.get(cid, ""))
            if getattr(rep, "findings", None):
                f0 = rep.findings[0]
                returned.append({"task": spec.task_id, "chunk": c, "reason":
                                 f0.get("code") if isinstance(f0, dict)
                                 else getattr(f0, "code", "?")})
                continue
            if norm(kp)[:14] not in norm(chunks[c]):
                returned.append({"task": spec.task_id, "chunk": c,
                                 "reason": "KP_NOT_IN_EVIDENCE"})
                continue
            tasks.append({"task_id": spec.task_id, "seed_id": d["seed_id"],
                          "group": g.name, "doc": d["doc"], "chunk": c,
                          "keep_chunks": keep, "kp": kp,
                          "target_unit_ids": unit_ids,
                          "prompt_chars": len(prompt), "est_input_tokens": est_t,
                          "budget_total": budget, "prompt_sha256": sha(prompt)})
    plan = sum(t["budget_total"] for t in tasks)
    man = {
        "schema_version": "d1-reuse-freeze/1", "demand": 110015,
        "model_calls": 0,
        "basis": "109737 旧种复用考点（适度口径 37）逐个证据绑定+103909 门"
                 "离线冻结——只冻结不执行",
        "final_tasks": len(tasks), "tasks": tasks,
        "returned": {"count": len(returned), "detail": returned},
        "execution_version": {
            "model": "GLM-5.3", "temperature": 0.0, "seed": 20261029,
            "reasoning_effort": "low", "request_max_tokens": 8192,
            "sdk_max_retries": 0,
            "est_rule": "est=ceil(prompt_chars/2.2)；budget=est+8192+5%"},
        "budget": {"planned": plan, "hard_cap": plan + 1},
        "staging_dir": str(staged),
        "numbering": "执行时按统一编号顺延（本件 R#### 为规格号，题号在执行时"
                     "分配）",
        "freeze_note": "确定性打包；执行等单独授权",
        "created_at": "2026-12-10T00:00:00+00:00",
    }
    members = {"d1_reuse_freeze_110015_manifest.json":
               json.dumps(man, ensure_ascii=False, indent=1) + "\n"}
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
    print(f"旧种复用冻结：{len(tasks)} 考点（退回 {len(returned)}）｜"
          f"Σbudget={plan:,}｜硬上限 {plan + 1:,}")
    for r in returned[:6]:
        print("  退回:", r)
    print(f"冻结件：{PACK.name}｜SHA-256 {sha_b(PACK.read_bytes())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
