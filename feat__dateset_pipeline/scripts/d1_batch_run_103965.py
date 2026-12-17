"""103965 QA-D1 补产批次执行驱动（真实调用；授权 35 次 / 执行硬上限 323,682 tokens）。

执行形态（需求 103965）：
- 主清单 28 项（est 升序）先行；首任务单独成块（内部检查通过后自动续跑）
- 之后每 10 任务一块；每块结束检查持久化暂停/infra/共性质量/无候选门/预算/UNKNOWN
- 主清单跑完存在缺口（accepted<28）→ 按备用冻结顺序（B001..B007）逐项替补，
  每项一块，净新增 28 道即停；备用不扩大净新增目标
- 每项最多调用一次（max_calls_per_task=1；SDK 重试 0；不补试）
- freeze_precheck=True（103909 F1-F7 冻结预检前置门，调用前退回不耗额度）
- 块后结算额度（DONE 且盘面 usage 已知）；进度快照 progress_103965.json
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
BATCH = ROOT / "d1_batch_103965"

MODEL, TEMP, SEED = "GLM-5.3", 0.0, 20261029
REQUEST_MAX_TOKENS = 8192
TOKENS_HARD_CAP = 323_682          # 授权执行硬上限（前瞻门 >= 拦截；规划 323,681）
TARGET_NET_NEW = 28

os.environ["OPENKB_S2_LLM_REQUEST_MAX_TOKENS"] = str(REQUEST_MAX_TOKENS)
os.environ["OPENKB_S2_LLM_REASONING_EFFORT"] = "low"
os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(BATCH / "quota_ledger.json")
os.environ.setdefault("OPENKB_S2_EXECUTOR_LOCK", "/tmp/openkb_s2_executor_103965.lock")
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


def ledger_view() -> dict:
    led = json.loads((BATCH / "runs" / "task_ledger.json").read_text(encoding="utf-8"))
    tasks = led.get("tasks", {})
    done = sum(1 for e in tasks.values() if e.get("status") == "DONE")
    failed = sum(1 for e in tasks.values() if e.get("status") == "FAILED")
    unknown = sum(1 for e in tasks.values() if e.get("status") == "UNKNOWN")
    returned = sum(1 for e in tasks.values() if e.get("status") == "SKIPPED_PRECHECK_RETURN")
    accepted = sum(int(e.get("accepted") or 0) for e in tasks.values())
    return {"tasks_total": len(tasks), "done": done, "failed": failed, "unknown": unknown,
            "precheck_returned": returned, "accepted": accepted,
            "usage_total": led.get("usage_total", 0),
            "statuses": {s: sum(1 for e in tasks.values() if e.get("status") == s)
                         for s in sorted({e.get("status") for e in tasks.values()})},
            "flags": {k: led.get(k) for k in ("infra_paused", "no_candidate_hold", "pause_gate")
                      if led.get(k)}}


def snapshot(block_no: int, note: str, stage: str) -> dict:
    snap = {"updated_at": datetime.now(timezone.utc).isoformat(), "block": block_no,
            "note": note, "stage": stage, **ledger_view()}
    ql = QuotaLedger(BATCH / "quota_ledger.json")
    snap["quota"] = {"authorized": ql._data["authorized"], "used": ql._data["used"],
                     "reserved": len(ql._data["reservations"]),
                     "settled": len(ql._data["settled"]), "frozen": ql.frozen}
    (BATCH / "progress_103965.json").write_text(
        json.dumps(snap, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    return snap


def settle_block(task_ids: list[str]) -> None:
    led = json.loads((BATCH / "runs" / "task_ledger.json").read_text(encoding="utf-8"))
    ql = QuotaLedger(BATCH / "quota_ledger.json")
    for tid in task_ids:
        e = led["tasks"].get(tid)
        if not e or e.get("status") != "DONE" or e.get("calls_usage_unknown"):
            continue
        if tid not in ql._data["settled"]:
            ql.settle(tid, usage=int(e.get("usage_known_total") or 0))


plan = json.loads((BATCH / "est_plan_103965.json").read_text(encoding="utf-8"))
main_rows = [r for r in plan["tasks"] if r["list"] == "main"]          # est 升序（冻结序）
backup_rows = sorted((r for r in plan["tasks"] if r["list"] == "backup"),
                     key=lambda r: r["task_id"])                        # B001..B007 冻结顺序


def main() -> int:
    assert resolve_model_name() == MODEL, "执行模型与授权不一致"
    budget_config, missing, _ = load_budget_config()
    assert budget_config is not None and not missing
    assert int(budget_config.request_max_tokens) == REQUEST_MAX_TOKENS
    provider = OpenAICompatProvider(
        max_retries=0,
        output_limit_param=budget_config.output_limit_param,
        request_max_tokens=REQUEST_MAX_TOKENS,
    )
    provider._auth_validator = make_frozen_validator(
        BATCH / "frozen_manifest_103965.json",
        expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)

    by_tid = {r["task_id"]: r for r in plan["tasks"]}

    def specs_of(tids: list[str]) -> list[TaskSpec]:
        out = []
        for tid in tids:
            r = by_tid[tid]
            out.append(TaskSpec(
                task_id=tid, batch_dir=BATCH / r["group"], seed_id=r["seed_id"],
                run_id=f"run-103965-{tid}", keep_chunks=r["keep_chunks"],
                restriction_chunks=[], contextual_chunks=[],
                knowledge_point=r["kp"], angle=r["angle"], manual=True,
                manual_reason="103965 冻结清单任务（主清单/备用；每任务一次，不补试）",
                est_input_tokens=r["est_input_tokens"], target_unit_ids=r["target_unit_ids"],
            ))
        return out

    main_tids = [r["task_id"] for r in main_rows]
    backup_tids = [r["task_id"] for r in backup_rows]
    print(f"[driver] 主清单 {len(main_tids)} 项（est 升序），首任务={main_tids[0]}；"
          f"备用冻结顺序 {backup_tids}", flush=True)

    report = {"started_at": datetime.now(timezone.utc).isoformat(), "blocks": [],
              "stopped_reason": None, "backups_used": [], "stage_reached": "init"}

    def stop_reason(snap: dict) -> str | None:
        if (BATCH / "runs" / "pause_state.json").exists():
            return "pause_state.json 存在（身份不一致等持久化暂停）"
        if snap["flags"].get("infra_paused"):
            return "infra_paused=True（基础设施故障批暂停）"
        if snap["flags"].get("pause_gate") or snap["flags"].get("no_candidate_hold"):
            return f"质量/无候选停止门触发：{snap['flags']}"
        if snap["usage_total"] >= TOKENS_HARD_CAP:
            return "tokens 硬上限到达（预算停止）"
        if snap["unknown"] > 0:
            return "存在 UNKNOWN 任务（发送状态不明——保留占用，待人工处置）"
        ql = QuotaLedger(BATCH / "quota_ledger.json")
        if ql._data["used"] + len(ql._data["reservations"]) >= ql._data["authorized"]:
            return "授权请求数已用完（quota 账本 35 次耗尽）"
        return None

    def run_blocks(blocks: list[list[str]], stage: str, bi_start: int) -> str | None:
        """执行块序列；返回停止原因（None=正常跑完全部块）。"""
        for bi, blk in enumerate(blocks, start=bi_start):
            t0 = time.time()
            run_batch(specs_of(blk), output_root=BATCH / "runs", id_scan_root=ROOT,
                      provider=provider, pre_call_cap=TOKENS_HARD_CAP, max_calls_per_task=1,
                      freeze_precheck=True)
            settle_block(blk)
            snap = snapshot(bi, f"stage={stage} block={bi} size={len(blk)}", stage)
            report["blocks"].append({"stage": stage, "block": bi, "tasks": blk,
                                     "elapsed_s": round(time.time() - t0, 1),
                                     **{k: snap[k] for k in
                                        ("done", "failed", "unknown", "accepted", "usage_total")}})
            print(f"[driver][{stage}] block {bi} ({len(blk)} 任务) {report['blocks'][-1]['elapsed_s']}s → "
                  f"done={snap['done']} failed={snap['failed']} unknown={snap['unknown']} "
                  f"precheck_returned={snap['precheck_returned']} accepted={snap['accepted']} "
                  f"usage={snap['usage_total']:,} quota={snap['quota']}", flush=True)
            report["stage_reached"] = f"{stage}:block{bi}"
            stop = stop_reason(snap)
            if stop:
                return stop
            if bi == bi_start and stage == "main":
                first = json.loads((BATCH / "runs" / "task_ledger.json")
                                   .read_text(encoding="utf-8"))["tasks"][blk[0]]
                if not first.get("accepted"):
                    return (f"首题内部检查未通过（accepted={first.get('accepted')}, "
                            f"failures={first.get('failures_by_code')}）——按授权不补试，停止")
                print("[driver] 首题内部检查通过——自动续跑", flush=True)
            if snap["accepted"] >= TARGET_NET_NEW:
                return f"净新增 {snap['accepted']} 道达到目标 {TARGET_NET_NEW}——立即停止"
            if stage == "backup":
                report["backups_used"].extend(blk)
        return None

    # 阶段一：主清单（首任务单独 → 10 任务块）
    main_blocks = [[main_tids[0]]]
    i = 1
    while i < len(main_tids):
        main_blocks.append(main_tids[i:i + 10])
        i += 10
    report["stage_reached"] = "main"
    stop = run_blocks(main_blocks, "main", 0)
    report["stage_reached"] = "main:done"

    # 阶段二：备用替补（冻结顺序逐项；净新增 28 即停；最多 7 项）
    gap = None
    if stop is None:
        acc = ledger_view()["accepted"]
        if acc < TARGET_NET_NEW:
            gap = TARGET_NET_NEW - acc
            print(f"[driver] 主清单缺口 {gap} 道——按冻结顺序启用备用（最多 7 项）", flush=True)
            for btid in backup_tids:
                if btid in json.loads((BATCH / "runs" / "task_ledger.json")
                                      .read_text(encoding="utf-8"))["tasks"]:
                    continue  # 已在账本（恢复场景不重跑）
                stop = run_blocks([[btid]], "backup", len(report["blocks"]))
                if stop:
                    break
        else:
            stop = f"主清单净新增 {acc} 道已达标——不启用备用"
    report["stopped_reason"] = stop
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    (BATCH / "run_report_103965.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    final = snapshot(-1, "final", "done")
    print(f"[driver] 结束：stopped_reason={report['stopped_reason']}", flush=True)
    print(f"[driver] 终态：{json.dumps(final, ensure_ascii=False)}", flush=True)
    print(f"[driver] 备用已用：{report['backups_used']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
