# -*- coding: utf-8 -*-
"""105744：D3 N1-N12 统一批执行入口（授权执行；正常入口即本流程）。

单进程四步（复用同一环境）：
  1) 加载仓库 .env（只读解析注入进程环境；不修改文件、不打印值）；
  2) 应用本批授权参数（ctx 128000 / max_output 8192 / request 8192 /
     margin 0.05 / reasoning low）——执行层覆盖，.env 不动；
  3) 零请求预检（105731 已验证口径）：六预算值+reasoning=low+端点在位+
     12 条 prompt 指纹与 105598 逐题一致+规划==112,059+max_tokens 同源 8192+
     seed=20261029+SDK 重试 0；任一失败 exit(2) 零发送；
  4) 执行：独立授权账本（authorized=12）+99856 发送边界校验器（prompt
     指纹+seed+model+temperature 白名单）+105518 闸门（每题 1 次/批 12 次/
     零补试）+run_qad3_generation 真实生成。首题过门后继续；程序失败/
     身份不符→暂停，保留原始响应与账本 reservation 等用户放行。

106146 增补（6459d1f 条款截取修复接入冻结与恢复入口）：
  - 预检新增节选完整性校验（build_excerpt.truncated → 冻结前停止该题）；
  - D3_ONLY=N7 式范围白名单：放行范围外题目不进入指纹门槛与执行（原
    账本/原参数沿用）；范围内题指纹必须与 105598 冻结一致；
  - D3_PREFLIGHT_ONLY=1 试跑模式：仅预检逐题状态+只读账本核对后退出，
    零模型调用、零发送、不创建/修改任何账本；
  - 执行侧复检：发送前重建节选，截断即停止——零发送零占用暂停等放行。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
RUN_DIR = CP / "gen_run/batch_exec_105744"

AUTH = {"seed": 20261029, "temperature": 0.0, "model": "glm-5.3",
        "reasoning_effort": "low", "context_window": 128_000,
        "max_output_tokens": 8_192, "request_max_tokens": 8_192,
        "chars_per_token": 2.2, "margin_ratio": 0.05,
        "output_limit_param": "max_tokens",
        "batch_calls_cap": 12, "plan_expected": 112_059, "token_hard_cap": 112_060}
OVERRIDES = {
    "OPENKB_S2_LLM_CONTEXT_WINDOW": "128000",
    "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS": "8192",
    "OPENKB_S2_LLM_REQUEST_MAX_TOKENS": "8192",
    "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO": "0.05",
    "OPENKB_S2_LLM_REASONING_EFFORT": "low",
}
DIGEST_FIELDS = ("task_id", "question", "hop1", "hop2", "bridge_anchor")
#: 106146 环境开关：D3_ONLY=逗号分隔放行范围（如 N7）；D3_PREFLIGHT_ONLY=1
#: 仅预检零发送退出（不创建/修改账本）。二者均作用于同一实际入口。
D3_ONLY_ENV = "D3_ONLY"
D3_PREFLIGHT_ONLY_ENV = "D3_PREFLIGHT_ONLY"
#: 106148 冻结清单覆盖件：D3_FREEZE_ZIP=<zip 名>（项目根）——重授权后的
#: 新指纹清单；缺省仍用 d3_exec_105598.zip（未重授权题一律指纹拦截）。
D3_FREEZE_ZIP_ENV = "D3_FREEZE_ZIP"
_FREEZE_MEMBERS = ("freeze_update_106148.json", "final_freeze_12_105598.json")


def load_repo_env() -> list[str]:
    """解析仓库 .env 注入进程环境（只读；返回加载的变量名，不返回值）。"""
    names: list[str] = []
    env_path = REPO / ".env"
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"(?:export +)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip().strip('"').strip("'")
        os.environ[key] = val
        names.append(key)
    return names


def load_docs() -> dict[str, str]:
    docs: dict[str, str] = {}
    for cf in sorted(CP.glob("gen_run/v2_input_97777/*/corpus.jsonl")) + sorted(
            CP.glob("gen_run/batch_input_96257/*/corpus.jsonl")):
        for line in cf.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                docs.setdefault(r["doc_id"], "")
                docs[r["doc_id"]] += r.get("text") or ""
    return docs


def load_specs_and_targets():
    specs = []
    for z, key, sub in (("d3_rescan_105341_specs.zip", "d3_rescan_105341_specs.json", "frozen_tasks"),
                        ("d3_105439_specs8.zip", "d3_105439_specs8.json", "tasks"),
                        ("d3_batch_105446_specs.zip", "new_specs_105446.json", "tasks")):
        with zipfile.ZipFile(ROOT / z) as zf:
            specs.extend(json.loads(zf.read(key))[sub])
    fz = os.environ.get(D3_FREEZE_ZIP_ENV, "")
    freeze_zip = ROOT / fz if fz else ROOT / "d3_exec_105598.zip"
    with zipfile.ZipFile(freeze_zip) as zf:
        names = zf.namelist()
        member = next((m for m in _FREEZE_MEMBERS if m in names), None)
        assert member is not None, f"冻结件缺少任务表: {freeze_zip.name}: {names}"
        v3 = json.loads(zf.read(member))["tasks"]
    print(f"冻结清单：{freeze_zip.name} :: {member}"
          f"{'（D3_FREEZE_ZIP 覆盖）' if fz else '（缺省 105598）'}")
    assert len(specs) == 12 and len(v3) == 12
    return specs, v3


def load_refs_99813() -> list[dict]:
    """99813 已接受 4 例作防夹带参考（文档原文重合自动放行）。"""
    refs = []
    for tdir in sorted((CP / "gen_run/batch_exec_99813").glob("T*_QAD3-*")):
        f = tdir / "provider_calls.jsonl"
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            raw = json.loads(r["raw_response_full"])
            refs.append({"question": raw["question"],
                         "final_answer": raw["final_answer"],
                         "hops": [{"sub_question": h["sub_question"],
                                   "step_result": h["step_result"],
                                   "evidence_span": h["evidence_span"]}
                                  for h in raw["hops"]]})
    return refs


def preflight(entries, v3, budget_config, reasoning, endpoint_ok, exc_map, scope):
    """零请求预检（106146：+节选完整性；指纹门槛按 D3_ONLY 范围判定）。

    指纹一致性：范围内题必须与 105598 冻结指纹逐题一致——6459d1f 条款
    截取修复改变了 N2/N4/N5/N6/N8/N9 的节选与指纹，重授权前不得发送；
    范围外题目的指纹变化不阻断（仅在逐题状态表留档）。规划与 112,059
    的比对仅在无范围白名单的全量口径下执行（部分范围沿用原账本累计
    口径，单题预算只登记不设新上限——整批硬上限 112,060 沿用）。"""
    issues = []
    if budget_config is None:
        issues.append("budget_config MISSING")
    else:
        for k, want in (("context_window", AUTH["context_window"]),
                        ("max_output_tokens", AUTH["max_output_tokens"]),
                        ("request_max_tokens", AUTH["request_max_tokens"]),
                        ("chars_per_token", AUTH["chars_per_token"]),
                        ("margin_ratio", AUTH["margin_ratio"]),
                        ("output_limit_param", AUTH["output_limit_param"])):
            if getattr(budget_config, k) != want:
                issues.append(f"budget.{k}={getattr(budget_config, k)} ≠ {want}")
    if reasoning != AUTH["reasoning_effort"]:
        issues.append(f"reasoning_effort={reasoning!r} ≠ low")
    if not endpoint_ok:
        issues.append("endpoint config missing")
    for e, t in zip(entries, v3):
        exc = exc_map[e.task_id]
        for d in exc.get("truncation_details", []):
            issues.append(
                f"{e.task_id} 节选完整性未过（{d.get('reason')}：{d.get('doc_id')} "
                f"{d.get('article')} 尾『…{(d.get('tail_context') or '')[-12:]}』）")
        if e.prompt_sha256 != t["prompt_sha256"]:
            issues.append(f"{e.task_id} prompt 指纹与 105598 冻结不一致"
                          f"（6459d1f 修复后须重新授权）")
    sum_est = sum(e.est_input_tokens or 0 for e in entries)
    plan = sum_est + AUTH["batch_calls_cap"] * AUTH["request_max_tokens"] + sum(
        __import__("math").ceil(AUTH["margin_ratio"] * (e.est_input_tokens or 0))
        for e in entries)
    if not scope and plan != AUTH["plan_expected"]:
        issues.append(f"规划 {plan} ≠ {AUTH['plan_expected']}（全量口径）")
    return issues, sum_est, plan


def main() -> int:
    print("== 1) 加载仓库 .env（只读注入进程；值不打印） ==")
    loaded = load_repo_env()
    print(f"已注入 {len(loaded)} 个变量（含端点/密钥/预算基线；值不输出）")
    print("== 2) 应用本批授权参数（执行层覆盖，.env 不修改） ==")
    for k, v in OVERRIDES.items():
        os.environ[k] = v
    print("覆盖：CONTEXT_WINDOW=128000 / MAX_OUTPUT=8192 / REQUEST=8192 / "
          "MARGIN=0.05 / REASONING=low")

    from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config
    from openkb_eval.datasets.builder.s2_generate.config import getenv as pget
    from openkb_eval.datasets.builder.s2_generate.provider import (
        ENV_REASONING_EFFORT, OpenAICompatProvider, ProviderNotConfigured)
    from openkb_eval.datasets.builder.s2_generate.qad3 import (
        build_qad3_allocator, run_qad3_generation, write_case,
        QAD3_GEN_TEMPLATE_ID, QAD3_GEN_TEMPLATE_VERSION)
    from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import (
        BatchExecGate, PlanEntry, build_excerpt, render_exec_plan)
    from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import canonical_json_digest

    print("== 3) 零请求预检（106146：+节选完整性 / 范围白名单 / 试跑模式） ==")
    budget_config, missing, _ = load_budget_config()
    reasoning = pget(ENV_REASONING_EFFORT)
    try:
        OpenAICompatProvider.check_configured()
        endpoint_ok = True
    except ProviderNotConfigured:
        endpoint_ok = False
    docs = load_docs()
    specs, v3 = load_specs_and_targets()
    exc_map = {s["task_id"]: build_excerpt(s, docs) for s in specs}
    entries, _meta = render_exec_plan(
        specs, docs, seed_id_of=lambda t: f"D3-105506-{t}", send_params={
            "model": AUTH["model"], "temperature": AUTH["temperature"], "seed": AUTH["seed"]},
        budget_config=budget_config, digest_fields=DIGEST_FIELDS,
        digest_of=lambda s: canonical_json_digest(s, DIGEST_FIELDS),
        excerpt_of=lambda s: exc_map[s["task_id"]])
    # 逐题状态表（全量 12）：frozen=与 105598 冻结指纹一致；complete=节选完整性
    frozen = {t["task_id"]: t for t in v3}
    rows = [{"task_id": e.task_id,
             "frozen_match": e.prompt_sha256 == frozen[e.task_id]["prompt_sha256"],
             "excerpt_complete": not exc_map[e.task_id].get("truncated"),
             "truncation_details": exc_map[e.task_id].get("truncation_details", []),
             "est": e.est_input_tokens} for e in entries]
    print("逐题状态（frozen=指纹与 105598 冻结一致 | complete=节选完整性）:")
    for r in rows:
        print(f"  {r['task_id']}: frozen={r['frozen_match']} "
              f"complete={r['excerpt_complete']}"
              + (f" 详情={r['truncation_details']}" if r["truncation_details"] else ""))
    # 原账本核对（只读；106146——N1-N6 不重发证据：settled/reservation 双路径）
    led_path = RUN_DIR / "quota_ledger.json"
    if led_path.exists():
        ledger_state = json.loads(led_path.read_text(encoding="utf-8"))
        res = ledger_state.get("reservations") or {}
        res_ids = set(res) if isinstance(res, dict) else set(res)
        sett = ledger_state.get("settled") or {}
        settled_ids = set(sett) if isinstance(sett, dict) else set(sett)
        print(f"原账本（只读）：authorized={ledger_state.get('authorized')} "
              f"used={ledger_state.get('used')} settled={sorted(settled_ids)} "
              f"reservations={sorted(res_ids)}")
        for tid in [f"N{i}" for i in range(1, 7)]:
            key = f"105744-{tid}"
            if key in settled_ids:
                prot = "settled——99856 quota 已完成拒绝重发"
            elif key in res_ids:
                prot = ("reservation 挂起——quota『发送中/未知』拒绝重发并保持暂停"
                        "（105759 S2a 已验证该路径）")
            else:
                prot = "无账本占用"
            print(f"  {tid} 不重发：{prot}")
    # 范围白名单（D3_ONLY）：放行范围外题目不进入指纹门槛与执行
    scope = [x.strip() for x in os.environ.get(D3_ONLY_ENV, "").split(",") if x.strip()]
    if scope:
        known = {r["task_id"] for r in rows}
        unknown = [t for t in scope if t not in known]
        if unknown:
            print(f"{D3_ONLY_ENV} 含未知题目 {unknown}——退出（零发送）")
            return 2
        keep = set(scope)
        specs = [s for s in specs if s["task_id"] in keep]
        v3 = [t for t in v3 if t["task_id"] in keep]
        entries = [e for e in entries if e.task_id in keep]
        print(f"{D3_ONLY_ENV} 范围限定：{scope}（原账本/原参数沿用；范围外指纹变化不阻断）")
    issues, sum_est, plan = preflight(entries, v3, budget_config, reasoning,
                                      endpoint_ok, exc_map, scope)
    if os.environ.get(D3_PREFLIGHT_ONLY_ENV) == "1":
        print(f"试跑预检（零模型调用、零发送、不动账本）："
              f"{'PASS' if not issues else 'STOP'}")
        if scope:
            for e in entries:
                est = e.est_input_tokens or 0
                mg = __import__("math").ceil(AUTH["margin_ratio"] * est)
                print(f"  {e.task_id} 单题预算口径：est={est:,} max_tokens=8192 "
                      f"margin={mg:,} → {est + AUTH['request_max_tokens'] + mg:,}"
                      f"（整批累计硬上限 112,060 沿用；原账本 used 计入累计）")
        else:
            print(f"  全量口径：Σest={sum_est:,} 规划={plan:,}"
                  f"（原冻结口径 112,059——6459d1f 修复后仅作对照）")
        for i in issues:
            print("  ✗", i)
        return 0 if not issues else 2
    if issues:
        print("预检失败——零发送：")
        for i in issues:
            print("  ✗", i)
        return 2
    print(f"预检通过：指纹 {len(entries)}/{len(entries)} 一致 | Σest={sum_est:,} | "
          f"规划={plan:,} | 节选完整性 {len(entries)}/{len(entries)} | "
          f"max_tokens 预留=请求体={budget_config.request_max_tokens} | "
          f"seed={AUTH['seed']} | reasoning=low | SDK 重试 0")

    # —— 运行目录与独立授权账本（非空=断点恢复：读账本+报告跳过已完成） ——
    resume = RUN_DIR.exists() and any(RUN_DIR.iterdir())
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(RUN_DIR / "quota_ledger.json")

    from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger
    ledger = QuotaLedger(Path(os.environ["OPENKB_S2_QUOTA_LEDGER"]))
    ledger.set_authorized(AUTH["batch_calls_cap"])
    prev_report: dict = {}
    if resume:
        try:
            prev_report = json.loads(
                (RUN_DIR / "exec_report_105744.json").read_text(encoding="utf-8"))
        except Exception:
            prev_report = {}
        print(f"断点恢复：账本 used={ledger._data['used']}；"
              f"已完成 {[k for k, v in prev_report.get('tasks', {}).items() if v.get('outcome') == 'accepted']}")

    # —— Provider + 99856 发送边界校验器（指纹+seed+model+temperature 白名单） ——
    whitelist = {e.prompt_sha256: e.task_id for e in entries}

    def auth_validator(prompt: str, seed: int, model: str, temperature: float):
        import hashlib as _h
        fp = _h.sha256(prompt.encode("utf-8")).hexdigest()
        tid = whitelist.get(fp)
        if tid is None:
            return None
        if seed != AUTH["seed"] or temperature != AUTH["temperature"]:
            return None
        return f"105744-{tid}"

    provider = OpenAICompatProvider(
        max_retries=0,
        output_limit_param=budget_config.output_limit_param,
        request_max_tokens=budget_config.request_max_tokens)
    provider._auth_validator = auth_validator
    model_name = os.environ["OPENKB_S2_LLM_MODEL"]

    gate = BatchExecGate(
        [PlanEntry(task_id=e.task_id, seed_id=e.seed_id, chain_id=s["chain_id"],
                   canonical_digest=e.canonical_digest, doc_a_id=s["doc_a_id"],
                   doc_b_id=s["doc_b_id"], prompt_sha256=e.prompt_sha256,
                   prompt_chars=e.prompt_chars, est_input_tokens=e.est_input_tokens)
         for e, s in zip(entries, specs)],
        batch_calls_cap=AUTH["batch_calls_cap"])
    # 占号双根（99813 preflight registry_roots 同口径）：REPO/data + customer-private/gen_run
    # ——N1 首跑误用 0014（与 99813 T1 撞号）；修复后从登记根正确取 max
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
    existing_ids = [c for c in scan_qad3_allocated_ids(REPO / "data") if c.startswith("QAD3-")]
    existing_ids += [c for c in scan_qad3_allocated_ids(CP / "gen_run") if c.startswith("QAD3-")]
    # 106146：本批已登记占号一并计入（refused/失败题无 case 文件，仅存于
    # exec_report/provider_calls——如 N6=QAD3-0022），避免续跑题复用同号
    recorded: set = set()
    for t in prev_report.get("tasks", {}).values():
        cid = t.get("case_id")
        if isinstance(cid, str) and cid.startswith("QAD3-"):
            recorded.add(cid)
    pcf = RUN_DIR / "provider_calls.jsonl"
    if pcf.exists():
        for line in pcf.read_text(encoding="utf-8").splitlines():
            if line.strip():
                cid = json.loads(line).get("case_id")
                if isinstance(cid, str) and cid.startswith("QAD3-"):
                    recorded.add(cid)
    existing_ids += sorted(recorded)
    allocator = CaseIdAllocator.from_existing_ids(existing_ids, dataset_id="QA-D3")
    refs = load_refs_99813()

    print("== 4) 执行（首题过门后继续；失败暂停保留响应与账本） ==")
    # 106147 累积语义：恢复/范围放行模式下报告与候选一律累积——历史任务
    # 段（N1-N6 outcome）与审计段（correction_105759 / resume_*）保留，
    # 既有 cases_partial 候选续跑追加而非覆盖（write_case 为整文件重写，
    # 传入累积 records 才不丢 0018-0021）。
    report = {"demand": 105744, "authorization": "N1-N12；12 次/每题 1 次/零补试/"
              "硬上限 112,060；105731 路径；105598 输入；105683 预算",
              "started_at": datetime.now(timezone.utc).isoformat(),
              "tasks": dict(prev_report.get("tasks", {})),
              "paused": False, "model": model_name}
    for _k, _v in prev_report.items():
        if _k.startswith(("correction_", "resume_")):
            report[_k] = _v
    records: list[dict] = []
    _cp = RUN_DIR / "cases_partial.json"
    if _cp.exists():
        try:
            records = json.loads(_cp.read_text(encoding="utf-8"))
        except Exception:
            records = []
    commitment = 0
    done_prev = {k: v for k, v in prev_report.get("tasks", {}).items()
                 if v.get("outcome") == "accepted"}
    # 批累计请求数：prior_sends=历史全部真实发送题（accepted/refused 等，
    # 不含 skipped/blocked/EXCERPT_TRUNCATED 零占用项）；attempted=本段实际
    # 过门发送数（done_prev 重建不重计——其已在 prior_sends 内）
    prior_sends = sum(
        1 for _t in prev_report.get("tasks", {}).values()
        if _t.get("outcome") not in (None, "skipped_batch_paused",
                                     "blocked_token_cap", "EXCERPT_TRUNCATED"))
    attempted = 0
    if scope:
        report["scoped_run"] = {
            "released_by": "用户明确放行（D3_ONLY 范围；每题一次，零自动补试）",
            "scope": list(scope), "entry": f"{D3_ONLY_ENV}={','.join(scope)}",
            "ledger": "原账本沿用（authorized 12）", "params": "原参数沿用"}
    call_mode = "a" if resume else "w"
    with open(RUN_DIR / "provider_calls.jsonl", call_mode, encoding="utf-8") as callf:
        for idx, (e, s) in enumerate(zip(entries, specs)):
            if e.task_id in done_prev:
                # 断点恢复：上一段已 accepted——重建 gate 计数后跳过（零补试不重发）
                gate.record_send(e.task_id, {"model": AUTH["model"],
                                             "temperature": AUTH["temperature"],
                                             "seed": AUTH["seed"]},
                                 outcome="accepted",
                                 model_reported=done_prev[e.task_id].get("model_reported"))
                report["tasks"][e.task_id] = done_prev[e.task_id]
                commitment += e.est_input_tokens + AUTH["request_max_tokens"] + __import__(
                    "math").ceil(AUTH["margin_ratio"] * e.est_input_tokens)
                continue
            if gate.paused:
                report["tasks"][e.task_id] = {"outcome": "skipped_batch_paused"}
                continue
            exc = build_excerpt(s, docs)
            if exc.get("truncated"):
                # 106146 执行侧复检（冻结前校验的发送侧兜底）：节选截断即停止
                # ——零发送、零占用（不计该题请求次数、不动账本），暂停整批
                # 等放行；修复后完整性重检通过才可再入。
                gate.fail(e.task_id, "excerpt_truncated: " + json.dumps(
                    exc.get("truncation_details", []), ensure_ascii=False)[:200])
                report["tasks"][e.task_id] = {
                    "outcome": "EXCERPT_TRUNCATED",
                    "detail": exc.get("truncation_details", []),
                    "prompt_sha256": e.prompt_sha256, "est": e.est_input_tokens}
                report["paused"] = True
                report["pause_reason"] = gate.paused_reason
                report["pause_release_token"] = gate.release_token
                print(f"  {e.task_id} -> EXCERPT_TRUNCATED——批暂停（零发送零占用），等放行")
                break
            gate.authorize(e.task_id)
            attempted += 1
            est = e.est_input_tokens
            commitment += est + AUTH["request_max_tokens"] + __import__("math").ceil(
                AUTH["margin_ratio"] * est)
            if commitment >= AUTH["token_hard_cap"]:
                gate.fail(e.task_id, f"token 前瞻触顶 commitment={commitment}")
                report["tasks"][e.task_id] = {"outcome": "blocked_token_cap"}
                report["paused"] = True
                break
            case_id = allocator.next_id()
            t0 = time.time()
            try:
                case, outcome = run_qad3_generation(
                    seed_id=e.seed_id, doc_a_id=s["doc_a_id"], doc_a_text=exc["a"],
                    doc_b_id=s["doc_b_id"], doc_b_text=exc["b"],
                    provider=provider, model_name=model_name,
                    budget_config=budget_config, case_id=case_id,
                    reference_samples=refs,
                    temperature=AUTH["temperature"], seed=AUTH["seed"])
            except Exception as exc_err:  # provider/授权异常：原样留痕并暂停
                outcome = {"outcome": "PROVIDER_ERROR", "detail": str(exc_err)[:300],
                           "provider_call": 0}
                case = None
            elapsed = round(time.time() - t0, 3)
            usage_total = None
            model_reported = None
            rep = getattr(provider, "last_call_report", None)
            if isinstance(rep, dict):
                model_reported = rep.get("model_reported")
                usage_total = (rep.get("usage") or {}).get("total_tokens")
            ok = outcome.get("outcome") == "accepted"
            rec = gate.record_send(
                e.task_id, {"model": model_name, "temperature": AUTH["temperature"],
                            "seed": AUTH["seed"], "max_tokens": AUTH["request_max_tokens"]},
                outcome=outcome["outcome"], model_reported=model_reported)
            task_entry = {"case_id": case_id, "outcome": outcome["outcome"],
                          "detail": (outcome.get("detail") or "")[:200],
                          "elapsed_s": elapsed, "usage_total": usage_total,
                          "model_reported": model_reported,
                          "prompt_sha256": e.prompt_sha256, "est": est}
            report["tasks"][e.task_id] = task_entry
            callf.write(json.dumps({
                "task_id": e.task_id, "seed_id": e.seed_id, "case_id": case_id,
                "call_index": rec.call_index, "prompt_sha256": e.prompt_sha256,
                "prompt_chars": e.prompt_chars, "est_input_tokens": est,
                "outcome": outcome["outcome"], "detail": (outcome.get("detail") or "")[:200],
                "raw_response_full": outcome.get("raw_response_full", ""),
                "elapsed_s": elapsed, "usage_total": usage_total,
                "model_reported": model_reported, "sdk_retries": 0,
                "template_id": QAD3_GEN_TEMPLATE_ID,
                "template_version": QAD3_GEN_TEMPLATE_VERSION}, ensure_ascii=False) + "\n")
            callf.flush()
            if ok and case is not None:
                ledger.settle(f"105744-{e.task_id}", usage_total)
                records.append({"case": case.model_dump(mode="json"), "trace": {
                    "case_id": case_id, "dataset_id": "QA-D3", "batch_id": "batch_exec_105744",
                    "seed_id": e.seed_id, "chain_id": s["chain_id"],
                    "build_method": "s2_llm_generate", "dataset_source_mark": "SELF_GEN",
                    "doc_ids": [s["doc_a_id"], s["doc_b_id"]],
                    "model_name": model_name, "model_calls": 1,
                    "template_id": QAD3_GEN_TEMPLATE_ID,
                    "template_version": QAD3_GEN_TEMPLATE_VERSION,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "case_origin": {"kind": "model_generated_candidate",
                                    "real_generation_executed": True, "demand": 105744},
                    "semantic_check": "left_to_S3",
                    "attempts": [{"attempt_no": 1, "outcome": "accepted"}]}})
                # 每题即时落盘（防批末崩溃丢产物——N1 事故教训）
                (RUN_DIR / "cases_partial.json").write_text(
                    json.dumps(records, ensure_ascii=False, indent=1),
                    encoding="utf-8")
            else:
                # 程序失败：暂停整批，保留账本 reservation 与原始响应留痕
                gate.fail(e.task_id, f"{outcome['outcome']}: {outcome.get('detail', '')}")
                report["paused"] = True
                report["pause_reason"] = gate.paused_reason
                report["pause_release_token"] = gate.release_token
                print(f"  {e.task_id} -> {outcome['outcome']}——批暂停，保留响应与账本，等放行")
                break
            (RUN_DIR / "exec_report_105744.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"  {e.task_id} -> {case_id}: {outcome['outcome']} "
                  f"({elapsed}s usage={usage_total} 累计={rec.call_index}/{AUTH['batch_calls_cap']})")

    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    total_used = prior_sends + attempted
    report["settlement"] = {
        "requests_authorized": AUTH["batch_calls_cap"],
        "requests_used": total_used,
        "requests_prior_resumed": prior_sends,
        "accepted": len(records),
        "usage_known_total": sum(t.get("usage_total") or 0 for t in report["tasks"].values()),
        "usage_unknown": 0, "commitment_total": commitment,
        "plan": plan, "hard_cap": AUTH["token_hard_cap"],
        "paused": report["paused"]}
    report["candidates_for_review"] = [
        {"case_id": r["trace"]["case_id"], "question": str(r["case"].get("question", ""))[:60]}
        for r in records]
    # 未完成=合并任务表中非 accepted（含历史 refused 与未授权未启动题）
    report["incomplete"] = [tid for tid, t in sorted(report["tasks"].items())
                            if t.get("outcome") != "accepted"]
    if scope:
        report["batch_state_after"] = {
            "state": "paused",
            "reason": "范围放行完成；批继续暂停——N6 reservation 挂起保持原样"
                      "（N1-N7 已结算不重发），范围外题未授权一律不发送"}
    (RUN_DIR / "exec_report_105744.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    if records:
        write_case(RUN_DIR, records, {
            "handover": "105744 批执行（N1-N12）候选输出", "demand": 105744,
            "requests_used": total_used, "accepted": len(records),
            "semantic_check": "left_to_S3"})
    print(f"\n批末：requests 累计={total_used}/{AUTH['batch_calls_cap']}"
          f"（历史 {prior_sends} + 本段 {attempted}）"
          f" accepted 候选={len(records)} usage 累计="
          f"{report['settlement']['usage_known_total']:,} "
          f"commitment={commitment:,}/{AUTH['token_hard_cap']:,}")
    print("可送审候选:", [c["case_id"] for c in report["candidates_for_review"]])
    print("未完成项:", report["incomplete"] or "无",
          "| paused:", report["paused"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
