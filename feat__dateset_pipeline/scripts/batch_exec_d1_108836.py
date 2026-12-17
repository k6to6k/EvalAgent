# -*- coding: utf-8 -*-
"""109185：QA-D1 S1 种子批（35 任务）执行入口（总分支）。

零模型调用（本轮=离线预检）；35 任务等明确授权后一次开跑：
  预检即止：python3 scripts/batch_exec_d1_108836.py（缺省=预检）
  授权执行：明确授权后 D1_EXEC=1 运行（独立账本 authorized=35 随授权建立）

冻结件：d1_freeze_108836.zip（108836 S1 35 条 QA-D1 已绑定种子正式 prep；
F1-F7 复检 35/35 PASS；kp/angle 离线程序草案，S3 审阅可驳回）。
题号：统一登记根复扫（max=QAD1-0221）→ 新号自 QAD1-0222 起（allocator
只递增不回填）。执行参数：GLM-5.3 / temperature 0.0 / seed 20261029 /
reasoning low / max_tokens 8192 / SDK 重试 0；首任务单独成块（内部检查
通过后续跑），其后每 10 任务一块；每任务一次零补试；
freeze_precheck=True（F1-F7 前置门）。
运行目录/独立账本：private_corpora/d1_batch_108836/{runs/,quota_ledger.json}
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
FREEZE_ZIP = CWD / "d1_freeze_108836.zip"
FREEZE_SHA256 = ("5b4684afe13b4f6adb5e047bb30eca147781e884ee5b50dd67bb08aee"
                 "174e0a0")
ROOT = Path.home() / "maifast/private_corpora"
BATCH = ROOT / "d1_batch_108836"
REG_QAD1 = ROOT / "registry_qad1/unified_registry"
GEN_RUN = CWD / "customer-private/gen_run"

DEMAND = 108836
N_TASKS = 35
MODEL, TEMP, SEED = "GLM-5.3", 0.0, 20261029
REQUEST_MAX_TOKENS = 8192
PLAN, HARD_CAP = 526_287, 526_288
FIRST_CASE_NUM = 222  # QAD1-0222 起（登记根 max=221，只递增不回填）

os.environ.setdefault("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", str(REQUEST_MAX_TOKENS))
os.environ.setdefault("OPENKB_S2_LLM_REASONING_EFFORT", "low")
os.environ.setdefault("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "8192")
os.environ.setdefault("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.05")
os.environ.setdefault("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens")
os.environ.setdefault("OPENKB_S2_LLM_TIMEOUT_SECONDS", "120")
_ENVF = REPO / ".env"
if _ENVF.exists():
    for _line in _ENVF.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if not _line or _line.startswith("#") or "=" not in _line:
            continue
        if _line.startswith("export "):
            _line = _line[7:]
        _k, _v = _line.split("=", 1)
        os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec, _render_prompt_for_est)

# 109491：明确放行范围——仅 T005/T023/T006 三题可发送（每题一次零补试）。
# 实际待发集合与此不符时本入口零发送退出（实际入口确认，不靠口头承诺）。
EXPECTED_PENDING_109491 = {"D1R108836-T005", "D1R108836-T023", "D1R108836-T006"}
RELEASE_BASIS_109491 = (
    "109491：明确放行 D1R108836-T005/T023/T006（仅这 3 题发送，每题一次零补试）；"
    "原暂停原因=T033 与 T025 prompt 指纹完全相同触发 frozen_auth attempt=1 上限"
    "（零 SDK 发送），T033 已按 duplicate-of-T025 关闭；沿用原账本/原冻结 prompt/"
    "原参数/原硬上限（auth-qad1-109191-35-20261208 不变）")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_frozen() -> tuple[dict, list[dict]]:
    with zipfile.ZipFile(FREEZE_ZIP) as zf:
        man = json.loads(zf.read("d1_freeze_108836_manifest.json"))
        est = json.loads(zf.read("d1_freeze_108836_est_plan.json"))
    rows = [r for r in est["tasks"] if r.get("status") == "READY_FOR_AUTHORIZATION"]
    assert len(rows) == N_TASKS, f"READY 任务应 {N_TASKS}，实际 {len(rows)}"
    assert len(man["tasks"]) == N_TASKS
    return man, rows


def scan_registry_max() -> int:
    import re
    nums = []
    for line in (REG_QAD1 / "candidates.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            m = re.fullmatch(r"QAD1-(\d+)", json.loads(line)["case"]["case_id"])
            assert m, "登记根存在非 QAD1-n 编号"
            nums.append(int(m.group(1)))
    return max(nums)


def scan_history_prompt_shas() -> set[str]:
    shas: set[str] = set()
    for root in (ROOT, GEN_RUN):
        for f in root.glob("**/provider_calls.jsonl"):
            if BATCH in f.parents:
                continue
            for line in f.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    shas.add(json.loads(line).get("prompt_sha256") or "")
                except Exception:  # noqa: BLE001
                    continue
    shas.discard("")
    return shas


def specs_of(rows: list[dict]) -> list[TaskSpec]:
    out = []
    for r in rows:
        out.append(TaskSpec(
            task_id=r["task_id"], batch_dir=BATCH / r["group"],
            seed_id=r["seed_id"], run_id=f"run-108836-{r['task_id']}",
            keep_chunks=r["keep_chunks"], restriction_chunks=[],
            contextual_chunks=[], knowledge_point=r["kp"], angle=r["angle"],
            manual=True,
            manual_reason="108836 S1 种子批任务（每任务一次，不补试）",
            est_input_tokens=r["est_input_tokens"],
            target_unit_ids=r["target_unit_ids"]))
    return out


def preflight() -> dict:
    issues: list[str] = []
    zip_sha = hashlib.sha256(FREEZE_ZIP.read_bytes()).hexdigest()
    if zip_sha != FREEZE_SHA256:
        issues.append(f"冻结件 SHA 不符：{zip_sha}")
    with zipfile.ZipFile(FREEZE_ZIP) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and hashlib.sha256(zf.read(n)).hexdigest() != sums[n]]
        if bad:
            issues.append(f"SUMS 复算失败：{bad}")
    man, rows = load_frozen()
    cpt = 2.2

    # 输入组在位 + 35 任务重渲染指纹 == 冻结 manifest
    for r in rows:
        gd = BATCH / r["group"]
        if not (gd / "seed_queue.jsonl").exists():
            issues.append(f"{r['task_id']}: 输入组缺失 {gd}")
            continue
        spec = specs_of([r])[0]
        prompt = _render_prompt_for_est(spec)
        psha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        if psha != man["tasks"][r["task_id"]]["prompt_sha256"]:
            issues.append(f"{r['task_id']}: prompt 指纹与冻结 manifest 不符")
        if math.ceil(len(prompt) / cpt) != r["est_input_tokens"]:
            issues.append(f"{r['task_id']}: est 复算不符")

    # 历史发送复验（35 指纹对 D1 历史+gen_run 零命中）
    hist = scan_history_prompt_shas()
    cur = {man["tasks"][r["task_id"]]["prompt_sha256"] for r in rows}
    clash = cur & hist
    if clash:
        issues.append(f"历史发送命中 {len(clash)} 条")

    # 预算/题号/账本
    planned = sum(r["budget_total"] for r in rows)
    if planned != PLAN:
        issues.append(f"Σbudget={planned} ≠ 授权规划 {PLAN}")
    reg_max = scan_registry_max()
    if reg_max + 1 != FIRST_CASE_NUM:
        issues.append(f"登记根 max={reg_max}，新号起点应 {FIRST_CASE_NUM}")
    if (BATCH / "quota_ledger.json").exists():
        led = json.loads((BATCH / "quota_ledger.json").read_text(encoding="utf-8"))
        if led.get("authorized") not in (0, N_TASKS):
            issues.append(f"账本 authorized={led.get('authorized')} 异常")

    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                          capture_output=True, text=True).stdout.strip()
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO,
                            capture_output=True, text=True).stdout.strip()
    if issues:
        print("预检失败——零发送：")
        for i in issues:
            print("  ✗", i)
        raise SystemExit(2)
    print(f"预检通过（零发送）：分支={branch} commit={head[:10]} | 冻结件 SHA 全等 "
          f"{zip_sha[:16]}… | 35 任务重渲染指纹==冻结 manifest 全过（Σest="
          f"{sum(r['est_input_tokens'] for r in rows):,}） | 历史发送复扫 "
          f"{len(hist)} 指纹零命中 | 题号 max=QAD1-{reg_max:04d}，新号自 "
          f"QAD1-{FIRST_CASE_NUM:04d} 起（allocator 只递增） | 参数 {MODEL}/"
          f"temp {TEMP}/seed {SEED}/8192/SDK0 | plan={PLAN:,} 硬上限="
          f"{HARD_CAP:,} | 独立账本：{BATCH / 'quota_ledger.json'}"
          f"（授权执行时 authorized=35）")
    return {"branch": branch, "commit": head, "freeze_sha256": zip_sha,
            "tasks": N_TASKS, "issues": []}


def execute() -> int:
    from openkb_eval.datasets.builder.s2_generate.frozen_auth import (
        make_frozen_validator)
    openkb_provider = __import__(
        "openkb_eval.datasets.builder.s2_generate.provider", fromlist=["x"])
    from openkb_eval.datasets.builder.s2_generate.pack_runner import run_batch
    from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger
    if os.environ.get("D1_RESUME") != "1" and (BATCH / "runs" / "pause_state.json").exists():
        print("暂停令在——明确放行后 D1_RESUME=1 运行")
        return 2
    man, rows = load_frozen()
    rows.sort(key=lambda r: r["est_input_tokens"])
    os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(BATCH / "quota_ledger.json")
    ledger = QuotaLedger(BATCH / "quota_ledger.json")
    if ledger._data["authorized"] == 0:
        ledger.set_authorized(N_TASKS)
    assert ledger._data["authorized"] == N_TASKS
    fa_path = BATCH / "frozen_auth_108836.json"
    fa_path.write_text(json.dumps({
        "schema_version": "d1-frozen-auth/1",
        "authorization_id": "auth-qad1-109191-35-20261208",
        "demand": DEMAND, "created_at": _now(),
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "reasoning_effort": "low",
                              "request_max_tokens": REQUEST_MAX_TOKENS,
                              "sdk_max_retries": 0,
                              "entry": "pack_runner.run_batch"
                                       "（freeze_precheck=True；每任务一次不补试）",
                              "repo_entry": __file__},
        "authorization": {"max_requests": N_TASKS, "planned_budget": PLAN,
                          "hard_cap": HARD_CAP, "retries": 0,
                          "basis": "108836 冻结 + 授权轮明确放行（编号随授权轮登记）"},
        "tasks": man["tasks"]}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    provider = openkb_provider.OpenAICompatProvider(
        max_retries=0, output_limit_param="max_tokens",
        request_max_tokens=REQUEST_MAX_TOKENS)
    provider._auth_validator = make_frozen_validator(
        fa_path, expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)

    def ledger_done() -> set[str]:
        led_p = BATCH / "runs" / "task_ledger.json"
        if not led_p.exists():
            return set()
        led = json.loads(led_p.read_text(encoding="utf-8"))
        return {t for t, e in (led.get("tasks") or {}).items()
                if e.get("status") == "DONE"}

    def settle(tids: list[str]) -> None:
        led_p = BATCH / "runs" / "task_ledger.json"
        if not led_p.exists():
            return
        led = json.loads(led_p.read_text(encoding="utf-8"))
        for tid in tids:
            e = (led.get("tasks") or {}).get(tid)
            if e and e.get("status") == "DONE" \
                    and tid not in ledger._data["settled"]:
                ledger.settle(tid, usage=int(e.get("usage_known_total") or 0))

    done = ledger_done()
    pending_rows = [r for r in rows if r["task_id"] not in done]
    print(f"[exec] 总任务 {len(rows)}｜已完成跳过 {len(done)}｜待发 {len(pending_rows)}")
    # 109491 放行范围门：待发集合必须恰为授权三题，否则零发送退出。
    got_pending = {r["task_id"] for r in pending_rows}
    if got_pending != EXPECTED_PENDING_109491:
        print(f"[exec] 放行范围不符——109491 仅授权 {sorted(EXPECTED_PENDING_109491)}，"
              f"实际待发 {sorted(got_pending)}；零发送退出（已发送任务与 T033 均跳过）")
        return 3
    _ledg_path = BATCH / "runs" / "task_ledger.json"
    _resume_basis = None
    if _ledg_path.exists():
        _ledg = json.loads(_ledg_path.read_text(encoding="utf-8"))
        if _ledg.get("infra_paused"):
            _resume_basis = RELEASE_BASIS_109491
            print(f"[exec] 解除 infra_paused（依据留痕于 infra_resume_record）："
                  f"{RELEASE_BASIS_109491[:80]}…")
    blocks = []
    if pending_rows:
        blocks.append([pending_rows[0]])
        i = 1
        while i < len(pending_rows):
            blocks.append(pending_rows[i:i + 10])
            i += 10
    for bi, blk in enumerate(blocks, start=1):
        # 依据只在首个 run_batch 传入（解除并留痕）；后续块不再重复写
        # infra_resume_record，避免覆盖首块放行记录。
        run_batch(specs_of(blk), output_root=BATCH / "runs", id_scan_root=ROOT,
                  provider=provider, pre_call_cap=HARD_CAP, max_calls_per_task=1,
                  freeze_precheck=True,
                  resume_infra_paused=(_resume_basis if bi == 1 else None))
        settle([r["task_id"] for r in blk])
        done = ledger_done()
        (BATCH / "progress_108836.json").write_text(json.dumps({
            "updated_at": _now(), "block": bi, "done": sorted(done),
            "quota": {"authorized": ledger._data["authorized"],
                      "used": ledger._data["used"]}},
            ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
        print(f"[checkpoint] block {bi}｜done={len(done)}/{len(rows)}｜"
              f"quota used={ledger._data['used']}｜每任务一次零补试")
        if (BATCH / "runs" / "pause_state.json").exists():
            print("[exec] 暂停令在——保全现场，等明确放行（D1_RESUME=1 续跑）")
            return 2
    print(f"[settle] 终态：used={ledger._data['used']}/{N_TASKS}｜"
          f"remaining={ledger._data['authorized'] - ledger._data['used']}")
    return 0


def main() -> int:
    if os.environ.get("D1_EXEC") == "1":
        return execute()
    preflight()
    return 0


if __name__ == "__main__":
    sys.exit(main())
