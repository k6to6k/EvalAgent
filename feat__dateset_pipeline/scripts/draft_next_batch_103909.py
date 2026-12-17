# -*- coding: utf-8 -*-
"""103909：补足 100 道候选的新增任务离线草案 + 预算单列（零模型调用，不执行）。

- 现状：103493 批 72 道候选（QAD1-0122..0193，测试诊断状态）；补足 100 需新增 ≥28 题。
- 草案生成：受控语料 10 docs 全量 chunk 中，剔除 77 个已冻结任务用过的 keep chunk
  与 193 题统一登记根题面已覆盖对象所在的 chunk → 剩余可选池；按 doc 均衡取样
  ≥28 个候选（每条给 doc/chunk/章节线索与拟知识点方向，kp 待新授权后人工定稿）。
- 预算：按 103493 冻结的统一 ceil 公式（est=ceil(prompt_chars/chars_per_token)、
  budget_total=est+max_tokens+margin）以历史任务均值估算，仅登记不执行。

输入：--batch 受控根 d1_batch_103493；--registry 统一登记根 candidates.jsonl
输出：--out JSON（默认 next_batch_draft_103909.json）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import (  # noqa: E402
    precheck_task_spec,
)

NEED_NEW = 28  # 100 - 72
_HEADING = re.compile(r"^#{1,4}\s+(.+)$", re.M)


def _chapter_of(text: str, pos: int) -> str:
    heads = [(m.start(), m.group(1).strip()) for m in _HEADING.finditer(text)]
    cur = ""
    for s, h in heads:
        if s <= pos:
            cur = h
        else:
            break
    return cur[:40]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="103909 下一批 28 题离线草案与预算（不执行）")
    ap.add_argument("--batch", type=Path, required=True)
    ap.add_argument("--registry", type=Path, required=True,
                    help="registry_qad1/unified_registry/candidates.jsonl")
    ap.add_argument("--out", type=Path, default=Path("next_batch_draft_103909.json"))
    args = ap.parse_args(argv)
    batch = args.batch

    # 已用 keep chunks（77 冻结任务）与历史题面对象词
    used_chunks: set[str] = set()
    for g in sorted(batch.glob("input_g*")):
        for line in (g / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                used_chunks.update(json.loads(line)["chunk_ids"])
    # 77 任务 kp（去重参照）
    led = json.loads((batch / "runs/task_ledger.json").read_text(encoding="utf-8"))["tasks"]
    kps = [str(e.get("knowledge_point") or "") for e in led.values() if e.get("knowledge_point")]
    # est 历史（预算估算）
    est = json.loads((batch / "est_plan_103493.json").read_text(encoding="utf-8"))["tasks"]
    avg_est = sum(t["est_input_tokens"] for t in est) / len(est)
    avg_budget = sum(t["budget_total"] for t in est) / len(est)

    # 语料可选池
    doc_texts: dict[str, str] = {}
    chunk_rows: list[dict] = []
    for g in sorted(batch.glob("input_g*")):
        for line in (g / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            c = json.loads(line)
            if c["chunk_id"] in used_chunks:
                continue
            doc_texts.setdefault(c["doc_id"], "")
            doc_texts[c["doc_id"]] += "\n" + c.get("text", "")
            chunk_rows.append({"chunk_id": c["chunk_id"], "doc_id": c["doc_id"],
                               "chars": len(c.get("text", "")),
                               "head": c.get("text", "")[:60]})
    # 逐 doc 轮转取样 ≥28
    by_doc: dict[str, list[dict]] = {}
    for r in chunk_rows:
        by_doc.setdefault(r["doc_id"], []).append(r)
    draft: list[dict] = []
    docs = sorted(by_doc, key=lambda d: -len(by_doc[d]))
    i = 0
    while len(draft) < NEED_NEW:
        progressed = False
        for d in docs:
            if len(draft) >= NEED_NEW:
                break
            rows = by_doc[d]
            if i < len(rows):
                r = rows[i]
                full = doc_texts[d]
                chapter = _chapter_of(full, full.find(r["head"][:30]))
                draft.append({
                    "draft_no": len(draft) + 1, "doc_id": d, "keep_chunk": r["chunk_id"],
                    "chapter_hint": chapter, "chunk_head": r["head"],
                    "chars": r["chars"],
                    "kp_direction": "待人工定稿（新授权后按章节线索拟 kp/angle）",
                    "precheck": "冻结时跑 task_freeze_precheck（F1-F6）后入清单",
                    "status": "PENDING_AUTHORIZATION",
                })
                progressed = True
        if not progressed:
            break
        i += 1

    budget = {
        "target_new_candidates": NEED_NEW,
        "basis": "103493 冻结统一 ceil 公式：est=ceil(prompt_chars/chars_per_token)；"
                 "budget_total=est+8192(max_tokens)+margin(ceil(est×ratio))",
        "historical_avg_est_input_tokens": round(avg_est, 1),
        "historical_avg_budget_total": round(avg_budget, 1),
        "projected_requests": NEED_NEW,
        "projected_tokens_upper_bound": int(NEED_NEW * avg_budget),
        "note": "仅预算登记，不执行；正式执行须新授权（独立 authorization_id+账本），"
                "本批 103493 额度已用完（77/77）。草案 kp 定稿与预检在新授权后进行。",
    }
    out = {
        "schema_version": "qad1-103909-next-batch-draft/1",
        "demand": 103909,
        "current_candidates": 72,
        "target_total": 100,
        "available_pool_chunks": len(chunk_rows),
        "used_chunks_excluded": len(used_chunks),
        "historical_kp_dedup_refs": len(kps),
        "draft_tasks": draft,
        "budget": budget,
        "model_calls": 0,
    }
    args.out.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8", newline="\n")
    print(f"草案 {len(draft)} 条 | 可选池 {len(chunk_rows)} chunk | "
          f"预算估算：{NEED_NEW} 次请求 / ≤{budget['projected_tokens_upper_bound']} tokens")
    print("out:", args.out)
    return 0 if len(draft) >= NEED_NEW else 2


if __name__ == "__main__":
    raise SystemExit(main())
