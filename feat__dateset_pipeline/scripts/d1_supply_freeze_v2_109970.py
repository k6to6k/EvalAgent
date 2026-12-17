# -*- coding: utf-8 -*-
"""109970：供给批冻结件 v2（补 target_unit_ids，零模型调用）。

背景：109970 授权执行 d1_supply_freeze_109950.zip（SHA 6e0a2056…），实际
入口 103909 冻结预检将 84 题全部退回（TARGET_UNIT_REQUIRED：target_unit_ids
为空，多对象证据下不猜测）——0 发送、0 实耗、账本 used=0/84（按规则保全）。

v2：对每题用实际入口同构离线构造证据单元索引（build_evidence_unit_index），
按 keep_chunks∩kp 选定单元 id 回填 spec，重渲染 prompt（指纹/est/budget 随之
更新），出 v2 冻结件——**执行等重新授权**（授权 SHA 以 v2 为准）。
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

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
ROOT = Path.home() / "maifast/private_corpora"
SRC_BATCH = ROOT / "d1_batch_109950"
FREEZE_V1 = C / "d1_supply_freeze_109950.zip"
V1_SHA = ("6e0a2056b479f304efca1d15ef736f6194e220ca41762846ac4492b098b746"
          "91")
PACK = C / "d1_supply_freeze_109970_v2.zip"
FIXED_DT = (2026, 12, 10, 0, 0, 0)
MARK_ART = re.compile(r"第[零一二三四五六七八九十百千0-9]+条")
NUM_UNIT = re.compile(r"\d+(?:\.\d+)?(?:天|日|个月|年|次|倍|%|元|万元)")


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _score(unit_text: str, kp: str) -> int:
    t = unit_text
    s = 0
    if MARK_ART.search(t):
        s += 2
    s += min(len(NUM_UNIT.findall(t)), 4)
    k = re.sub(r"[\s　]+", "", kp)[:24]
    if k and k in re.sub(r"[\s　]+", "", t):
        s += 4
    return s


_LOOKUP_CACHE: dict[str, dict[str, str]] = {}


def _group_lookup(group: str):
    if group not in _LOOKUP_CACHE:
        idx = {}
        f = SRC_BATCH / group / "corpus.jsonl"
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                idx[r["chunk_id"]] = r.get("text", "")
        _LOOKUP_CACHE[group] = idx
    idx = _LOOKUP_CACHE[group]
    return lambda cid: idx.get(cid, "")


def main() -> int:
    assert sha_b(FREEZE_V1.read_bytes()) == V1_SHA
    with zipfile.ZipFile(FREEZE_V1) as zf:
        man1 = json.loads(zf.read("d1_supply_freeze_109950_manifest.json"))
    tasks, returned = [], []
    for r in man1["tasks"]:
        spec = TaskSpec(
            task_id=r["task_id"], batch_dir=SRC_BATCH / r["group"],
            seed_id=r["seed_id"], run_id=f"run-109950-{r['task_id']}",
            keep_chunks=r["keep_chunks"], restriction_chunks=[],
            contextual_chunks=[], knowledge_point=r["kp"],
            angle=r["angle"], manual=True,
            manual_reason="109950 补源筛题入批（S1 现行版回指+四层去重通过）",
            est_input_tokens=r["est_input_tokens"], target_unit_ids=[])
        try:
            ctx = _make_context(spec)
            idx = build_evidence_unit_index(ctx)
        except ValueError as exc:
            returned.append({"task_id": r["task_id"], "reason": str(exc)[:140]})
            continue
        # 候选单元：落在 keep_chunks 内，按 kp/条款/数值打分取前 3
        keep = set(r["keep_chunks"])
        scored = sorted(
            ((u.unit_id, _score(u.text or "", r["kp"]))
             for eidx in idx.values() for u in eidx.units
             if u.chunk_id in keep),
            key=lambda x: -x[1])
        unit_ids = [u for u, sc in scored[:3] if sc > 0] or \
            [u for u, _ in scored[:1]]
        assert unit_ids, f"{r['task_id']} 无可用证据单元"
        spec = TaskSpec(
            task_id=r["task_id"], batch_dir=SRC_BATCH / r["group"],
            seed_id=r["seed_id"], run_id=f"run-109950-{r['task_id']}",
            keep_chunks=r["keep_chunks"], restriction_chunks=[],
            contextual_chunks=[], knowledge_point=r["kp"],
            angle=r["angle"], manual=True,
            manual_reason="109950 补源筛题入批（S1 现行版回指+四层去重通过）",
            est_input_tokens=r["est_input_tokens"], target_unit_ids=unit_ids)
        prompt = _render_prompt_for_est(spec)
        est_t = math.ceil(len(prompt) / 2.2)
        budget = est_t + 8192 + math.ceil((est_t + 8192) * 0.05)
        # 103909 门离线前跑：真实退回（如 SOURCE_TOKEN_LOSS）不进冻结
        from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck \
            import precheck_task_spec
        _lk = _group_lookup(r["group"])
        rep = precheck_task_spec(
            task_id=r["task_id"], knowledge_point=r["kp"], angle=r["angle"],
            keep_chunks=r["keep_chunks"], restriction_chunks=[],
            contextual_chunks=[], target_unit_ids=unit_ids, chunk_text=_lk)
        findings = getattr(rep, "findings", None) or []
        if findings:
            f0 = findings[0]
            code = f0.get("code") if isinstance(f0, dict) else getattr(
                f0, "code", "?")
            returned.append({"task_id": r["task_id"], "reason": code})
            continue
        tasks.append({**{k: r[k] for k in ("task_id", "seed_id", "group", "doc",
                                            "domain", "keep_chunks", "kp",
                                            "angle")},
                      "target_unit_ids": unit_ids,
                      "prompt_chars": len(prompt), "est_input_tokens": est_t,
                      "budget_total": budget, "prompt_sha256": sha(prompt)})
    plan = sum(t["budget_total"] for t in tasks)
    man = {
        "schema_version": "d1-supply-freeze-v2/1", "demand": 109970,
        "model_calls": 0,
        "basis": "109970 授权执行 v1 被 103909 门全退回（TARGET_UNIT_REQUIRED，"
                 "0 发送 0 实耗）→ 离线补 target_unit_ids 重建冻结",
        "v1": {"file": "d1_supply_freeze_109950.zip", "sha256": V1_SHA,
               "exec_outcome": "84/84 SKIPPED_PRECHECK_RETURN（0 调用）",
               "ledger": "private_corpora/d1_supply_exec_109970（used=0/84）"},
        "unit_selection": "build_evidence_unit_index（实际入口同构）∩keep_chunks，"
                          "按 kp 命中/条款/数值打分取前 3（≥1 兜底）",
        "final_tasks": len(tasks), "tasks": tasks,
        "precheck_returned_offline": {"count": len(returned),
                                       "detail": returned},
        "numbering": man1["numbering"],
        "domain_mix_selected": man1["domain_mix_selected"],
        "execution_version": man1["execution_version"],
        "budget": {"planned": plan, "hard_cap": plan + 1},
        "freeze_note": "执行等重新授权（建议 auth-qad1-109970-{n}-20261210，"
                       "绑定本 v2 SHA）；本轮零模型调用",
        "created_at": "2026-12-10T00:00:00+00:00",
    }
    members = {"d1_supply_freeze_109970_v2_manifest.json":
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
    print(f"v2 冻结：{len(tasks)} 题（离线退回 {len(returned)}）｜Σbudget={plan:,}"
          f"｜硬上限 {plan + 1:,}")
    for r in returned[:4]:
        print("  退回:", r["task_id"], r["reason"][:60])
    print(f"冻结件：{PACK.name}｜SHA-256 {sha_b(PACK.read_bytes())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
