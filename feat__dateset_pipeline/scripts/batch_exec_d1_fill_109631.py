# -*- coding: utf-8 -*-
"""109631：D1 补产 7 题执行入口（同进程预检→执行；独立账本绑定本次授权）。

授权：QAD1-0256..0262（103965 冻结备件复用）；auth-qad1-109631-7-20261210；
硬上限 65,771；每题一次零补试；首任务单独成块+freeze_precheck。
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
FREEZE = CWD / "d1_fill_freeze_109616.zip"
FREEZE_SHA256 = ("4495f91445ad69fcad8f20199fa813b3a8ae0ff084751fdf3fe00fd1d"
                 "b0915aa")
ROOT = Path.home() / "maifast/private_corpora"
SRC_BATCH = ROOT / "d1_batch_103965"
BATCH = ROOT / "d1_fill_109631"
REG_QAD1 = ROOT / "registry_qad1/unified_registry"
GEN_RUN = CWD / "customer-private/gen_run"
MODEL, TEMP, SEED = "GLM-5.3", 0.0, 20261029
REQUEST_MAX_TOKENS = 8192
HARD_CAP = 65_771
AUTH_ID = "auth-qad1-109631-7-20261210"
EXPECT_TASKS = [f"B{n:03d}" for n in range(1, 8)]

for k, v in (("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "8192"),
             ("OPENKB_S2_LLM_REASONING_EFFORT", "low"),
             ("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "8192"),
             ("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.05"),
             ("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens"),
             ("OPENKB_S2_LLM_TIMEOUT_SECONDS", "120")):
    os.environ.setdefault(k, v)
_ENVF = REPO / ".env"
if _ENVF.exists():
    for _line in _ENVF.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            if _line.startswith("export "):
                _line = _line[7:]
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec, _render_prompt_for_est)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def load_freeze() -> list[dict]:
    with zipfile.ZipFile(FREEZE) as zf:
        man = json.loads(zf.read("d1_fill_freeze_109616_manifest.json"))
    tasks = man["tasks"]
    assert man["final_tasks"] == len(tasks) == 7
    assert sorted(t["task_id"] for t in tasks) == EXPECT_TASKS, "范围门不符"
    # 109616 冻结行未携带 target_unit_ids（复验通过时的完整构造含该字段）——
    # 从 103965 est_plan 原行回并，保证重渲染与冻结指纹同构
    est = json.loads((SRC_BATCH / "est_plan_103965.json")
                     .read_text(encoding="utf-8"))["tasks"]
    est_by = {r["task_id"]: r for r in est}
    for t in tasks:
        src = est_by[t["task_id"]]
        t["target_unit_ids"] = src.get("target_unit_ids") or []
        assert src["prompt_sha256"] == t["prompt_sha256"]
    return tasks


def scan_registry_max() -> int:
    # 统一编号口径=run_batch 实际入口 scan_allocated_case_ids（97217 教训）：
    # 覆盖运行产物与交付归档全部 candidates.jsonl，非单一 registry 文件
    from openkb_eval.datasets.builder.s2_generate.generate import (
        scan_allocated_case_ids)
    ids = [c for c in scan_allocated_case_ids(ROOT) if c.startswith("QAD1-")]
    return max(int(c.rsplit("-", 1)[1]) for c in ids)


def scan_history() -> set[str]:
    shas: set[str] = set()
    for root in (ROOT, GEN_RUN):
        for f in root.glob("**/provider_calls.jsonl"):
            if BATCH in f.parents:
                continue
            for line in f.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        shas.add(json.loads(line).get("prompt_sha256") or "")
                    except Exception:
                        pass
    shas.discard("")
    return shas


def specs_of(rows: list[dict]) -> list[TaskSpec]:
    return [TaskSpec(
        task_id=r["task_id"], batch_dir=SRC_BATCH / r["group"],
        seed_id=r["seed_id"], run_id=f"run-109616-{r['task_id']}",
        keep_chunks=r["keep_chunks"], restriction_chunks=[], contextual_chunks=[],
        knowledge_point=r["kp"], angle=r["angle"], manual=True,
        manual_reason="109631 D1 补产（103965 冻结备件复用，每任务一次不补试）",
        est_input_tokens=r["est_input_tokens"],
        target_unit_ids=r.get("target_unit_ids") or []) for r in rows]


def preflight() -> list[dict]:
    assert sha_b(FREEZE.read_bytes()) == FREEZE_SHA256, "冻结件 SHA 不符"
    with zipfile.ZipFile(FREEZE) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
    rows = load_freeze()
    for r in rows:
        if not (SRC_BATCH / r["group"] / "seed_queue.jsonl").exists():
            raise SystemExit(f"{r['task_id']}: 输入组缺失")
        spec = specs_of([r])[0]
        prompt = _render_prompt_for_est(spec)
        assert sha(prompt) == r["prompt_sha256"], f"{r['task_id']} 指纹不符"
        assert math.ceil(len(prompt) / 2.2) == r["est_input_tokens"], \
            f"{r['task_id']} est 不符"
    hist = scan_history()
    cur = {r["prompt_sha256"] for r in rows}
    assert not (cur & hist), f"历史发送命中 {len(cur & hist)}"
    plan = sum(r["budget_total"] for r in rows)
    assert plan == 65_770, plan
    reg_max = scan_registry_max()
    assert reg_max == 255, f"登记根 max={reg_max}"
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                          capture_output=True, text=True).stdout.strip()[:10]
    print(f"D1 补产预检通过（零发送）：commit={head}｜SHA 全等 {FREEZE_SHA256[:12]}…"
          f"｜7 备件重渲染指纹==冻结值｜历史复扫 {len(hist)} 指纹零命中｜新号自 "
          f"QAD1-0256 起｜Σbudget=65,770 硬上限 65,771｜独立账本 "
          f"{BATCH / 'quota_ledger.json'}")
    return rows


def execute() -> int:
    from openkb_eval.datasets.builder.s2_generate.frozen_auth import (
        make_frozen_validator)
    openkb_provider = __import__(
        "openkb_eval.datasets.builder.s2_generate.provider", fromlist=["x"])
    from openkb_eval.datasets.builder.s2_generate.pack_runner import run_batch
    from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger
    rows = preflight()
    rows.sort(key=lambda r: r["est_input_tokens"])
    os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(BATCH / "quota_ledger.json")
    ledger = QuotaLedger(BATCH / "quota_ledger.json")
    if ledger._data["authorized"] == 0:
        ledger.set_authorized(7)
    assert ledger._data["authorized"] == 7
    fa = BATCH / "frozen_auth_109631.json"
    fa.write_text(json.dumps({
        "schema_version": "d1-frozen-auth/1", "authorization_id": AUTH_ID,
        "demand": 109631, "created_at": _now(),
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "reasoning_effort": "low",
                              "request_max_tokens": REQUEST_MAX_TOKENS,
                              "sdk_max_retries": 0,
                              "entry": "pack_runner.run_batch"
                                       "（freeze_precheck=True；每任务一次不补试）",
                              "repo_entry": __file__},
        "authorization": {"max_requests": 7, "planned_budget": 65_770,
                          "hard_cap": HARD_CAP, "retries": 0,
                          "basis": "109631 明确授权 D1 补产 7 题"
                                   "（QAD1-0256..0262）"},
        "tasks": {r["task_id"]: {"prompt_sha256": r["prompt_sha256"],
                                 "model": MODEL, "temperature": TEMP,
                                 "seed": SEED, "attempt": 1} for r in rows}},
        ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    provider = openkb_provider.OpenAICompatProvider(
        max_retries=0, output_limit_param="max_tokens",
        request_max_tokens=REQUEST_MAX_TOKENS)
    provider._auth_validator = make_frozen_validator(
        fa, expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)

    def ledger_done() -> set[str]:
        p = BATCH / "runs" / "task_ledger.json"
        if not p.exists():
            return set()
        led = json.loads(p.read_text(encoding="utf-8"))
        return {t for t, e in (led.get("tasks") or {}).items()
                if e.get("status") == "DONE"}

    def settle(tids: list[str]) -> None:
        p = BATCH / "runs" / "task_ledger.json"
        if not p.exists():
            return
        led = json.loads(p.read_text(encoding="utf-8"))
        for tid in tids:
            e = (led.get("tasks") or {}).get(tid)
            if e and e.get("status") == "DONE" \
                    and tid not in ledger._data["settled"]:
                ledger.settle(tid, usage=int(e.get("usage_known_total") or 0))

    done = ledger_done()
    pending = [r for r in rows if r["task_id"] not in done]
    print(f"[exec] 总任务 7｜已完成跳过 {len(done)}｜待发 {len(pending)}")
    blocks = [pending[:1]] + [pending[i:i + 6] for i in range(1, len(pending), 6)]
    for bi, blk in enumerate([b for b in blocks if b], start=1):
        run_batch(specs_of(blk), output_root=BATCH / "runs", id_scan_root=ROOT,
                  provider=provider, pre_call_cap=HARD_CAP, max_calls_per_task=1,
                  freeze_precheck=True)
        settle([r["task_id"] for r in blk])
        print(f"[checkpoint] block {bi}｜done={len(ledger_done())}/7｜"
              f"quota used={ledger._data['used']}｜每任务一次零补试")
    print(f"[settle] 终态：used={ledger._data['used']}/7｜remaining="
          f"{ledger.remaining}")
    return 0


def main() -> int:
    if os.environ.get("D1_EXEC") == "1":
        return execute()
    preflight()
    return 0


if __name__ == "__main__":
    sys.exit(main())
