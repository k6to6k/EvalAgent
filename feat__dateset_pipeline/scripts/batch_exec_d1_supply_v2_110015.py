# -*- coding: utf-8 -*-
"""110015：D1 v2 冻结 82 题执行入口（同进程预检→执行；独立账本）。

授权：v2 冻结内 82 任务（0316/0329 不在范围）；
auth-qad1-109970-82-20261210；硬上限 1,022,271；每题一次零补试；
开跑前同进程核对逐题指纹/target_unit_ids/103909 门与证据覆盖；
旧件入口已关闭留档（d1_supply_exec_109970/ENTRY_CLOSED_110015.json）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
ROOT = Path.home() / "maifast/private_corpora"
FREEZE = CWD / "d1_supply_freeze_109970_v2.zip"
OLD_BATCH = ROOT / "d1_supply_exec_109970"
FREEZE_SHA256 = ("c870e0f83e7f7eaa27d21b1240ab5267721201f2f386c2d5629f9"
                 "e9d7f325ee2")
SRC_BATCH = ROOT / "d1_batch_109950"
BATCH = ROOT / "d1_supply_exec_110015"
REG_QAD1 = ROOT / "registry_qad1/unified_registry"
GEN_RUN = CWD / "customer-private/gen_run"
MODEL, TEMP, SEED = "GLM-5.3", 0.0, 20261029
REQUEST_MAX_TOKENS = 8192
HARD_CAP = 1_022_271
AUTH_ID = "auth-qad1-109970-82-20261210"
EXPECT_TASKS = [f"QAD1-{n:04d}" for n in range(263, 347)
                if n not in (316, 329)]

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
        man = json.loads(zf.read("d1_supply_freeze_109970_v2_manifest.json"))
    tasks = man["tasks"]
    assert man["final_tasks"] == len(tasks) == 82
    assert not ({t["task_id"] for t in tasks} & {"QAD1-0316", "QAD1-0329"})
    assert sorted(t["task_id"] for t in tasks) == EXPECT_TASKS, "范围门不符"
    for t in tasks:
        assert t.get("target_unit_ids"), f"{t['task_id']} 缺 target_unit_ids"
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
        seed_id=r["seed_id"], run_id=f"run-109950-{r['task_id']}",
        keep_chunks=r["keep_chunks"], restriction_chunks=[], contextual_chunks=[],
        knowledge_point=r["kp"], angle=r["angle"], manual=True,
        manual_reason="109950 补源筛题入批（S1 现行版回指+四层去重通过）",
        est_input_tokens=r["est_input_tokens"],
        target_unit_ids=r.get("target_unit_ids") or []) for r in rows]


def preflight() -> list[dict]:
    # 110015 前置：旧批零发送零实耗核对 + 旧件入口关闭留档在案
    old_q = json.loads((OLD_BATCH / "quota_ledger.json").read_text(encoding="utf-8"))
    assert old_q["used"] == 0 and not old_q["settled"], "旧批非零实耗，禁止迁移"
    assert (OLD_BATCH / "ENTRY_CLOSED_110015.json").exists(), "旧件未关闭留档"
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
        assert len(prompt) == r["prompt_chars"], \
            f"{r['task_id']} chars 不符"
    # 110015：逐题 target_unit_ids + 103909 门 + 证据覆盖考点（同进程）
    from openkb_eval.datasets.builder.s2_generate.pack_runner import _make_context
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index)
    from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import (
        precheck_task_spec)

    def _chunk_lookup(group: str):
        idx = {}
        for line in (SRC_BATCH / group / "corpus.jsonl").read_text(
                encoding="utf-8").splitlines():
            if line.strip():
                cr = json.loads(line)
                idx[cr["chunk_id"]] = cr.get("text", "")
        return lambda cid: idx.get(cid, "")

    for r in rows:
        spec = specs_of([r])[0]
        assert spec.target_unit_ids, f"{r['task_id']} 单元缺失"
        ctx = _make_context(spec)
        idx = build_evidence_unit_index(ctx)
        units = [u for e in idx.values() for u in e.units
                 if u.unit_id in set(spec.target_unit_ids)]
        assert len(units) == len(set(spec.target_unit_ids)), \
            f"{r['task_id']} 单元不可解析"
        kp_head = re.sub(r"[\s　]+", "", r["kp"])[:14]
        cover = re.sub(r"[\s　]+", "", "".join(u.text or "" for u in units))
        lk = _chunk_lookup(r["group"])
        host_chunks = re.sub(r"[\s　]+", "", "".join(
            lk(u.chunk_id) for u in units))
        assert kp_head in cover or kp_head in host_chunks, \
            f"{r['task_id']} 所选证据未覆盖考点"
        rep = precheck_task_spec(
            task_id=r["task_id"], knowledge_point=r["kp"], angle=r["angle"],
            keep_chunks=r["keep_chunks"], restriction_chunks=[],
            contextual_chunks=[], target_unit_ids=spec.target_unit_ids,
            chunk_text=_chunk_lookup(r["group"]))
        assert not (getattr(rep, "findings", None) or []), \
            f"{r['task_id']} 103909 门退回"
    hist = scan_history()
    cur = {r["prompt_sha256"] for r in rows}
    assert not (cur & hist), f"历史发送命中 {len(cur & hist)}"
    plan = sum(r["budget_total"] for r in rows)
    assert plan == 1_022_270, plan
    reg_max = scan_registry_max()
    assert reg_max == 262, f"登记根 max={reg_max}"
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                          capture_output=True, text=True).stdout.strip()[:10]
    print(f"D1 v2 预检通过（零发送）：commit={head}｜SHA 全等 "
          f"{FREEZE_SHA256[:12]}…｜82 题指纹+单元+103909 门全过｜历史复扫 "
          f"{len(hist)} 指纹零命中｜0316/0329 不在范围｜Σbudget=1,022,270 "
          f"硬上限 1,022,271｜独立账本 {BATCH / 'quota_ledger.json'}")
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
        ledger.set_authorized(82)
    assert ledger._data["authorized"] == 82
    fa = BATCH / "frozen_auth_110015.json"
    fa.write_text(json.dumps({
        "schema_version": "d1-frozen-auth/1", "authorization_id": AUTH_ID,
        "demand": 110015, "created_at": _now(),
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "reasoning_effort": "low",
                              "request_max_tokens": REQUEST_MAX_TOKENS,
                              "sdk_max_retries": 0,
                              "entry": "pack_runner.run_batch"
                                       "（freeze_precheck=True；每任务一次不补试）",
                              "repo_entry": __file__},
        "authorization": {"max_requests": 82, "planned_budget": 1_022_270,
                          "hard_cap": HARD_CAP, "retries": 0,
                          "basis": "110015 明确授权 v2 冻结 82 任务"
                                   "（0316/0329 不在范围；旧件入口已关闭"
                                   "留档）"},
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
    print(f"[exec] 总任务 82｜已完成跳过 {len(done)}｜待发 {len(pending)}")
    blocks = [pending[:1]] + [pending[i:i + 11] for i in range(1, len(pending), 11)]
    for bi, blk in enumerate([b for b in blocks if b], start=1):
        run_batch(specs_of(blk), output_root=BATCH / "runs", id_scan_root=ROOT,
                  provider=provider, pre_call_cap=HARD_CAP, max_calls_per_task=1,
                  freeze_precheck=True)
        settle([r["task_id"] for r in blk])
        print(f"[checkpoint] block {bi}｜done={len(ledger_done())}/82｜"
              f"quota used={ledger._data['used']}｜每任务一次零补试")
    print(f"[settle] 终态：used={ledger._data['used']}/82｜remaining="
          f"{ledger.remaining}")
    return 0


def main() -> int:
    if os.environ.get("D1_EXEC") == "1":
        return execute()
    preflight()
    return 0


if __name__ == "__main__":
    sys.exit(main())
