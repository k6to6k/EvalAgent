# -*- coding: utf-8 -*-
"""103948：下批真实入口验证（零模型调用）。

1. run_batch 显式 freeze_precheck=True：用 T053（事故形态）与 T003/T029/T057/T063
   （真实规格：kp/angle=账本，keep/contextual/证据=请求体+seed_queue）构造 TaskSpec
   ——五任务须全部 SKIPPED_PRECHECK_RETURN（调用前退回）、零 provider 调用、
   账本落盘 freeze_precheck_summary。
2. 真实打包入口：复制受控根 run-103493-T001（QAD1-0138 r1，presubmit BLOCK）到
   输出目录 → build_s3_intake → blocking_findings 须含 PRESUBMIT_*（送审被阻止）。

输入：--batch 受控根 d1_batch_103493；--out-dir 验证输出目录
输出：real_entry_verification_103948.json
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)
from openkb_eval.datasets.builder.s2_generate.s3_intake import build_s3_intake  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import (  # noqa: E402
    precheck_task_spec,
)

T053_RESTRICTION = "insurance-e1d902b5d0cd43561ed6cf61#c23"
CANNOT_GEN = ["T003", "T029", "T057", "T063"]
_SEG_TARGET = re.compile(r"\[TARGET\][^\n]*\n(.*?)(?=\n\[BROUGHT-IN CONTEXT\])", re.S)
_SEG_CONTEXT = re.compile(r"\[BROUGHT-IN CONTEXT\][^\n]*\n(.*?)(?=\n\n|\Z)", re.S)


class _NoCallProvider:
    """任何调用都视为验证失败（退回任务不得触达 provider）。"""

    model_name = "no-call-guard"

    def __getattr__(self, name):  # pragma: no cover
        raise AssertionError(f"退回任务不得调用 provider（触达 {name}）")


def _body(batch: Path, tid: str) -> str:
    ra = batch / "runs" / f"run-103493-{tid}" / "request_archive"
    return sorted(ra.glob("*_request_body.txt"))[0].read_text(encoding="utf-8")


def _segments(body: str) -> tuple[str, str]:
    ev = body.split("[EVIDENCE]", 1)[-1]
    m_t = _SEG_TARGET.search(ev)
    m_c = _SEG_CONTEXT.search(ev)
    return (m_t.group(1) if m_t else "", m_c.group(1) if m_c else "")


def _contextual_chunk_ids(group: Path, keep: list[str], ctx_text: str) -> list[str]:
    """从请求体 BROUGHT-IN CONTEXT 渲染单元文本反查 corpus，恢复真实 contextual chunk id。

    S1 为窗口重叠渲染——keep chunk 与相邻 chunk 文本重叠。渲染防护要求
    contextual ⊆ keep（可渲染），故反查**优先在 keep 内命中**；keep 内无命中的
    单元才登记 corpus 相邻 chunk（该形态真实入口将被渲染防护拒绝，如实返回）。
    """
    corpus: dict[str, str] = {}
    for cline in (group / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
        if cline.strip():
            c = json.loads(cline)
            corpus[c["chunk_id"]] = re.sub(r"\s+", "", c.get("text", ""))
    ctx_ids: list[str] = []
    for line in ctx_text.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        needle = re.sub(r"\s+", "", parts[1])[:48]
        if len(needle) < 12:
            continue
        keep_hit = next((cid for cid in keep if needle in corpus.get(cid, "")), None)
        if keep_hit:
            if keep_hit not in ctx_ids:
                ctx_ids.append(keep_hit)
            continue
        for cid, text in corpus.items():
            if cid not in ctx_ids and needle in text:
                ctx_ids.append(cid)
                break
    return ctx_ids


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="103948 真实入口验证（freeze_precheck+打包拦截）")
    ap.add_argument("--batch", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("real_entry_verification_103948.json"))
    args = ap.parse_args(argv)
    batch, out_dir = args.batch, args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    ledger = json.loads((batch / "runs/task_ledger.json").read_text(encoding="utf-8"))["tasks"]
    est = {t["task_id"]: t for t in json.loads(
        (batch / "est_plan_103493.json").read_text(encoding="utf-8"))["tasks"]}
    seeds: dict[str, list[str]] = {}
    groups: dict[str, Path] = {}
    for g in sorted(batch.glob("input_g*")):
        for line in (g / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                s = json.loads(line)
                seeds[s["seed_id"]] = s["chunk_ids"]
                groups[s["seed_id"]] = g

    # ---- ① run_batch 真实入口（freeze_precheck=True）----
    specs: list[TaskSpec] = []
    meta: list[dict] = []
    # T053：事故形态（restriction 误含目标 chunk；keep 按事故记录语义=[c23]）
    e53 = ledger["T053"]
    seed53 = seeds.get(f"D1R103493-S053") or next(
        (v for k, v in seeds.items() if k.endswith("-S053")), [T053_RESTRICTION])
    specs.append(TaskSpec(
        task_id="T053", batch_dir=groups[next(k for k, v in seeds.items() if v == seed53)] if seed53 in seeds.values() else list(groups.values())[0],
        seed_id="D1R103493-S053", run_id="run-103493-T053",
        keep_chunks=seed53, restriction_chunks=[T053_RESTRICTION], contextual_chunks=[],
        knowledge_point=e53["knowledge_point"], angle=e53.get("angle", ""),
        est_input_tokens=800,
        target_unit_ids=[],  # T053 真实 target_unit_ids 已随 refreeze 剔除不可恢复——
        # 预检以 F1（限制集重叠）为核心复现锚；F5（目标缺失）同步触发如实登记
    ))
    meta.append({"task_id": "T053", "expected_finding": "THEME_RESTRICTION_OVERLAP"})
    # 4 个证据定位错位任务：真实规格恢复（kp/angle=账本；keep=seed chunks；
    # contextual=从请求体 BROUGHT-IN CONTEXT 渲染单元文本反查 corpus 的真实 chunk id）
    for tid in CANNOT_GEN:
        e = ledger[tid]
        seed = est[tid]["seed_id"]
        keep = seeds[seed]
        _tgt, ctx = _segments(_body(batch, tid))
        ctx_ids = _contextual_chunk_ids(groups[seed], keep, ctx)
        corpus_text = {}
        for cline in (groups[seed] / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
            if cline.strip():
                c = json.loads(cline)
                corpus_text[c["chunk_id"]] = c.get("text", "")
        pre = precheck_task_spec(
            task_id=tid, knowledge_point=e["knowledge_point"], angle=e.get("angle", ""),
            keep_chunks=keep, restriction_chunks=[],
            contextual_chunks=ctx_ids, target_unit_ids=est[tid]["target_unit_ids"],
            chunk_text=corpus_text.get)
        specs.append(TaskSpec(
            task_id=tid, batch_dir=groups[seed], seed_id=seed, run_id=f"run-103493-{tid}",
            keep_chunks=keep, restriction_chunks=[], contextual_chunks=ctx_ids,
            knowledge_point=e["knowledge_point"], angle=e.get("angle", ""),
            est_input_tokens=int(est[tid]["est_input_tokens"]),
            target_unit_ids=est[tid]["target_unit_ids"],
        ))
        meta.append({"task_id": tid, "expected_finding": "KNOWLEDGE_POINT_ONLY_IN_CONTEXT",
                     "contextual_recovered": ctx_ids,
                     "direct_precheck": {"disposition": pre.disposition,
                                         "findings": [f["code"] for f in pre.findings]}})

    gate_root = out_dir / "gate_run"
    if gate_root.exists():
        shutil.rmtree(gate_root)  # 幂等：清除上次运行的账本（SKIPPED 状态不重检）
    gate_root.mkdir(parents=True, exist_ok=True)
    registry = gate_root / "registry"
    registry.mkdir(exist_ok=True)
    (registry / "old_run").mkdir(exist_ok=True)
    (registry / "old_run" / "candidates.jsonl").write_text("", encoding="utf-8")
    # 环境变量与模型配置：复用 _trial_env（无真实调用）
    sys.path.insert(0, str(REPO / "tests" / "unit"))
    from test_s2_insurance_d1_private_e2e_93161 import _trial_env  # noqa: E402

    with _trial_env():
        led = run_batch(
            specs, output_root=gate_root / "out", id_scan_root=registry,
            provider=_NoCallProvider(), pre_call_cap=100, freeze_precheck=True,
        )
    rows = []
    for m in meta:
        tid = m["task_id"]
        entry = led["tasks"][tid]
        rows.append({
            "task_id": tid,
            "expected_finding": m["expected_finding"],
            "status": entry.get("status"),
            "precheck_findings": [f["code"] for f in (entry.get("precheck_findings") or [])],
            "requests_made": entry.get("requests_made") or 0,
            "note": entry.get("note", ""),
        })
    ledger_path = gate_root / "out" / "task_ledger.json"
    ledger_disk = json.loads(ledger_path.read_text(encoding="utf-8"))
    gate_ok = (
        all(r["status"] == "SKIPPED_PRECHECK_RETURN" for r in rows)
        and all(r["requests_made"] == 0 for r in rows)
        and all(r["expected_finding"] in r["precheck_findings"] for r in rows)
        and ledger_disk.get("freeze_precheck_summary", {}).get("returned") == 5
    )

    # ---- ② 真实打包入口：BLOCK 阻止送审 ----
    src_run = batch / "runs" / "run-103493-T001"  # QAD1-0138 r1（presubmit BLOCK）
    dst_run = out_dir / "intake_run" / "run-103493-T001"
    if dst_run.exists():
        shutil.rmtree(dst_run)
    dst_run.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_run, dst_run)
    manifest = build_s3_intake(
        dst_run, batch_dir=groups["D1R103493-S001"], repo_root=REPO,
        expect_batch="D1R103493-pack",
        doc_mapping=batch / "doc_mapping_103695_v2.json",
        count_resolved=True, out_dir=dst_run / "s3_intake",
    )
    presubmit_codes = [c for c in manifest["blocking_findings"] if c.startswith("PRESUBMIT_")]
    intake_ok = bool(presubmit_codes) and manifest["ready_for_s3"] is False

    out = {
        "schema_version": "qad1-103948-real-entry-verification/1",
        "demand": 103948,
        "run_batch_gate": {
            "freeze_precheck": True,
            "tasks": rows,
            "freeze_precheck_summary_on_disk": ledger_disk.get("freeze_precheck_summary"),
            "ledger_path": str(ledger_path),
            "all_returned_before_call": gate_ok,
            "note": "五任务全部调用前退回（SKIPPED_PRECHECK_RETURN），零 provider 调用；"
                    "账本落盘 freeze_precheck_summary（真实 run_batch 入口，显式开关）",
        },
        "intake_block": {
            "run": "run-103493-T001（QAD1-0138 r1）",
            "presubmit_blocking_codes": presubmit_codes,
            "ready_for_s3": manifest["ready_for_s3"],
            "presubmit_review_summary": manifest.get("presubmit_review"),
            "blocked": intake_ok,
            "note": "真实 build_s3_intake 入口：PRESUBMIT_* 计入 blocking_findings，"
                    "ready_for_s3=false——送审被阻止",
        },
        "passed": gate_ok and intake_ok,
    }
    args.out.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8", newline="\n")
    print("gate_ok:", gate_ok, "| intake_ok:", intake_ok)
    print("out:", args.out)
    return 0 if out["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
