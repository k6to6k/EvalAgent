# -*- coding: utf-8 -*-
"""108692：QA-D5 第二批 197 项冻结任务执行入口（总分支 feat/dateset_pipeline）。

零模型调用（本轮=离线预检）；197 题等明确授权后一次开跑：
  预检即止：python3 scripts/batch_exec_d5_108672.py（缺省=D5_PREFLIGHT_ONLY）
  授权执行：明确授权后 D5_EXEC=1 运行（账本 authorized=197 随授权建立）

冻结件：d5_freeze_108672.zip（108672 离线冻结；197 任务，处置矩阵随 manifest）。
执行参数：GLM-5.3 / temperature 0.2（D5 入口常量 98141 对账）/ seed 20261029
（103983 核正固定）/ reasoning low / max_tokens 8192 / SDK 重试 0；est 升序；
首题四要素门；每 10 项检查点；每题一次零补试。

批前约定（108672 manifest failure_disposition，入口落地）：
- 单题合法拒答/解析失败/结构无效 → 保全原始响应+记账+检查点终态+继续，
  批末统一离线核查能否回收；
- provider_error/身份未确认或不符/预算超限/连续三题同类失败/账本或产物
  无法可靠保全 → 立即暂停并保全现场（等明确放行，D5_RESUME=1 续跑）；
- 系统性问题 → 从最早公共入口修复+真实反例/已接受正例回归后从原账本恢复。

题号：统一登记根复扫（历史 0001、0004~0066）→ 本批自 QAD5-0067 起，
区间 QAD5-0067~0263（197 题连续）。
运行目录/新账本（组长目录约定未含运行产物明文——沿用现行受控根）：
  customer-private/gen_run/batch_exec_d5_108672/{quota_ledger.json,checkpoint.json,...}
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
FREEZE_ZIP = CWD / "d5_freeze_108672.zip"
FREEZE_SHA256 = ("16992b73dd44470ef97574380c5cfb1fb954f4bd74da08112469d"
                 "be522eae9e5")
RUN_DIR = CWD / "customer-private/gen_run/batch_exec_d5_108672"
REG_QAD5 = Path.home() / "maifast/private_corpora/registry_qad5/unified_registry"

DEMAND = 108692
N_TASKS = 197
MODEL, TEMP, SEED = "GLM-5.3", 0.2, 20261029
REQUEST_MAX_TOKENS = 8192
PLAN, HARD_CAP = 2_159_780, 2_159_781
FIRST_CASE_NUM, LAST_CASE_NUM = 67, 263  # QAD5-0067~0263
CHECKPOINT_EVERY = 10

os.environ.setdefault("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", str(REQUEST_MAX_TOKENS))
os.environ.setdefault("OPENKB_S2_LLM_REASONING_EFFORT", "low")
os.environ.setdefault("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "8192")
os.environ.setdefault("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.05")
os.environ.setdefault("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens")
os.environ.setdefault("OPENKB_S2_LLM_TIMEOUT_SECONDS", "120")
_ENVF = REPO / ".env"  # 总分支挂载若配 .env 则只读注入（凭据不落任何交付件）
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

MANIFEST_MEMBER = "d5_freeze_108672_manifest.json"
PLAN_MEMBER = "plan_d5_gen_108672.json"
SPECS_MEMBER = "specs_d5_108672.jsonl"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_frozen() -> tuple[list[D5GenTaskSpec], dict, dict]:
    """197 specs/manifest/plan 一律取自冻结 zip（实际执行版本绑定冻结件）。"""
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


def scan_registry_nums() -> list[int]:
    """统一登记根+运行目录双根复扫 QAD5 占号（预检 peek 纯计算不消耗）。"""
    nums: set[int] = set()
    reg = REG_QAD5 / "candidates.jsonl"
    for p in [reg] + (list(RUN_DIR.glob("**/candidates*.jsonl"))
                      if RUN_DIR.exists() else []):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                cid = json.loads(line)["case"]["case_id"]
            except Exception:
                continue
            if cid.startswith("QAD5-"):
                nums.add(int(cid.rsplit("-", 1)[1]))
    return sorted(nums)


def preflight() -> dict:
    issues: list[str] = []
    # 1) 冻结件完整 SHA-256 全等 + 成员级复验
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

    # 2) 197 任务实际 prompt 指纹（重渲染==plan==manifest）+快照+est 复算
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
        if len({fm_by[s.task_id]["doc_id"] for _ in [0]}) != 1:
            issues.append(f"{s.task_id}: manifest 缺 doc 绑定")

    # 3) 参数/预算与冻结 manifest 一致
    mp = fm["model_and_protection"]
    if not (MODEL == plan["model_proposed"] and SEED == 20261029
            and str(REQUEST_MAX_TOKENS) in mp["sampling_params"]):
        issues.append("执行参数与冻结 manifest 不一致")
    if not (tot["est_input_tokens_total"] == 519_867
            and tot["projected_total"] + 1 == HARD_CAP
            and fm["budget_recomputed"]["execution_cap_suggestion"]
            .endswith(str(HARD_CAP))):
        issues.append("预算口径与冻结 manifest 不一致")

    # 4) 题号占用（双根复扫；peek 纯计算）
    nums = scan_registry_nums()
    peek_next = f"QAD5-{(max(nums) + 1) if nums else 1:04d}"
    if peek_next != f"QAD5-{FIRST_CASE_NUM:04d}":
        issues.append(f"新号起点 {peek_next} ≠ QAD5-{FIRST_CASE_NUM:04d}（登记根 max="
                      f"{max(nums) if nums else 0}）")
    span = list(range(FIRST_CASE_NUM, LAST_CASE_NUM + 1))
    assert len(span) == N_TASKS

    # 5) 独立账本与运行目录（fresh=空；非空=断点模式待授权轮一致性门）
    resume = RUN_DIR.exists() and any(RUN_DIR.iterdir())
    if resume:
        led_p = RUN_DIR / "quota_ledger.json"
        if not led_p.exists():
            issues.append("断点模式但账本缺失")
        else:
            led = json.loads(led_p.read_text(encoding="utf-8"))
            if led.get("authorized") not in (0, N_TASKS):
                issues.append(f"账本 authorized={led.get('authorized')} 异常")

    # 6) 总分支执行版本
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                          capture_output=True, text=True).stdout.strip()
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                            cwd=REPO, capture_output=True, text=True).stdout.strip()

    est_sum = sum(s.est_input_tokens for s in specs)
    specs.sort(key=lambda s: s.est_input_tokens)
    result = {
        "branch": branch, "commit": head, "freeze_sha256": zip_sha,
        "tasks": len(specs), "fingerprint_pass": not any("指纹" in i for i in issues),
        "est_sum": est_sum, "chars_per_token": cpt,
        "plan": PLAN, "hard_cap": HARD_CAP,
        "case_span": [f"QAD5-{FIRST_CASE_NUM:04d}", f"QAD5-{LAST_CASE_NUM:04d}"],
        "peek_next": peek_next, "registry_occupied": len(nums),
        "run_dir": str(RUN_DIR), "resume_mode": resume, "issues": issues}
    if issues:
        print("预检失败——零发送：")
        for i in issues:
            print("  ✗", i)
        raise SystemExit(2)
    print(f"预检通过（零发送）：分支={branch} commit={head[:10]} | 冻结件 SHA 全等 "
          f"{zip_sha[:16]}… | {len(specs)} 任务 prompt 指纹/快照/est 复算全过"
          f"（cpt={cpt}，Σest={est_sum:,}）| 题号占用 {len(nums)} 个，新号自 "
          f"{peek_next} 起，区间 QAD5-{FIRST_CASE_NUM:04d}~{LAST_CASE_NUM:04d} | "
          f"参数 {MODEL}/temp {TEMP}/seed {SEED}/8192/SDK0 | plan={PLAN:,} "
          f"硬上限={HARD_CAP:,} | 账本：{RUN_DIR / 'quota_ledger.json'}"
          f"（{'断点模式' if resume else '未建——授权执行时 authorized=197'}）")
    return result


def execute() -> int:  # 授权轮入口（D5_EXEC=1；本轮不触发）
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
        ledger.set_authorized(N_TASKS)  # 独立账本，绑定本批授权
    assert ledger._data["authorized"] == N_TASKS
    fa_path = RUN_DIR / "frozen_auth_108692.json"
    fa_path.write_text(json.dumps({
        "schema_version": "d5-frozen-auth/1",
        "authorization_id": "auth-qad5-108743-197-20261208",
        "demand": DEMAND, "created_at": _now(),
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "reasoning_effort": "low",
                              "request_max_tokens": REQUEST_MAX_TOKENS,
                              "sdk_max_retries": 0, "entry": __file__},
        "authorization": {"max_requests": N_TASKS, "planned_budget": PLAN,
                          "hard_cap": HARD_CAP, "retries": 0,
                          "basis": "108672 冻结 + 用户明确授权执行（编号随授权轮登记）"},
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
    # 断点跳过已 DONE（零重发）
    done: set[str] = set()
    for summ in RUN_DIR.glob("**/summary.json"):
        try:
            st = json.loads(summ.read_text(encoding="utf-8"))
        except Exception:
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
                   pre_call_cap=HARD_CAP, est_verify=True, id_scan_root=RUN_DIR)
        done |= {s.task_id for s in blk}
        (RUN_DIR / "checkpoint.json").write_text(json.dumps({
            "done_task_ids": sorted(done),
            "blocks_done": i // CHECKPOINT_EVERY + 1,
            "updated_at": _now()}, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8", newline="\n")
        print(f"[checkpoint] {len(done)}/{len(specs)}｜每题一次零补试")
    return 0


def main() -> int:
    if os.environ.get("D5_EXEC") == "1":
        return execute()
    preflight()  # 缺省=离线预检（零发送；197 题等明确授权后 D5_EXEC=1 开跑）
    return 0


if __name__ == "__main__":
    sys.exit(main())
