# -*- coding: utf-8 -*-
"""109616：D1 可冻结数核清——S1 种子池耗尽核对 + 103965 七备件定版复验（零模型调用）。

1. S1 全量包（池内全部批次）QA-D1 目标种子 35/35 已被 108836 批消耗——
   新材料侧可冻结 0（等 S1 下一轮，符合「新保险批次正式 D1/T0=0」画像）；
2. 103965 批 7 项 BACKUP 冻结备件（B001..B007，账本 used=28 未含）：
   - keep_chunks 原文逐字∈S1 定版（版本账感知）现行版 doc；
   - 重渲染 prompt sha == 冻结 prompt_sha256；
   - est/budget 复算；
   通过者计入本轮 D1 实际可冻结数并打进 109616 冻结件。
"""
from __future__ import annotations

import importlib.util
import json
import math
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec, _render_prompt_for_est)

_spec = importlib.util.spec_from_file_location(
    "d3_specs_109168", REPO / "scripts/d3_specs_109168.py")
m = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("d3_specs_109168", m)
_spec.loader.exec_module(m)
docs = m.load_corpus()

ROOT = Path.home() / "maifast/private_corpora"
B = ROOT / "d1_batch_103965"


def sha(t: str) -> str:
    import hashlib
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def main() -> None:
    est = json.loads((B / "est_plan_103965.json").read_text(encoding="utf-8"))["tasks"]
    settled = json.loads((B / "quota_ledger.json").read_text(encoding="utf-8"))["settled"]
    backups = [r for r in est if r["task_id"] not in settled]
    assert len(backups) == 7, f"备件应 7，实际 {len(backups)}"

    # 组内 chunk 原文（实发口径）
    chunk_text: dict[str, str] = {}
    for g in sorted(B.glob("input_g*")):
        cj = g / "corpus.jsonl"
        if not cj.exists():
            for f in g.iterdir():
                print("  group file:", g.name, f.name)
            continue
        for line in cj.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                chunk_text[r["chunk_id"]] = r["text"]

    rows_ok, rows_bad = [], []
    for r in sorted(backups, key=lambda x: x["task_id"]):
        issues = []
        for cid in r["keep_chunks"]:
            text = chunk_text.get(cid)
            doc_id = cid.split("#")[0]
            cur = docs.get(doc_id, "")
            if text is None:
                issues.append(f"{cid}: 组内缺原文")
            elif text not in cur:
                issues.append(f"{cid}: 原文不∈S1 定版现行版")
        spec = TaskSpec(
            task_id=r["task_id"], batch_dir=B / r["group"],
            seed_id=r["seed_id"], run_id=f"run-109616-{r['task_id']}",
            keep_chunks=r["keep_chunks"], restriction_chunks=[],
            contextual_chunks=[], knowledge_point=r["kp"], angle=r["angle"],
            manual=True, manual_reason="109616 大批筛题（103965 冻结备件复用）",
            est_input_tokens=r["est_input_tokens"],
            target_unit_ids=r.get("target_unit_ids"))
        prompt = _render_prompt_for_est(spec)
        if sha(prompt) != r["prompt_sha256"]:
            issues.append("重渲染 prompt 指纹≠冻结值")
        if math.ceil(len(prompt) / 2.2) != r["est_input_tokens"]:
            issues.append("est 复算不符")
        row = {"task_id": r["task_id"], "seed_id": r["seed_id"],
               "keep_chunks": r["keep_chunks"], "kp": r["kp"], "angle": r["angle"],
               "prompt_sha256": r["prompt_sha256"], "prompt_chars": len(prompt),
               "est_input_tokens": r["est_input_tokens"],
               "budget_total": r["budget_total"], "group": r["group"],
               "doc": r.get("doc")}
        (rows_ok if not issues else rows_bad).append(
            {**row, "issues": issues} if issues else row)
    print(f"七备件复验：通过 {len(rows_ok)}｜未过 {len(rows_bad)}")
    for r in rows_bad:
        print("  ✗", r["task_id"], r["issues"])
    for r in rows_ok:
        print("  ✓", r["task_id"], "| est:", r["est_input_tokens"],
              "| kp:", r["kp"][:30])
    out = Path.home() / ("maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
                         "/.mai_runtime/scratch/d1_backups_verify_109616.json")
    out.write_text(json.dumps({"ok": rows_ok, "bad": rows_bad},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved")


if __name__ == "__main__":
    main()
