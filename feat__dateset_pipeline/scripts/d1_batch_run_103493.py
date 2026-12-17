"""103493 QA-D1 生产批次执行驱动（真实调用，授权 77 次 / tokens cap 1.2M）。

执行形态：
- est 升序；首任务单独成块（内部检查通过后自动续跑，不等用户确认）
- 之后每 10 任务一块；每块结束检查：持久化暂停/infra/共性质量/无候选门/预算任一触发即停止
- 每块后写进度快照 progress_103493.json
- 已发送即占用：账本 reserve/settle；崩溃恢复经 UNKNOWN 语义，不重发
- 触发暂停条件即持久化停止并在报告登记（身份不一致/超时/UNKNOWN/连续无候选/系统性错误）
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))
ROOT = Path("/home/meta/maifast/private_corpora")
BATCH = ROOT / "d1_batch_103493"
DESIGN = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch/d1_103493/task_design_103493.json")

MODEL, TEMP, SEED = "GLM-5.3", 0.0, 20261029
REQUEST_MAX_TOKENS = 8192
PRE_CALL_CAP = 1_200_000

os.environ["OPENKB_S2_LLM_REQUEST_MAX_TOKENS"] = str(REQUEST_MAX_TOKENS)
os.environ["OPENKB_S2_LLM_REASONING_EFFORT"] = "low"
os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(BATCH / "quota_ledger.json")
os.environ.setdefault("OPENKB_S2_EXECUTOR_LOCK", "/tmp/openkb_s2_executor_103493.lock")
for _line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
    _line = _line.strip()
    if not _line or _line.startswith("#") or "=" not in _line:
        continue
    if _line.startswith("export "):
        _line = _line[7:]
    _k, _v = _line.split("=", 1)
    os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.frozen_auth import make_frozen_validator  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.pack_runner import TaskSpec, run_batch  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.provider import OpenAICompatProvider, resolve_model_name  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger  # noqa: E402


def settle_block(tasks_ids: list[str]) -> None:
    """块后结算额度：DONE 且盘面 usage 已知的任务 settle（幂等；UNKNOWN 不结算保留占用）。"""
    led_path = BATCH / "quota_ledger.json"
    tl = json.loads((BATCH / "runs" / "task_ledger.json").read_text(encoding="utf-8"))
    qled = QuotaLedger(led_path)
    for tid in tasks_ids:
        e = tl["tasks"].get(tid)
        if not e or e.get("status") != "DONE":
            continue
        if e.get("calls_usage_unknown"):
            continue  # 未知用量保留占用（est+cap+5% 已预留），不结算
        usage = int(e.get("usage_known_total") or 0)
        if tid not in qled._data["settled"]:
            qled.settle(tid, usage=usage)


def build_specs() -> list[TaskSpec]:
    design = json.loads(DESIGN.read_text(encoding="utf-8"))
    est_plan = json.loads((BATCH / "est_plan_103493.json").read_text(encoding="utf-8"))
    order = {r["task_id"]: i for i, r in enumerate(est_plan["tasks"])}  # est 升序
    seeds = {}
    for g in sorted(BATCH.glob("input_g*")):
        for line in (g / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                s = json.loads(line)
                seeds[s["seed_id"]] = (g, s["chunk_ids"])
    specs = []
    for t in design["tasks"]:
        if t["tid"] not in order:
            continue  # refreeze 剔除的任务（已消耗授权，不补试）
        i = design["tasks"].index(t)
        seed_id = f"D1R103493-S{i+1:03d}"
        gd, keep = seeds[seed_id]
        specs.append(TaskSpec(
            task_id=t["tid"], batch_dir=gd, seed_id=seed_id, run_id=f"run-103493-{t['tid']}",
            keep_chunks=keep,
            restriction_chunks=[],  # 103493 修正：目标 chunk 不入 RESTRICTIONS
            contextual_chunks=[f"{t['doc']}#{c}" for c in t["ctx"]],
            knowledge_point=t["kp"], angle=t["angle"], manual=False,
            manual_reason="103493 冻结清单任务（每任务一次，不补试）",
            est_input_tokens=est_plan["tasks"][order[t["tid"]]]["est_input_tokens"],
            target_unit_ids=est_plan["tasks"][order[t["tid"]]]["target_unit_ids"],
        ))
    specs.sort(key=lambda s: order[s.task_id])
    return specs


def snapshot(block_no: int, note: str) -> dict:
    led = json.loads((BATCH / "runs" / "task_ledger.json").read_text(encoding="utf-8"))
    tasks = led.get("tasks", {})
    done = sum(1 for e in tasks.values() if e.get("status") == "DONE")
    failed = sum(1 for e in tasks.values() if e.get("status") == "FAILED")
    unknown = sum(1 for e in tasks.values() if e.get("status") == "UNKNOWN")
    accepted = sum(int(e.get("accepted") or 0) for e in tasks.values())
    snap = {
        "updated_at": datetime.now(timezone.utc).isoformat(), "block": block_no, "note": note,
        "tasks_total": len(tasks), "done": done, "failed": failed, "unknown": unknown,
        "accepted": accepted, "usage_total": led.get("usage_total", 0),
        "statuses": {s: sum(1 for e in tasks.values() if e.get("status") == s)
                     for s in sorted({e.get("status") for e in tasks.values()})},
        "flags": {k: led.get(k) for k in ("infra_paused", "no_candidate_hold", "pause_gate") if led.get(k)},
    }
    (BATCH / "progress_103493.json").write_text(
        json.dumps(snap, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    return snap


def main() -> int:
    assert resolve_model_name() == MODEL, "执行模型与授权不一致"
    budget_config, missing, _ = load_budget_config()
    assert budget_config is not None and not missing
    provider = OpenAICompatProvider(
        max_retries=0,
        output_limit_param=budget_config.output_limit_param,
        request_max_tokens=REQUEST_MAX_TOKENS,
    )
    provider._auth_validator = make_frozen_validator(
        BATCH / "frozen_manifest_103493.json",
        expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)
    specs = build_specs()
    assert len(specs) == 76, f"清单任务数应 76（T053 已消耗授权剔除），实际 {len(specs)}"
    print(f"[driver] 77 任务就绪（est 升序），首任务={specs[0].task_id}", flush=True)

    # 分块：1 → 10×7 → 6
    blocks, i = [], 0
    blocks.append([specs[0]]); i = 1
    while i < len(specs):
        blocks.append(specs[i:i + 10]); i += 10

    report = {"started_at": datetime.now(timezone.utc).isoformat(), "blocks": [], "stopped_reason": None}
    for bi, blk in enumerate(blocks):
        t0 = time.time()
        ledger = run_batch(blk, output_root=BATCH / "runs", id_scan_root=ROOT,
                           provider=provider, pre_call_cap=PRE_CALL_CAP, max_calls_per_task=1)
        settle_block([s.task_id for s in blk])
        snap = snapshot(bi, f"block={bi} size={len(blk)}")
        block_rec = {"block": bi, "tasks": [s.task_id for s in blk],
                     "elapsed_s": round(time.time() - t0, 1), **{k: snap[k] for k in
                     ("done", "failed", "unknown", "accepted", "usage_total")}}
        report["blocks"].append(block_rec)
        print(f"[driver] block {bi} ({len(blk)} 任务) {block_rec['elapsed_s']}s → "
              f"done={snap['done']} failed={snap['failed']} unknown={snap['unknown']} "
              f"accepted={snap['accepted']} usage={snap['usage_total']:,} flags={snap['flags']}", flush=True)
        # 停止条件（持久化暂停语义——run_batch 已落盘，这里判定后不再续块）
        stop = None
        if (BATCH / "runs" / "pause_state.json").exists():
            stop = "pause_state.json 存在（身份不一致等持久化暂停）"
        elif snap["flags"].get("infra_paused"):
            stop = "infra_paused=True（基础设施故障批暂停）"
        elif snap["flags"].get("pause_gate") or snap["flags"].get("no_candidate_hold"):
            stop = f"质量/无候选停止门触发：{snap['flags']}"
        elif snap["usage_total"] >= PRE_CALL_CAP:
            stop = "tokens 硬上限到达（预算停止）"
        elif snap["unknown"] > 0:
            stop = "存在 UNKNOWN 任务（发送状态不明——保留占用，待人工处置）"
        if stop:
            report["stopped_reason"] = stop
            print(f"[driver] 停止：{stop}", flush=True)
            break
        if bi == 0:
            # 首题内部检查：accepted≥1 且无失败码才续跑
            first = ledger["tasks"][blk[0].task_id]
            if not first.get("accepted"):
                report["stopped_reason"] = (
                    f"首题内部检查未通过（accepted={first.get('accepted')}, "
                    f"failures={first.get('failures_by_code')}）——按授权不补试，停止")
                print(f"[driver] 停止：{report['stopped_reason']}", flush=True)
                break
            print("[driver] 首题内部检查通过——自动续跑", flush=True)

    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    (BATCH / "run_report_103493.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    final = snapshot(-1, "final")
    print(f"[driver] 结束：{json.dumps(final, ensure_ascii=False)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
