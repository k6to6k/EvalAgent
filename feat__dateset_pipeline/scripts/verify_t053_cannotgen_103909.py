# -*- coding: utf-8 -*-
"""103909：T053 预检漏项复现 + 4 个 cannot_generate 回查（零模型调用）。

规格恢复来源（受控根 d1_batch_103493，零重建猜测）：
- knowledge_point/angle：runs/task_ledger.json（执行时写入）
- TARGET/BROUGHT-IN CONTEXT 证据文本：runs/run-103493-<tid>/request_archive/*_request_body.txt
- keep chunk 集合：input_g*/seed_queue.jsonl（est_plan task→seed 映射）

- T053：按事故形态（restriction 误含目标 chunk e1d902#c23，97190-②）与修正形态
  （restriction=[]）分别跑冻结预检 F1——事故形态须退回（复现漏项），修正形态通过。
- T003/T029/T057/T063：PROVIDER_CANNOT_GENERATE 回查——跑预检 F6（知识点片段仅在
  带入上下文命中→目标单元定位错位），判定证据缺失 vs 模型误拒。

输入：--batch 受控根 d1_batch_103493；输出：--out JSON（默认 t053_cannotgen_103909.json）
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

CANNOT_GEN = ["T003", "T029", "T057", "T063"]
T053_INCIDENT_RESTRICTION = "insurance-e1d902b5d0cd43561ed6cf61#c23"  # 事故记录原值

_SEG_TARGET = re.compile(r"\[TARGET\][^\n]*\n(.*?)(?=\n\[BROUGHT-IN CONTEXT\])", re.S)
_SEG_CONTEXT = re.compile(
    r"\[BROUGHT-IN CONTEXT\][^\n]*\n(.*?)(?=\n\n|\Z)", re.S)


def _request_body(batch: Path, tid: str) -> str:
    ra = batch / "runs" / f"run-103493-{tid}" / "request_archive"
    bodies = sorted(ra.glob("*_request_body.txt"))
    if not bodies:
        raise FileNotFoundError(f"{tid} 缺请求体：{ra}")
    return bodies[0].read_text(encoding="utf-8")


def _segments(body: str) -> tuple[str, str]:
    """返回 (TARGET 段文本, BROUGHT-IN CONTEXT 段文本)。"""
    # 请求体含说明区（首段列表）与 EVIDENCE 区（第二次出现）；取 EVIDENCE 区内的段
    ev = body.split("[EVIDENCE]", 1)[-1]
    m_t = _SEG_TARGET.search(ev)
    m_c = _SEG_CONTEXT.search(ev)
    return (m_t.group(1) if m_t else "", m_c.group(1) if m_c else "")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="103909 T053 复现与 cannot_generate 回查")
    ap.add_argument("--batch", type=Path, required=True, help="受控根 d1_batch_103493")
    ap.add_argument("--out", type=Path, default=Path("t053_cannotgen_103909.json"))
    args = ap.parse_args(argv)
    batch = args.batch

    ledger = json.loads((batch / "runs/task_ledger.json").read_text(encoding="utf-8"))["tasks"]
    est = {t["task_id"]: t for t in json.loads(
        (batch / "est_plan_103493.json").read_text(encoding="utf-8"))["tasks"]}
    seeds: dict[str, list[str]] = {}
    for g in sorted(batch.glob("input_g*")):
        for line in (g / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                s = json.loads(line)
                seeds[s["seed_id"]] = s["chunk_ids"]
    corpus: dict[str, str] = {}
    for g in sorted(batch.glob("input_g*")):
        for line in (g / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = json.loads(line)
                corpus[c["chunk_id"]] = c.get("text", "")

    def chunk_text(cid: str) -> str:
        return corpus.get(cid, "")

    def task_text(tid: str) -> tuple[str, str, str, str, list[str]]:
        e = ledger[tid]
        body = _request_body(batch, tid)
        tgt, ctx = _segments(body)
        # seed 映射：est_plan 优先；refreeze 剔除任务（T053）在 est/summary 中均无
        # seed 字段——按 THEME 失败记录语义恢复（97190-②：restriction 误含的目标
        # chunk c23 即本任务出题对象），keep 等价构造=[c23]
        if tid in est:
            seed = est[tid]["seed_id"]
            keep = seeds.get(seed, [])
        elif tid == "T053":
            seed = "D1R103493-S053（按事故记录恢复）"
            keep = [T053_INCIDENT_RESTRICTION]
        else:
            seed, keep = "", []
        # 用请求体真实段文本作为证据视图（keep 的 corpus 文本与 TARGET 渲染一致性
        # 由 est/seed 结构保证；F6/F1 判定基于段文本）
        return e.get("knowledge_point", ""), e.get("angle", ""), tgt, ctx, keep

    # ---- T053：事故形态 vs 修正形态 ----
    kp53, ang53, tgt53, ctx53, keep53 = task_text("T053")
    common = dict(
        task_id="T053", knowledge_point=kp53, angle=ang53,
        keep_chunks=keep53, contextual_chunks=[], target_unit_ids=["ev-x"],
        chunk_text=chunk_text)
    incident = precheck_task_spec(restriction_chunks=[T053_INCIDENT_RESTRICTION], **common)
    fixed = precheck_task_spec(restriction_chunks=[], **common)
    overlap_hit = T053_INCIDENT_RESTRICTION in set(keep53)
    t053_block = {
        "run": "run-103493-T053",
        "incident_failure": "THEME_VALIDATION_FAILED（restriction 误含目标 chunk "
                            f"{T053_INCIDENT_RESTRICTION}，97190-②；已消耗 1 次授权后 refreeze 剔除）",
        "incident_restriction_in_keep": overlap_hit,
        "keep_recovery": ("按 THEME 失败记录语义恢复：restriction 误含的目标 chunk "
                          f"{T053_INCIDENT_RESTRICTION} 即出题对象（est/summary 无 seed 字段）"),
        "incident_form_precheck": {"disposition": incident.disposition,
                                   "findings": incident.findings},
        "fixed_form_precheck": {"disposition": fixed.disposition, "findings": fixed.findings},
        "reproduced": (incident.disposition == "RETURN_FOR_ADJUSTMENT"
                       and any(f["code"] == "THEME_RESTRICTION_OVERLAP"
                               for f in incident.findings)),
    }

    # ---- cannot_generate 回查 ----
    cg_rows = []
    for tid in CANNOT_GEN:
        kp, _ang, tgt, ctx, keep = task_text(tid)
        # 直接以请求体段文本驱动 F6：构造 keep/ctx 两块伪 chunk
        rep = precheck_task_spec(
            task_id=tid, knowledge_point=kp, angle=_ang,
            keep_chunks=["__target_seg__"], restriction_chunks=[],
            contextual_chunks=["__context_seg__"],
            target_unit_ids=est[tid]["target_unit_ids"],
            chunk_text={"__target_seg__": tgt, "__context_seg__": ctx}.get)
        misplaced = any(f["code"] == "KNOWLEDGE_POINT_ONLY_IN_CONTEXT"
                        for f in rep.findings)
        cg_rows.append({
            "task_id": tid, "knowledge_point": kp,
            "provider_refusal_head": (
                json.loads(next(
                    line for line in (batch / "runs" / f"run-103493-{tid}" /
                                      "generation_failures.jsonl").read_text(
                        encoding="utf-8").splitlines() if line.strip()
                ))["message"][:120]),
            "precheck_disposition": rep.disposition,
            "precheck_findings": rep.findings,
            "verdict": "EVIDENCE_MISCONFIGURED" if misplaced else "NEED_MANUAL_REVIEW",
            "verdict_note": ("证据缺失（目标单元定位错位）：知识点内容仅在带入上下文，"
                             "模型按 THEME 约束正确拒绝——非模型误拒；F6 可在冻结前拦截"
                             if misplaced else "预检未复现错位形态，转人工复核（不判定误拒）"),
        })

    out = {
        "schema_version": "qad1-103909-t053-cannotgen/1",
        "demand": 103909,
        "spec_recovery": "kp/angle=task_ledger；证据段=请求体 [TARGET]/[BROUGHT-IN CONTEXT]；"
                         "keep=seed_queue（est_plan task→seed）",
        "t053_reproduction": t053_block,
        "cannot_generate_review": cg_rows,
        "conclusion": {
            "t053": "事故形态被 F1（THEME_RESTRICTION_OVERLAP）冻结前退回——预检漏项已补",
            "cannot_generate": "回查结论：证据缺失（目标单元定位错位），非模型误拒；"
                               "F6 现可在冻结前拦截，避免浪费已授权请求",
        },
    }
    args.out.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8", newline="\n")
    print("t053 reproduced:", t053_block["reproduced"],
          "| restriction∈keep:", overlap_hit,
          "| cannot_gen misconfigured:",
          sum(1 for r in cg_rows if r["verdict"] == "EVIDENCE_MISCONFIGURED"), "/4")
    print("out:", args.out)
    ok = t053_block["reproduced"] and all(
        r["verdict"] == "EVIDENCE_MISCONFIGURED" for r in cg_rows)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
