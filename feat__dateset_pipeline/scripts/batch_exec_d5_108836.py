# -*- coding: utf-8 -*-
"""109185：QA-D5 第三批（S1 11-20 enterprise 50 题）执行入口（总分支）。

零模型调用（本轮=离线预检）；50 题等明确授权后一次开跑：
  预检即止：python3 scripts/batch_exec_d5_108836.py（缺省=预检）
  授权执行：明确授权后 D5_EXEC=1 运行（独立账本 authorized=50 随授权建立）

冻结件：d5_freeze_108836.zip（108836 离线冻结；四门+C4 联合去重 43+197 面）。
题号：统一登记根+历史 gen_run 复扫（已占 max=QAD5-0255+回收 0256~0258）；
0259~0263 预留给二批 8 题失败件中未回收 5 题的后续处置（reserved_case_ids
占号不分配）——本批自 QAD5-0264 起，区间 QAD5-0264~0313（50 题连续）。
执行参数：GLM-5.3 / temperature 0.2 / seed 20261029 / reasoning low /
max_tokens 8192 / SDK 重试 0；est 升序；每 10 项检查点；每题一次零补试。
处置矩阵沿用 108672 manifest（单题失败保全记账续跑；系统性先修入口；
provider/身份/预算/连续三题同类即暂停保全）。
批末结算：run_d5_gen 不动 QuotaLedger（provider 只 reserve）——入口按
task_ledger 实耗逐题 settle（108833 模式）。
运行目录/独立账本：
  customer-private/gen_run/batch_exec_d5_108836/{quota_ledger.json,checkpoint.json,...}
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
FREEZE_ZIP = CWD / "d5_freeze_108836.zip"
FREEZE_SHA256 = ("62df91036f8cced649d8e2bffad2ba3507d9a73eb514152ebb9fa7f0"
                 "9434809a")
RUN_DIR = CWD / "customer-private/gen_run/batch_exec_d5_108836"
REG_QAD5 = Path.home() / "maifast/private_corpora/registry_qad5/unified_registry"
HIST_ROOT = CWD / "customer-private/gen_run"  # 历史发送复扫根（全 gen_run）

DEMAND = 108836
N_TASKS = 50
MODEL, TEMP, SEED = "GLM-5.3", 0.2, 20261029
REQUEST_MAX_TOKENS = 8192
PLAN, HARD_CAP = 637_392, 637_393
FIRST_CASE_NUM, LAST_CASE_NUM = 264, 313  # QAD5-0264~0313
RESERVED = [f"QAD5-{n:04d}" for n in range(259, 264)]  # 二批未回收 5 题预留
CHECKPOINT_EVERY = 10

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

from openkb_eval.datasets.builder.s2_generate.frozen_auth import (  # noqa: E402
    make_frozen_validator)
from openkb_eval.datasets.builder.s2_generate.qad5_gen import (  # noqa: E402
    D5GenTaskSpec, _render_prompt_for_est, snapshot_text)
from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger  # noqa: E402

MANIFEST_MEMBER = "d5_freeze_108836_manifest.json"
PLAN_MEMBER = "plan_d5_gen_108836.json"
SPECS_MEMBER = "specs_d5_108836.jsonl"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_frozen() -> tuple[list[D5GenTaskSpec], dict, dict]:
    with zipfile.ZipFile(FREEZE_ZIP) as zf:
        fm = json.loads(zf.read(MANIFEST_MEMBER))
        plan = json.loads(zf.read(PLAN_MEMBER))
        rows = [json.loads(x) for x in zf.read(SPECS_MEMBER)
                .decode("utf-8").splitlines() if x.strip()]
    assert fm["ready"] == N_TASKS and len(rows) == N_TASKS
    by_id = {t["task_id"]: t for t in plan["tasks"]}
    specs = []
    for r in rows:
        r = dict(r)
        r["est_input_tokens"] = 0
        s = D5GenTaskSpec(**r)
        s.est_input_tokens = by_id[s.task_id]["est_input_tokens"]
        specs.append(s)
    return specs, fm, plan


def scan_registry_nums() -> set[int]:
    nums: set[int] = set()
    for p in [REG_QAD5 / "candidates.jsonl"] + list(
            HIST_ROOT.glob("**/candidates*.jsonl")):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                cid = json.loads(line)["case"]["case_id"]
            except Exception:  # noqa: BLE001
                continue
            if cid.startswith("QAD5-"):
                nums.add(int(cid.rsplit("-", 1)[1]))
    return nums


def scan_history_prompt_shas() -> set[str]:
    """全 gen_run provider_calls 历史发送指纹（排除本批运行目录自指）。"""
    shas: set[str] = set()
    for f in HIST_ROOT.glob("**/provider_calls.jsonl"):
        if RUN_DIR in f.parents:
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
            issues.append(f"SUMS 复算失败：{bad[:3]}")
    specs, fm, plan = load_frozen()
    plan_by = {t["task_id"]: t for t in plan["tasks"]}
    fm_by = {t["task_id"]: t for t in fm["tasks"]}
    cpt = float(plan["chars_per_token"])
    tot = plan["totals"]

    # 50 任务指纹三方 + 快照 + est 复算
    for s in specs:
        pt, ft = plan_by[s.task_id], fm_by[s.task_id]
        prompt = _render_prompt_for_est(s)
        psha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        ssha = hashlib.sha256(snapshot_text(s).encode("utf-8")).hexdigest()
        if not (psha == pt["prompt_sha256"] == ft["prompt_sha256"]):
            issues.append(f"{s.task_id}: prompt 指纹三方不符")
        if ssha != pt["context_snapshot_sha256"]:
            issues.append(f"{s.task_id}: 快照指纹复算不符")
        if math.ceil(len(prompt) / cpt) != s.est_input_tokens:
            issues.append(f"{s.task_id}: est 复算不符")

    # 历史发送复验（50 指纹对全 gen_run 历史零命中；排除本批 RUN_DIR 自指）
    hist = scan_history_prompt_shas()
    cur = {plan_by[s.task_id]["prompt_sha256"] for s in specs}
    clash = cur & hist
    if clash:
        issues.append(f"历史发送命中 {len(clash)} 条（如 {sorted(clash)[:2]}）")

    # 参数/预算
    mp = fm["model_and_protection"]
    if not (MODEL == plan["model_proposed"] and SEED == 20261029
            and str(REQUEST_MAX_TOKENS) in mp["sampling_params"]):
        issues.append("执行参数与冻结 manifest 不一致")
    if not (tot["est_input_tokens_total"] == 216_923
            and tot["projected_total"] + 1 == HARD_CAP):
        issues.append("预算口径与冻结 manifest 不一致")

    # 题号（双根复扫 + 预留段）
    nums = scan_registry_nums()
    if max(nums) != 258:
        issues.append(f"登记根 max={max(nums)} 异常（应 258=0067..0255+0256..0258）")
    if {int(x[-4:]) for x in RESERVED} & nums:
        issues.append("预留号段与在用号冲突")
    peek = max(sorted(nums) + [int(x[-4:]) for x in RESERVED]) + 1
    if peek != FIRST_CASE_NUM:
        issues.append(f"新号起点 {peek} ≠ QAD5-{FIRST_CASE_NUM:04d}")
    span = list(range(FIRST_CASE_NUM, LAST_CASE_NUM + 1))
    assert len(span) == N_TASKS

    # 独立账本（fresh=未建；授权执行时建立）
    if RUN_DIR.exists() and (RUN_DIR / "quota_ledger.json").exists():
        led = json.loads((RUN_DIR / "quota_ledger.json").read_text(encoding="utf-8"))
        if led.get("authorized") not in (0, N_TASKS):
            issues.append(f"账本 authorized={led.get('authorized')} 异常")

    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                          capture_output=True, text=True).stdout.strip()
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO,
                            capture_output=True, text=True).stdout.strip()
    est_sum = sum(s.est_input_tokens for s in specs)
    result = {"branch": branch, "commit": head, "freeze_sha256": zip_sha,
              "tasks": len(specs), "est_sum": est_sum,
              "history_send_scan": len(hist), "history_clash": len(clash),
              "case_span": [f"QAD5-{FIRST_CASE_NUM:04d}", f"QAD5-{LAST_CASE_NUM:04d}"],
              "reserved": RESERVED, "peek_next": f"QAD5-{peek:04d}",
              "plan": PLAN, "hard_cap": HARD_CAP,
              "ledger": str(RUN_DIR / "quota_ledger.json"),
              "issues": issues}
    if issues:
        print("预检失败——零发送：")
        for i in issues:
            print("  ✗", i)
        raise SystemExit(2)
    print(f"预检通过（零发送）：分支={branch} commit={head[:10]} | 冻结件 SHA 全等 "
          f"{zip_sha[:16]}… | {len(specs)} 任务指纹/快照/est 复算全过（Σest={est_sum:,}）"
          f" | 历史发送复扫 {len(hist)} 指纹零命中 | 题号 max=258，预留 "
          f"0259~0263，新号自 QAD5-{FIRST_CASE_NUM:04d} 起，区间 "
          f"QAD5-{FIRST_CASE_NUM:04d}~{LAST_CASE_NUM:04d} | 参数 {MODEL}/temp {TEMP}/"
          f"seed {SEED}/8192/SDK0 | plan={PLAN:,} 硬上限={HARD_CAP:,} | 独立账本："
          f"{RUN_DIR / 'quota_ledger.json'}（授权执行时 authorized=50）")
    return result


def execute() -> int:
    from openkb_eval.datasets.builder.s2_generate.provider import (
        OpenAICompatProvider)
    from openkb_eval.datasets.builder.s2_generate.qad5_gen import run_d5_gen
    if os.environ.get("D5_RESUME") != "1" and RUN_DIR.exists() \
            and (RUN_DIR / "pause_state.json").exists():
        print("暂停令在——明确放行后 D5_RESUME=1 运行")
        return 2
    specs, fm, plan = load_frozen()
    specs.sort(key=lambda s: s.est_input_tokens)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(RUN_DIR / "quota_ledger.json")
    ledger = QuotaLedger(RUN_DIR / "quota_ledger.json")
    if ledger._data["authorized"] == 0:
        ledger.set_authorized(N_TASKS)
    assert ledger._data["authorized"] == N_TASKS
    fa_path = RUN_DIR / "frozen_auth_108836.json"
    fa_path.write_text(json.dumps({
        "schema_version": "d5-frozen-auth/1",
        "authorization_id": "auth-qad5-109191-50-20261208",
        "demand": DEMAND, "created_at": _now(),
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "reasoning_effort": "low",
                              "request_max_tokens": REQUEST_MAX_TOKENS,
                              "sdk_max_retries": 0, "entry": __file__},
        "authorization": {"max_requests": N_TASKS, "planned_budget": PLAN,
                          "hard_cap": HARD_CAP, "retries": 0,
                          "basis": "108836 冻结 + 授权轮明确放行（编号随授权轮登记）"},
        "tasks": {s.task_id: {
            "prompt_sha256": next(t["prompt_sha256"] for t in plan["tasks"]
                                  if t["task_id"] == s.task_id),
            "model": MODEL, "temperature": TEMP, "seed": SEED, "attempt": 1}
            for s in specs}}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    provider = OpenAICompatProvider(
        max_retries=0, output_limit_param="max_tokens",
        request_max_tokens=REQUEST_MAX_TOKENS)
    provider._auth_validator = make_frozen_validator(
        fa_path, expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)
    done: set[str] = set()
    for summ in RUN_DIR.glob("**/summary.json"):
        try:
            st = json.loads(summ.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        done |= {o["task_id"] for o in st.get("outcomes", [])
                 if o.get("outcome") == "DONE"}
    pending = [s for s in specs if s.task_id not in done]
    print(f"[exec] 总任务 {len(specs)}｜已完成跳过 {len(done)}｜待发 {len(pending)}")
    checkpoint: dict = {"done_task_ids": sorted(done), "updated_at": _now()}
    (RUN_DIR / "checkpoint.json").write_text(
        json.dumps(checkpoint, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    for i in range(0, len(pending), CHECKPOINT_EVERY):
        blk = pending[i:i + CHECKPOINT_EVERY]
        run_d5_gen(blk, provider=provider, model=MODEL, output_root=RUN_DIR,
                   data_root=REG_QAD5,
                   chars_per_token=float(plan["chars_per_token"]),
                   pre_call_cap=HARD_CAP, est_verify=True, id_scan_root=HIST_ROOT,
                   reserved_case_ids=RESERVED)
        done |= {s.task_id for s in blk}
        (RUN_DIR / "checkpoint.json").write_text(json.dumps({
            "done_task_ids": sorted(done),
            "blocks_done": i // CHECKPOINT_EVERY + 1,
            "updated_at": _now()}, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8", newline="\n")
        print(f"[checkpoint] {len(done)}/{len(specs)}｜每题一次零补试")
    # 批末结算（108833 模式：run_d5_gen 只 reserve；实耗取 provider_calls
    # 逐题 usage——含失败题按调用实耗结算，used 覆盖全部调用）
    task_usage: dict[str, int] = {}
    for pc in RUN_DIR.glob("**/provider_calls.jsonl"):
        for line in pc.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            u = (r.get("usage") or {}).get("total_tokens")
            if r.get("task_id") and u is not None:
                task_usage[r["task_id"]] = int(u)
    settled = 0
    for summ in RUN_DIR.glob("**/summary.json"):
        try:
            st = json.loads(summ.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for o in st.get("outcomes", []):
            tid = o.get("task_id")
            if tid and tid not in ledger._data["settled"] and tid in task_usage:
                ledger.settle(tid, usage=task_usage[tid])
                settled += 1
    print(f"[settle] 批末结算 {settled} 题｜used={ledger._data['used']} "
          f"remaining={ledger._data['authorized'] - ledger._data['used']}"
          f"｜Σsettled_usage="
          f"{sum(v['usage'] for v in ledger._data['settled'].values()):,}")
    return 0


def main() -> int:
    if os.environ.get("D5_EXEC") == "1":
        return execute()
    preflight()
    return 0


if __name__ == "__main__":
    sys.exit(main())
