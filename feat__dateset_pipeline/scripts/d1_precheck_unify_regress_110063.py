# -*- coding: utf-8 -*-
"""110063：统一预检口径回归（反例=QAD1-0327；正例=35 复用规格+79 实跑通过题）。

- 反例：0327 v2 规格（target_unit_ids 在案）在统一口径下必须 TIER 退回
  （与运行时一致）；旧口径（不传视图）确认为放行——差异复现留档。
- 正例：35 道复用规格 + 110015 批 79 道 accepted 任务的规格统一口径全过。
零模型调用。
"""
from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))
from d1_precheck_common_110063 import runtime_precheck  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.pack_runner import TaskSpec  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import (  # noqa: E402
    precheck_task_spec)

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
ROOT = Path.home() / "maifast/private_corpora"


def lookup_for(base: Path, groups: set[str]):
    idx = {}
    for g in groups:
        f = base / g / "corpus.jsonl"
        if f.exists():
            for line in f.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    idx[r["chunk_id"]] = r.get("text", "")
    return lambda cid: idx.get(cid, "")


def main() -> int:
    # —— 反例 0327（v2 冻结原规格）——
    with zipfile.ZipFile(C / "d1_supply_freeze_109970_v2.zip") as zf:
        v2 = json.loads(zf.read("d1_supply_freeze_109970_v2_manifest.json"))
    r327 = next(t for t in v2["tasks"] if t["task_id"] == "QAD1-0327")
    spec327 = TaskSpec(
        task_id=r327["task_id"], batch_dir=ROOT / "d1_batch_109950" / r327["group"],
        seed_id=r327["seed_id"], run_id=f"run-109950-{r327['task_id']}",
        keep_chunks=r327["keep_chunks"], restriction_chunks=[],
        contextual_chunks=[], knowledge_point=r327["kp"], angle=r327["angle"],
        manual=True, manual_reason="109950 补源筛题入批（S1 现行版回指+四层去重通过）",
        est_input_tokens=r327["est_input_tokens"],
        target_unit_ids=r327["target_unit_ids"])
    lk = lookup_for(ROOT / "d1_batch_109950", {r327["group"]})
    unified = runtime_precheck(spec327, lk)
    old_style = precheck_task_spec(
        task_id=spec327.task_id, knowledge_point=spec327.knowledge_point,
        angle=spec327.angle, keep_chunks=spec327.keep_chunks,
        restriction_chunks=[], contextual_chunks=[],
        target_unit_ids=spec327.target_unit_ids, chunk_text=lk)
    u_find = unified.findings or []
    o_find = old_style.findings or []
    u_codes = [f.get("code") for f in u_find]
    assert "TIER_UNIT_EVIDENCE_MISSING" in u_codes, f"统一口径未拦 0327: {u_codes}"
    assert not o_find, "旧口径应放行（差异复现前提）"
    print(f"反例 0327：旧口径放行（差异复现）✓｜统一口径拦截 "
          f"{u_codes} ✓（与运行时一致）")

    # —— 正例 1：35 复用规格 ——
    with zipfile.ZipFile(C / "d1_reuse_freeze_110015.zip") as zf:
        reuse = json.loads(zf.read("d1_reuse_freeze_110015_manifest.json"))
    groups = {t["group"] for t in reuse["tasks"]}
    lk_r = lookup_for(ROOT / "d1_reuse_prep_110015/groups", groups)
    ok = 0
    for t in reuse["tasks"]:
        spec = TaskSpec(
            task_id=t["task_id"],
            batch_dir=ROOT / "d1_reuse_prep_110015/groups" / t["group"],
            seed_id=t["seed_id"], run_id=f"run-110015-{t['task_id']}",
            keep_chunks=t["keep_chunks"], restriction_chunks=[],
            contextual_chunks=[], knowledge_point=t["kp"],
            angle=t.get("angle") or "单事实核验",
            manual=True, manual_reason="110015 旧种复用考点离线冻结",
            est_input_tokens=t["est_input_tokens"],
            target_unit_ids=t["target_unit_ids"])
        rep = runtime_precheck(spec, lk_r)
        assert not (rep.findings or []), f"{t['task_id']} {rep.findings}"
        ok += 1
    print(f"正例 1：35 复用规格统一口径全过 ✓（{ok}/35）")

    # —— 正例 2：79 accepted 任务的 v2 规格（实跑已过运行时门）——
    B = ROOT / "d1_supply_exec_110015"
    acc_tasks = set()
    led = json.loads((B / "runs/task_ledger.json").read_text(encoding="utf-8"))
    for t, e in led["tasks"].items():
        if e.get("status") == "DONE" and e.get("accepted") == 1:
            acc_tasks.add(t)
    v2map = {t["task_id"]: t for t in v2["tasks"]}
    lk2 = lookup_for(ROOT / "d1_batch_109950",
                     {v2map[t]["group"] for t in acc_tasks if t in v2map})
    n2 = 0
    for tid in sorted(acc_tasks):
        r = v2map.get(tid)
        if not r:
            continue
        spec = TaskSpec(
            task_id=r["task_id"], batch_dir=ROOT / "d1_batch_109950" / r["group"],
            seed_id=r["seed_id"], run_id=f"run-109950-{r['task_id']}",
            keep_chunks=r["keep_chunks"], restriction_chunks=[],
            contextual_chunks=[], knowledge_point=r["kp"], angle=r["angle"],
            manual=True, manual_reason="109950 补源筛题入批（S1 现行版回指+四层去重通过）",
            est_input_tokens=r["est_input_tokens"],
            target_unit_ids=r["target_unit_ids"])
        rep = runtime_precheck(spec, lk2)
        assert not (rep.findings or []), f"{tid} {rep.findings}"
        n2 += 1
    print(f"正例 2：79 accepted 规格统一口径全过 ✓（{n2}/{len(acc_tasks)}）")
    print("回归结论：统一口径=运行时行为；反例拦截、正例零误伤")
    return 0


if __name__ == "__main__":
    sys.exit(main())
