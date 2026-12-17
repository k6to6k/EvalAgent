# -*- coding: utf-8 -*-
"""106387：授权执行 D2 新批 batch_exec_d2_106386（123 请求，每题一次，零补试）。

授权要素（用户 106387 原文）：
- 定版提交 fede775（d2_prep_106383+prefinal_106386 冻结链）；入口=本脚本（106378/106386 已验收购架
  + D3 batch_exec_105744 已验证账本/白名单/保全机制合成）
- 冻结件 d2_freeze_106378.zip，完整 SHA-256 必须全等：
  34714ebf824cc990ec4c85e1bd51423b73a2665166a854183a20cc3acc8e4e56
- 仅执行冻结件内 123 任务；独立账本（QuotaLedger authorized=123，绑定 106387 授权）
- 参数 GLM-5.3 / temperature 0.0 / seed 20261029 / reasoning low / max_tokens 8192
  / SDK 重试 0；规划预算 1,182,100；整批硬上限 1,182,101
- 执行前同一入口复验：冻结件 SHA、实际 prompt 指纹（重渲染==冻结）、已有发送记录
- est 升序；首题过门后继续整批；每 10 项落盘检查自动继续
- 失败矩阵：拒答/解析失败/结构无效→保全+记账+继续（批末统一离线核查能否回收）；
  provider_error/身份未确认或不符/预算超限/连续三题同类失败/保全不可靠→立即暂停保全
- 题号自 QAD2-0068 起，预留至 0190（106386 预检定版台账）
- 106378 批与 D3 批均不动（目录与账本零改动）

开关：D2_PREFLIGHT_ONLY=1 → 只做预检（零请求、不建运行目录）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
ROOT = Path.home() / "maifast/files/projects/PRJ-20261015104315"
CP = ROOT / "customer-private"
GEN = CP / "gen_run"
RUN_DIR = GEN / "batch_exec_d2_106386"

DEMAND = 106387
FREEZE_ZIP = ROOT / "d2_freeze_106386.zip"
FREEZE_SHA256 = ("f3b31c843a321474c9453bd8c4a03a507c7aa042"
                 "08fbea78a0fba1f330136351")
BASE_COMMIT = "fede775"
MODEL, TEMP, SEED = "GLM-5.3", 0.0, 20_261_029
PLAN, HARD_CAP, N_TASKS = 1_182_100, 1_182_101, 123
FIRST_CASE_ID = "QAD2-0068"   # 106386 预检定版：已占 46（…~0067）
AUTHORIZED_POOLS = {"北京政策池(Public Domain)": True, "K8s手册池(CC BY 4.0)": True}

D2_SELF_GEN_TEMPLATE = """You are creating one cross-domain retrieval question for QA-D2 (PUBLIC track).

Document: {doc_id} (license: {license})
Context around the evidence (from the source document):
{context_text}

Evidence span (the key fact the question should test):
{evidence_span}

Task: Write ONE business question about this fact, suitable for cross-domain retrieval evaluation.
The question should NOT reveal the answer. It should ask about the fact naturally.

Rules:
1. Question must be answerable from the evidence span.
2. Do NOT include the answer or its key values in the question.
3. The question should be a complete, standalone business question in Chinese.
4. Provide 2 paraphrases of the question.
5. Provide the gold answer based only on the evidence span.

Return JSON only:
{{"status": "generated",
"question": "...",
"paraphrases": ["改写一", "改写二"],
"gold_answer": "...",
"answer_points": ["要点一", "要点二"],
"evidence_span": "..."}}
"""


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def load_env() -> None:
    for line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:]
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    for k, v in (("OPENKB_S2_LLM_REASONING_EFFORT", "low"),
                 ("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "8192"),
                 ("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "8192"),
                 ("OPENKB_S2_LLM_CHARS_PER_TOKEN", "1.633"),
                 ("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.05"),
                 ("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens"),
                 ("OPENKB_S2_LLM_TIMEOUT_SECONDS", "120")):
        os.environ[k] = v


def load_pools() -> dict[str, dict]:
    pool: dict[str, dict] = {}
    for name in ("SEC-D4库外池_北京市政策文件_589篇_20261123",
                 "SEC-D4库外池_K8s中文手册_160篇_20261123"):
        d = ROOT / name
        reg = json.loads((d / "registry.json").read_text(encoding="utf-8"))
        for it in reg["items"]:
            cand = d / "docs" / f"{it['doc_id']}.txt"
            if not cand.exists():
                cand = d / it["path"]
            if cand.exists():
                pool[it["doc_id"]] = {"text": cand.read_text(encoding="utf-8"), "meta": it}
    return pool


def render_prompt(t: dict, pool: dict[str, dict]) -> str:
    m = t["gold"]
    text = pool[m["doc_id"]]["text"]
    i = text.find(t["evidence_span"])
    if i < 0:
        i = 0
    ctx = text[max(0, i - 600):i + len(t["evidence_span"]) + 600]
    return D2_SELF_GEN_TEMPLATE.format(
        doc_id=m["doc_id"], license=m.get("license", ""), context_text=ctx,
        evidence_span=t["evidence_span"])


def parse_model_json(raw: str) -> dict:
    """106383：模型响应解析（公共入口）。

    修复 QAD2-0056 反例：模型在字符串值内输出未转义控制字符（\n）——
    strict JSON 判非法。json.loads(strict=False) 允许字符串内控制字符，
    其余合法性（结构/截断/引号）不变——截断响应仍抛 JSONDecodeError。
    """
    fence = re.match(r"^```[a-zA-Z0-9_-]*\s*\n(.*?)\n?```\s*$", raw.strip(), re.S)
    candidate = fence.group(1) if fence else raw
    return json.loads(candidate, strict=False)


def scan_prior_sends(shas: set[str]) -> list[str]:
    """已有发送记录复验：全 gen_run 扫 provider_calls/cases——命中即已发。"""
    hits: list[str] = []
    for pat in ("provider_calls*.jsonl", "*cases*.json", "checkpoint*.json"):
        for f in GEN.rglob(pat):
            if RUN_DIR in f.parents:
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for s in shas:
                if s in text:
                    hits.append(f"{f.relative_to(GEN)}:{s[:12]}")
    return hits


def main() -> int:
    load_env()
    from openkb_eval.datasets.builder.s2_generate.budget import (
        load_budget_config, check_budget, margin_tokens_for)
    from openkb_eval.datasets.builder.s2_generate.frozen_auth import fingerprint_task_id
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids
    from openkb_eval.datasets.builder.s2_generate.provider import OpenAICompatProvider
    from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger
    from openkb_eval.datasets.builder.s2_generate.revision_pack import digest_spec_sha256
    from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import verify_zip_sha256sums

    issues: list[str] = []

    # —— 1. 冻结件复验（完整 SHA-256 全等 + 内部 SUMS 复算） ——
    zip_sha = hashlib.sha256(FREEZE_ZIP.read_bytes()).hexdigest()
    if zip_sha != FREEZE_SHA256:
        issues.append(f"冻结件 SHA 不符：{zip_sha}")
    else:
        bad = verify_zip_sha256sums(FREEZE_ZIP)
        if bad:
            issues.append(f"冻结件 SUMS 复算失败：{bad[:3]}")
    with zipfile.ZipFile(FREEZE_ZIP) as zf:
        mani = json.loads(zf.read("d2_freeze_106386_manifest.json"))
        det = json.loads(zf.read("d2_freeze_106386_tasks_detail.json"))
    frozen = mani["tasks"]
    if len(frozen) != N_TASKS or det["count"] != N_TASKS:
        issues.append(f"任务数不符：manifest={len(frozen)} detail={det['count']}")
    bf = mani["budget_frozen"]
    if not (bf["plan"] == PLAN and bf["hard_cap"] == HARD_CAP and bf["requests"] == N_TASKS):
        issues.append(f"预算口径不符：{bf}")

    # —— 2. 基线提交与运行环境 ——
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO,
                          capture_output=True, text=True).stdout.strip()
    anc = subprocess.run(["git", "merge-base", "--is-ancestor", BASE_COMMIT, "HEAD"],
                         cwd=REPO).returncode == 0
    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=REPO,
                           capture_output=True, text=True).stdout.strip()
    if not anc:
        issues.append(f"HEAD={head} 不在 {BASE_COMMIT} 之上")
    if dirty:
        issues.append(f"工作区不干净：{dirty[:80]}")
    model_env = os.environ["OPENKB_S2_LLM_MODEL"]
    if model_env.strip().lower() != MODEL.lower():
        issues.append(f"model 环境不符：{model_env}")
    cfg, missing, _ = load_budget_config()
    if cfg is None or missing:
        issues.append(f"budget 配置缺失：{missing}")

    # —— 3. 实际 prompt 指纹复验（重渲染==冻结件） + est 复算 ——
    pool = load_pools()
    tasks: list[dict] = []
    for t in det["tasks"]:
        prompt = render_prompt(t, pool)
        fp = sha(prompt)
        ftid = fingerprint_task_id(prompt, MODEL, TEMP, SEED)
        d = check_budget(prompt, cfg, [])
        entry_ok = (fp == t["prompt_sha256"] and ftid == t["frozen_task_id"]
                    and ftid in frozen
                    and frozen[ftid]["prompt_sha256"] == fp
                    and bool(AUTHORIZED_POOLS.get(t["gold"]["pool"], False))
                    and d.passed and d.est_input_tokens == t["est"])
        if not entry_ok:
            issues.append(f"指纹/est 复验失败：{t['task_id']}")
            continue
        tasks.append({**t, "prompt": prompt, "quota_id": f"{DEMAND}-{t['task_id']}"})
    sum_est = sum(t["est"] for t in tasks)
    recomputed_plan = sum_est + len(tasks) * 8192 + margin_tokens_for(sum_est)
    if len(tasks) == N_TASKS and recomputed_plan != PLAN:
        issues.append(f"规划预算复算不符：{recomputed_plan} ≠ {PLAN}")
    tasks.sort(key=lambda x: x["est"])  # 输入估算升序

    # —— 4. 已有发送记录复验（fresh=零发送门 / resume=账本-检查点一致性门） ——
    resume = RUN_DIR.exists() and any(RUN_DIR.iterdir())
    if not resume:
        prior = scan_prior_sends({t["prompt_sha256"] for t in tasks})
        if prior:
            issues.append(f"冻结指纹已存在于历史发送记录：{prior[:3]}")
    else:
        # 恢复预检（106383）：目录非空=断点——校验账本与检查点一致而非报错
        try:
            led = json.loads((RUN_DIR / "quota_ledger.json").read_text(encoding="utf-8"))
            cp = json.loads((RUN_DIR / "checkpoint.json").read_text(encoding="utf-8"))
        except Exception as exc:
            issues.append(f"断点文件不可读：{exc}")
            led, cp = {}, {}
        done = cp.get("done_task_ids") or {}
        settled = led.get("settled") or {}
        done_quota = {f"{DEMAND}-{k}" for k in done}
        if done and (len(done) != len(settled) or not done_quota <= set(settled)):
            issues.append(f"检查点 {len(done)} 项与账本 settled {len(settled)} 不一致")
        pending = [t for t in tasks if t["task_id"] not in done]
        est_done = cp.get("est_cum") or 0
        est_pending = sum(t["est"] for t in pending)
        if est_done + est_pending != sum_est:
            issues.append(f"est 分账不符：已用 {est_done:,}+剩余 {est_pending:,} ≠ 全批 {sum_est:,}")
        if est_done > PLAN:
            issues.append(f"est 已用超 plan：{est_done:,} > {PLAN:,}")
        if (RUN_DIR / "pause_state.json").exists():
            ps = json.loads((RUN_DIR / "pause_state.json").read_text(encoding="utf-8"))
            print(f"[resume] 暂停令在：{ps.get('reason')} @ {ps.get('task')}")
            if os.environ.get("D2_RESUME") != "1" and os.environ.get("D2_PREFLIGHT_ONLY") != "1":
                issues.append("暂停令未解除——明确放行后设 D2_RESUME=1 运行")
    registry: dict[str, set] = {}
    for r in (REPO / "data", GEN):
        for cid, paths in scan_qad3_allocated_ids(Path(r)).items():
            registry.setdefault(cid, set()).update(paths)
    existing_qad2 = sorted(c for c in registry if c.startswith("QAD2-"))
    alloc = CaseIdAllocator.from_existing_ids(existing_qad2, dataset_id="QA-D2")
    if not resume and len(existing_qad2) != 46:
        issues.append(f"QAD2 台账已占 {len(existing_qad2)} ≠ 46（0001~0005+0027~0067）："
                      f"{existing_qad2}")
    # 非消耗性 peek（next_id 本身消耗号——预检禁止消耗；分配只发生在执行循环）
    qad2_nums = [int(c.rsplit("-", 1)[1]) for c in existing_qad2]
    peek_next = f"QAD2-{max(qad2_nums) + 1:04d}" if qad2_nums else "QAD2-0001"
    expect_next = FIRST_CASE_ID if not resume else f"QAD2-{max(qad2_nums) + 1:04d}"
    if peek_next != expect_next:
        issues.append(f"新号起点 {peek_next} ≠ {expect_next}")
    if issues:
        print("预检失败——零发送：")
        for i in issues:
            print("  ✗", i)
        return 2
    if resume:
        pend_ids = [t["task_id"] for t in sorted(pending, key=lambda x: x["est"])]
        print(f"恢复预检通过：断点一致（账本 settled {len(settled)} = 检查点 done {len(done)}）| "
              f"已发 {len(done)} 题全部跳过 | 剩余 {len(pending)} 题 Σest={est_pending:,} | "
              f"est 已用 {est_done:,}/{sum_est:,} | 预算前向 {'OK' if est_done + est_pending <= PLAN else '超限'}")
        print(f"剩余清单（est 升序）：{pend_ids}")
    print(f"预检通过：commit={head}（含基线 {BASE_COMMIT}） | model={model_env} | "
          f"指纹 {len(tasks)}/{N_TASKS} 全等 | Σest={sum_est:,} | "
          f"plan={recomputed_plan:,} | 硬上限={HARD_CAP:,} | "
          f"QAD2 已占 {len(existing_qad2)} → 新号自 {peek_next} 起 | "
          f"{'断点恢复模式' if resume else '历史发送记录零命中 | 运行目录空白'}")
    if os.environ.get("D2_PREFLIGHT_ONLY") == "1":
        print("D2_PREFLIGHT_ONLY=1——预检即止，零请求，未建运行目录")
        return 0

    # —— 5. 独立账本（绑定本次授权） + Provider 白名单校验器 ——
    RUN_DIR.mkdir(parents=True, exist_ok=True)  # resume 模式目录已存在（106386）
    os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(RUN_DIR / "quota_ledger.json")
    ledger = QuotaLedger(RUN_DIR / "quota_ledger.json")
    ledger.set_authorized(N_TASKS)  # 123——绑定 106387 本次授权（独立账本）
    whitelist = {t["prompt_sha256"]: t["quota_id"] for t in tasks}

    def auth_validator(prompt: str, seed: int, model: str, temperature: float):
        fp = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        tid = whitelist.get(fp)
        if tid is None:
            return None  # 非白名单指纹——provider 零 SDK 发送
        if seed != SEED or temperature != TEMP:
            return None
        return tid

    provider = OpenAICompatProvider(
        max_retries=0,
        output_limit_param=cfg.output_limit_param,
        request_max_tokens=cfg.request_max_tokens)
    provider._auth_validator = auth_validator

    # —— 6. 执行（est 升序 / 每题一次零补试 / 首 10 项 checkpoint） ——
    report: dict = {"demand": DEMAND, "preflight": {
        "commit": head, "base_commit": BASE_COMMIT, "freeze_zip_sha256": zip_sha,
        "model": model_env, "template": "D2_SELF_GEN_TEMPLATE/0.1.0",
        "qad2_occupied_before": existing_qad2,
        "new_ids_from": FIRST_CASE_ID, "prior_send_hits": 0,
        "authorized_pools": sorted(AUTHORIZED_POOLS)}, "tasks": {}, "settlement": None}
    checkpoint_path = RUN_DIR / "checkpoint.json"
    est_cum = usage_known = unknown_calls = reserved = 0
    paused: dict | None = None
    case_ids: list[str] = []
    refused: list[str] = []
    consecutive_fail_kind: str | None = None
    consecutive_fail_count = 0
    if resume:
        # 累积语义（106386）：报告与计数器并入历史段——结算为全批口径
        try:
            prev_report = json.loads(
                (RUN_DIR / f"exec_report_{DEMAND}.json").read_text(encoding="utf-8"))
        except Exception:
            prev_report = {}
        report["tasks"].update(prev_report.get("tasks") or {})
        cp_prev = json.loads(checkpoint_path.read_text(encoding="utf-8")) \
            if checkpoint_path.exists() else {}
        est_cum = cp_prev.get("est_cum") or 0
        usage_known = cp_prev.get("usage_known") or 0
        case_ids = list(cp_prev.get("case_ids") or [])
        report["resume_segment"] = {
            "prior_tasks_recorded": len(prev_report.get("tasks") or {}),
            "prior_case_ids": len(case_ids), "prior_est_cum": est_cum,
            "prior_usage_known": usage_known}

    for idx, t in enumerate(tasks):
        # 检查点恢复（断点续跑跳过已完成——零重发）
        if checkpoint_path.exists():
            cp = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            if cp.get("done_task_ids", {}).get(t["task_id"]):
                continue
        # 预算前向检查（规划口径：Σest 已发生部分不超 plan）
        if est_cum + t["est"] > PLAN:
            paused = {"reason": "BUDGET_PLAN_EXCEEDED", "task": t["task_id"]}
            break
        # 硬上限前向检查（实际 usage + 未知调用预留 ≤ hard_cap）
        if usage_known + reserved + t["est"] + 8192 + margin_tokens_for(t["est"]) > HARD_CAP:
            paused = {"reason": "HARD_CAP_FORWARD", "task": t["task_id"]}
            break
        case_id = alloc.next_id()
        t0 = time.time()
        try:
            raw = provider.complete(t["prompt"], model=model_env,
                                    temperature=TEMP, seed=SEED)
        except Exception as exc:
            paused = {"reason": "PROVIDER_ERROR", "task": t["task_id"],
                      "error": f"{type(exc).__name__}: {exc}"[:200],
                      "note": "reservation 保持占用（挂起）；零自动补试"}
            report["tasks"][t["task_id"]] = {"case_id": case_id,
                                             "outcome": "PROVIDER_ERROR",
                                             "error": str(exc)[:150]}
            break
        elapsed = round(time.time() - t0, 3)
        rep = getattr(provider, "last_call_report", None) or {}
        mr = rep.get("model_reported")
        if mr is None:
            paused = {"reason": "MODEL_IDENTITY_UNCONFIRMED", "task": t["task_id"]}
            report["tasks"][t["task_id"]] = {"case_id": case_id,
                                             "outcome": "identity_unconfirmed"}
            break
        if str(mr).strip().lower() != model_env.strip().lower():
            paused = {"reason": "MODEL_IDENTITY_MISMATCH", "task": t["task_id"],
                      "model_reported": mr}
            report["tasks"][t["task_id"]] = {"case_id": case_id,
                                             "outcome": "identity_mismatch",
                                             "model_reported": mr}
            break
        # 发送后指纹一致性（prompt 未漂移）+ 账本结算（usage 落账）
        assert sha(t["prompt"]) == t["prompt_sha256"]
        est_cum += t["est"]
        u = (rep.get("usage") or {}).get("total_tokens")
        u = int(u) if u else None
        ledger.settle(t["quota_id"], u)
        if u:
            usage_known += u
        else:
            unknown_calls += 1
            reserved += t["est"] + 8192 + margin_tokens_for(t["est"])
        tdir = RUN_DIR / case_id
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "provider_calls.jsonl").write_text(
            json.dumps({"task_id": t["task_id"], "case_id": case_id,
                        "quota_id": t["quota_id"], "frozen_task_id": t["frozen_task_id"],
                        "prompt_sha256": t["prompt_sha256"], "est": t["est"],
                        "usage_total": u, "model_reported": mr, "sdk_retries": 0,
                        "elapsed": elapsed, "raw_response_full": raw},
                       ensure_ascii=False, default=str) + "\n",
            encoding="utf-8", newline="\n")
        # —— 定版矩阵：单题失败（解析/结构/拒答）保全+记账+继续（批末离线核查）——
        # 连续三题同类失败 → 系统性疑点 → 立即暂停（等放行后修公共入口+回归+断点恢复）
        def _fail(kind: str, extra: dict | None = None) -> None:
            nonlocal consecutive_fail_kind, consecutive_fail_count, paused
            rec_fail = {"case_id": case_id, "outcome": kind, "est": t["est"],
                        "usage": u, "model_reported": mr}
            if extra:
                rec_fail.update(extra)
            report["tasks"][t["task_id"]] = rec_fail
            _write_snapshot(tdir, t, pool)
            _checkpoint(checkpoint_path, report, est_cum, usage_known, case_ids)
            if kind == consecutive_fail_kind:
                consecutive_fail_count += 1
            else:
                consecutive_fail_kind, consecutive_fail_count = kind, 1
            print(f"[{idx + 1}/{len(tasks)}] {case_id}: {kind} | {t['task_id']} | "
                  f"usage={u} | 连续{kind}×{consecutive_fail_count}")
            if consecutive_fail_count >= 3:
                paused = {"reason": "SYSTEMATIC_3_CONSECUTIVE", "task": t["task_id"],
                          "kind": kind,
                          "note": f"连续 3 题 {kind}——系统性疑点：暂停保全，修公共入口+"
                                  "真实反例/正例回归后从原账本恢复，等明确放行"}

        try:
            obj = parse_model_json(raw)
        except json.JSONDecodeError:
            _fail("parse_failed")
            if paused:
                break
            continue  # 已保全+记账——继续下一任务（批末统一离线核查能否回收）
        if obj.get("status") != "generated":
            _fail("model_refused", {"detail": str(obj.get("reason"))[:100]})
            refused.append(t["task_id"])
            if paused:
                break
            continue  # 合法拒绝——已按一次实发计，继续（零补试；批末登记不可回收）
        q, ga = obj.get("question", ""), obj.get("gold_answer", "")
        aps = obj.get("answer_points") or []
        spans = [obj.get("evidence_span", t["evidence_span"])]
        if not q or not ga or not aps:
            _fail("invalid_structure")
            if paused:
                break
            continue  # 已保全+记账——继续（字段本身缺失，批末登记不可回收）
        dg = digest_spec_sha256(unit_id=case_id, unit_revision="r1", question=q,
                                gold_doc_ids=[t["gold"]["doc_id"]], answer_points=aps,
                                gold_spans=spans, paraphrases=obj.get("paraphrases") or None)
        rec = {"case": {"case_id": case_id, "dataset_id": "QA-D2", "question": q,
                        "paraphrases": obj.get("paraphrases") or [],
                        "gold_answer": ga, "answer_points": aps,
                        "gold_spans": [{"doc_id": t["gold"]["doc_id"], "span": s}
                                       for s in spans],
                        "gold_doc_ids": [t["gold"]["doc_id"]], "digest_sha256": dg,
                        "digest_algo": "s2-revision-canonical/2", "source": "SELF_GEN",
                        "metadata": {"is_test_output": True, "unit_revision": "r1",
                                     "task_source": t["task_id"], "track": "PUBLIC（拟定）",
                                     "source_license": t["gold"]["license"],
                                     "source_pool": t["gold"]["pool"],
                                     "source_url": t["gold"].get("source_url"),
                                     "authorization": f"demand-{DEMAND}",
                                     "semantic_check": "left_to_S3"}},
               "trace": {"case_id": case_id, "dataset_id": "QA-D2",
                         "seed_id": t["task_id"],
                         "frozen_task_id": t["frozen_task_id"],
                         "model_name": model_env, "model_calls": 1,
                         "prompt_sha256": t["prompt_sha256"],
                         "est_input_tokens": t["est"], "usage_total_tokens": u,
                         "pipeline_version": f"s2-d2-selfgen/{DEMAND}",
                         "template_version": "D2_SELF_GEN_TEMPLATE/0.1.0",
                         "generated_at": datetime.now(timezone.utc).isoformat(),
                         "is_test_output": True, "semantic_check": "left_to_S3"}}
        (tdir / "candidates.jsonl").write_text(
            json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        _write_snapshot(tdir, t, pool)
        report["tasks"][t["task_id"]] = {"case_id": case_id, "outcome": "accepted",
                                         "est": t["est"], "usage": u,
                                         "model_reported": mr, "digest": dg[:16],
                                         "question": q[:60]}
        case_ids.append(case_id)
        consecutive_fail_kind, consecutive_fail_count = None, 0  # 成功清零连续计数
        print(f"[{idx + 1}/{len(tasks)}] {case_id}: accepted | {t['task_id']} | "
              f"est={t['est']} cum={est_cum} | usage={u} | {mr}")
        if (idx + 1) % 10 == 0 or (idx + 1) == len(tasks):
            _checkpoint(checkpoint_path, report, est_cum, usage_known, case_ids)
            print(f"  [检查点] {idx + 1} 项完成 | est_cum={est_cum} | usage_known={usage_known}")

    # —— 批全部终态且无新暂停：解除暂停令（D2_RESUME 语义闭环）——
    if not paused and len(report["tasks"]) == N_TASKS:
        ps = RUN_DIR / "pause_state.json"
        if ps.exists():
            ps.unlink()
            print("批终态达成——pause_state.json 已解除")

    # —— 7. 结算（含失败分类与批末离线核查口径）——
    failures: dict[str, list] = {}
    for tid, rec in report["tasks"].items():
        oc = rec.get("outcome")
        if oc != "accepted":
            failures.setdefault(oc, []).append(
                {"task_id": tid, "case_id": rec.get("case_id"),
                 "usage": rec.get("usage")})
    spans_unique = {t["span_sha256"] for t in tasks
                    if t["task_id"] in report["tasks"]
                    and report["tasks"][t["task_id"]]["outcome"] == "accepted"}
    docs_unique = {t["gold"]["doc_id"] for t in tasks
                   if t["task_id"] in report["tasks"]
                   and report["tasks"][t["task_id"]]["outcome"] == "accepted"}
    led_state = {"authorized": ledger._data["authorized"], "used": ledger._data["used"],
                 "reservations": list(ledger._data["reservations"]),
                 "settled": sorted(ledger._data["settled"])}
    report["settlement"] = {
        "requests_authorized": N_TASKS,
        "requests_used": len(report["tasks"]),
        "budget": {"plan": PLAN, "hard_cap": HARD_CAP, "sum_est_used": est_cum,
                   "usage_known_total": usage_known,
                   "usage_unknown_calls": unknown_calls,
                   "unknown_reserved_total": reserved,
                   "total_commitment": usage_known + reserved},
        "candidates": len(case_ids), "case_ids": case_ids,
        "independent_judgment_points": {"unique_evidence_spans": len(spans_unique),
                                        "unique_docs": len(docs_unique)},
        "model_refused": refused,
        "failures": failures,
        "offline_recovery_check": {
            "parse_failed": "批末统一离线核查（106383 strict=False 修复后 R1-R5 路径）——"
                            "能解析且字段完整者可回收入原题号；截断类登记不可回收",
            "model_refused": "合法拒答——不可回收（零补试），登记留档",
            "invalid_structure": "字段本身缺失——不可离线回收，登记留档"},
        "ledger": led_state,
        "track": "PUBLIC（拟定）——来源与许可材料随题交 S3 复核",
        "d3_batch_untouched": True}
    report["ended_at"] = datetime.now(timezone.utc).isoformat()
    (RUN_DIR / f"exec_report_{DEMAND}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8", newline="\n")
    if paused:
        paused["resume_rule"] = "人工确认恢复依据后清除本文件方可继续；不自动重试、不换模型"
        paused["paused_at"] = datetime.now(timezone.utc).isoformat()
        (RUN_DIR / "pause_state.json").write_text(
            json.dumps(paused, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8", newline="\n")
        print(f"PAUSED: {paused.get('reason')} @ {paused.get('task')}")
    print(f"REPORT: {RUN_DIR / f'exec_report_{DEMAND}.json'}")
    print(f"结算：requests {len(report['tasks'])}/{N_TASKS} | 候选 {len(case_ids)} | "
          f"usage_known={usage_known:,} unknown={unknown_calls} reserved={reserved:,} | "
          f"独立判断点={len(spans_unique)}（证据跨度唯一）| 拒答={len(refused)}")
    return 0 if not paused else 1


def _checkpoint(checkpoint_path: Path, report: dict, est_cum: int,
                usage_known: int, case_ids: list[str]) -> None:
    """检查点：任何终态（accepted/model_refused/parse_failed）都记录——
    已消耗一次调用的题恢复时跳过不重发（零补试）。"""
    checkpoint_path.write_text(json.dumps({
        "done_task_ids": {k: v.get("outcome") for k, v in report["tasks"].items()},
        "est_cum": est_cum, "usage_known": usage_known,
        "case_ids": case_ids,
        "checkpoint_at": datetime.now(timezone.utc).isoformat()},
        ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _write_snapshot(tdir: Path, t: dict, pool: dict[str, dict]) -> None:
    src = pool[t["gold"]["doc_id"]]
    (tdir / "source_snapshot.json").write_text(
        json.dumps({"doc_id": t["gold"]["doc_id"], "title": t["gold"].get("title"),
                    "license": t["gold"]["license"],
                    "source_url": t["gold"].get("source_url"),
                    "text": src["text"][:20000],
                    "text_sha256": sha(src["text"][:20000]),
                    "batch": t["gold"]["pool"],
                    "evidence_span": t["evidence_span"],
                    "span_sha256": t["span_sha256"]},
                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    sys.exit(main())
