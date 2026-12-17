# -*- coding: utf-8 -*-
"""109727：D3 替补补产 6 题执行入口（同进程预检→执行；独立账本绑定本次授权；执行等单独授权，本轮零模型调用仅备妥）。

授权：QAD3-0260..0265 仅 6 题（109727 净缺口 6；余 5 替补不发送）；
auth-qad3-109727-6-20261210；硬上限 62,714；每题一次零补试；
已发送口径结算（sent_request_usage）。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
GEN_RUN = CWD / "customer-private/gen_run"
RUN_DIR = GEN_RUN / "batch_exec_d3_fill2_109727"
FREEZE = CWD / "d3_fill2_freeze_109727.zip"
FREEZE_SHA256 = ("abc632d7ffe00ef13b57538d51217e86108d321dfe62661cfe93ab13c"
                 "4fb67b4")
MODEL, TEMP, SEED = "GLM-5.3", 0.0, 20261110
REQUEST_MAX_TOKENS = 8192
HARD_CAP = 62_714
AUTH_ID = "auth-qad3-109727-6-20261210"
EXPECT_RANGE = [f"QAD3-{n:04d}" for n in range(260, 266)]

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

from openkb_eval.datasets.builder.s2_generate.qad3 import (  # noqa: E402
    build_qad3_gen_prompt, scan_qad3_allocated_ids, sent_request_usage)


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_freeze() -> dict:
    with zipfile.ZipFile(FREEZE) as zf:
        return json.loads(zf.read("d3_fill2_freeze_109727_manifest.json"))


def scan_history() -> set[str]:
    shas: set[str] = set()
    for f in GEN_RUN.glob("**/provider_calls.jsonl"):
        if RUN_DIR in f.parents:
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    shas.add(json.loads(line).get("prompt_sha256") or "")
                except Exception:
                    pass
    shas.discard("")
    return shas


def preflight() -> dict:
    assert sha_b(FREEZE.read_bytes()) == FREEZE_SHA256, "冻结件 SHA 不符"
    with zipfile.ZipFile(FREEZE) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
    man = load_freeze()
    tasks = man["tasks"]
    assert man["final_tasks"] == len(tasks) == 6
    got = [t["case_id_range"] for t in tasks]
    assert got == EXPECT_RANGE, f"范围门：{got}"
    # 实发指纹复算 + 证据锚定（版本账感知语料）
    import importlib.util as _iu
    _s = _iu.spec_from_file_location("d3_specs_109168",
                                     REPO / "scripts/d3_specs_109168.py")
    _m = _iu.module_from_spec(_s)
    sys.modules.setdefault("d3_specs_109168", _m)
    _s.loader.exec_module(_m)
    docs = _m.load_corpus()
    for t in tasks:
        p = build_qad3_gen_prompt(t["chain_id"], t["doc_a_id"],
                                  t["hop1_excerpt"], t["doc_b_id"],
                                  t["hop2_excerpt"])
        assert sha(p) == t["prompt_sha256"], f"{t['chain_id']} 指纹不符"
        assert t["hop1_excerpt"] in docs[t["doc_a_id"]] \
            and t["hop2_excerpt"] in docs[t["doc_b_id"]], \
            f"{t['chain_id']} 证据不锚定"
    hist = scan_history()
    cur = {t["prompt_sha256"] for t in tasks}
    assert not (cur & hist), f"历史发送命中 {len(cur & hist)}"
    plan = sum(t["budget_total"] for t in tasks)
    assert plan == 62_713, plan
    ids = [c for c in scan_qad3_allocated_ids(GEN_RUN) if c.startswith("QAD3-")]
    reg_max = max(int(c.rsplit("-", 1)[1]) for c in ids)
    assert reg_max == 259, f"题号 max={reg_max}"
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                          capture_output=True, text=True).stdout.strip()[:10]
    print(f"D3 替补补产预检通过（零发送）：commit={head}｜SHA 全等 {FREEZE_SHA256[:12]}…"
          f"｜6 题指纹+锚定全过｜历史复扫 {len(hist)} 指纹零命中｜新号 0260 起"
          f"｜Σbudget=62,713 硬上限 62,714｜独立账本 {RUN_DIR}")
    return man


def execute() -> int:
    from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config
    from openkb_eval.datasets.builder.s2_generate.frozen_auth import (
        make_frozen_validator)
    import openkb_eval.datasets.builder.s2_generate.provider as prov_mod
    from openkb_eval.datasets.builder.s2_generate.generate import (
        build_dedup_registry)
    from openkb_eval.datasets.builder.s2_generate.qad3 import (
        run_qad3_generation, write_case)
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
    from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger
    man = preflight()
    tasks = man["tasks"]
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(RUN_DIR / "quota_ledger.json")
    ledger = QuotaLedger(RUN_DIR / "quota_ledger.json")
    if ledger._data["authorized"] == 0:
        ledger.set_authorized(6)
    assert ledger._data["authorized"] == 6
    fa = RUN_DIR / "frozen_auth_109727.json"
    fa.write_text(json.dumps({
        "schema_version": "d3-frozen-auth/1", "authorization_id": AUTH_ID,
        "demand": 109727, "created_at": _now(),
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "reasoning_effort": "low",
                              "request_max_tokens": REQUEST_MAX_TOKENS,
                              "sdk_max_retries": 0, "entry": __file__},
        "authorization": {"max_requests": 6, "planned_budget": 62_713,
                          "hard_cap": HARD_CAP, "retries": 0,
                          "basis": "109727 净缺口 6（复验 0 回收）→ 替补择优 "
                                   "QAD3-0260..0265（余 5 替补不发送）"},
        "tasks": {t["chain_id"]: {"prompt_sha256": t["prompt_sha256"],
                                  "model": MODEL, "temperature": TEMP,
                                  "seed": SEED, "attempt": 1}
                  for t in tasks}}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    provider = prov_mod.OpenAICompatProvider(
        max_retries=0, output_limit_param="max_tokens",
        request_max_tokens=REQUEST_MAX_TOKENS)
    provider._auth_validator = make_frozen_validator(
        fa, expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)
    sent_hist = sent_request_usage(RUN_DIR / "provider_calls.jsonl")
    pending = [t for t in tasks if t["chain_id"] not in sent_hist]
    print(f"[exec] 总任务 6｜已发送跳过 {len(sent_hist)}｜待发 {len(pending)}"
          f"（余 5 替补 spec-only 不在任务集）")
    existing = [c for c in scan_qad3_allocated_ids(GEN_RUN)
                if c.startswith("QAD3-")]
    allocator = CaseIdAllocator.from_existing_ids(sorted(existing),
                                                   dataset_id="QA-D3")
    dedup_registry = build_dedup_registry(GEN_RUN)
    batch_seen: set[str] = set()
    records, call_log, outcomes = [], [], []
    for i, t in enumerate(pending):
        case_id = allocator.next_id()
        case, outcome = run_qad3_generation(
            seed_id=t["chain_id"], doc_a_id=t["doc_a_id"],
            doc_a_text=t["hop1_excerpt"], doc_b_id=t["doc_b_id"],
            doc_b_text=t["hop2_excerpt"], provider=provider, model_name=MODEL,
            budget_config=load_budget_config()[0], case_id=case_id,
            dedup_registry=dedup_registry, batch_seen=batch_seen,
            temperature=TEMP, seed=SEED)
        outcomes.append({"task_id": t["chain_id"], "case_id": case_id,
                         **{k: v for k, v in outcome.items()
                            if k != "raw_response_full"}})
        call_log.append({"task_id": t["chain_id"], "case_id": case_id,
                         "prompt_sha256": t["prompt_sha256"],
                         "raw_response": str(outcome.get("raw_response_full"))[:8000],
                         "provider_report": outcome.get("provider_report")})
        if case is not None:
            records.append({"case": case.model_dump(mode="json"),
                            "trace": {"case_id": case_id,
                                      "task_id": t["chain_id"],
                                      "chain_id": t["chain_id"],
                                      "prompt_sha256": t["prompt_sha256"]}})
        if (i + 1) % 5 == 0 or i + 1 == len(pending):
            blk = RUN_DIR / f"run-d3-fill2-{((i + 1) // 6):03d}"
            write_case(blk, records, {"outcomes": outcomes, "task_ledger": {
                o["task_id"]: {"status": o["outcome"]} for o in outcomes}})
            (RUN_DIR / "provider_calls.jsonl").write_text(
                "\n".join(json.dumps(x, ensure_ascii=False) for x in call_log) + "\n",
                encoding="utf-8", newline="\n")
            print(f"[checkpoint] {i + 1}/{len(pending)}｜每题一次零补试")
    sent = sent_request_usage(RUN_DIR / "provider_calls.jsonl")
    for tid, info in sent.items():
        if tid not in ledger._data["settled"]:
            ledger.settle(tid, usage=int(info["usage_total"]))
    usage = sum(v["usage_total"] for v in sent.values())
    acc = sum(1 for o in outcomes if o["outcome"] == "accepted")
    print(f"[settle] 终态：used={ledger._data['used']}/6｜remaining="
          f"{ledger.remaining}｜Σusage={usage:,}（硬上限 {HARD_CAP:,}）｜"
          f"accepted {acc}")
    return 0


def main() -> int:
    if os.environ.get("D3_EXEC") == "1":
        return execute()
    preflight()
    return 0


if __name__ == "__main__":
    sys.exit(main())
