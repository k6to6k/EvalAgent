# -*- coding: utf-8 -*-
"""105721：批执行零请求预检（N1-N12；配置缺失即停止零发送）。

预检矩阵：
A. 环境配置——六预算变量+reasoning_effort=low+端点（BASE_URL/API_KEY/
   MODEL，仅状态不读值）：任一缺失→停止，零发送，报缺项与负责入口；
B. 发送参数核对——预算预留与请求体 max_tokens 同源=8192（load_budget_config
   在位时实测；缺失时按授权口径登记为待注入项）、seed=20261029、SDK 重试=0；
C. 离线逐题复算——105598 节选输入重渲染：prompt SHA-256 逐题一致+est/budget
   （授权口径 cpt=2.2/margin=5%/8192）→ 整批规划须等于 112,059。

授权（105721）：N1-N12，12 次封顶/每题 1 次/零补试/token 硬上限 112,060，
独立授权与账本。零请求预检不发送任何模型调用。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.config import getenv as profile_getenv  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.provider import (  # noqa: E402
    ENV_REASONING_EFFORT,
    OpenAICompatProvider,
    ProviderNotConfigured,
)
from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import (  # noqa: E402
    QAD3_EXEC_GATE_VERSION,
    build_excerpt,
    render_exec_plan,
)
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    canonical_json_digest,
    verify_zip_sha256sums,
)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
V3_ZIP = ROOT / "d3_exec_105598.zip"
OUT_ZIP = ROOT / os.environ.get("D3_PREFLIGHT_OUT", "d3_preflight_105721.zip")

AUTH = {"seed": 20261029, "reasoning_effort": "low",
        "request_max_tokens": 8192, "output_limit_param": "max_tokens",
        "chars_per_token": 2.2, "budget_margin_ratio": 0.05,
        "context_window": 128_000, "sdk_max_retries": 0,
        "batch_calls_cap": 12, "token_hard_cap": 112_060, "plan_expected": 112_059}
DIGEST_FIELDS = ("task_id", "question", "hop1", "hop2", "bridge_anchor")
SEND = {"model": "glm-5.3", "temperature": 0.0, "seed": AUTH["seed"]}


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


def main() -> None:
    print("== A. 环境配置（零请求） ==")
    cfg, missing_envs, _ = load_budget_config()
    reasoning = profile_getenv(ENV_REASONING_EFFORT)
    try:
        OpenAICompatProvider.check_configured()
        endpoint_status = "PRESENT"
        endpoint_missing = []
    except ProviderNotConfigured as exc:
        endpoint_status = "MISSING"
        endpoint_missing = [x.strip() for x in str(exc).split("：")[-1].split("/") if x.strip()]
    env_ok = (cfg is not None and reasoning == AUTH["reasoning_effort"]
              and endpoint_status == "PRESENT")
    env_report = {
        "budget_config": "PRESENT" if cfg else "MISSING",
        "budget_missing_vars": missing_envs,
        "reasoning_effort": {"required": "low", "actual": reasoning or "MISSING",
                             "ok": reasoning == "low"},
        "endpoint": {"status": endpoint_status, "missing_vars": endpoint_missing},
        "env_ok": env_ok,
    }
    if cfg:
        env_report["budget_values"] = {
            "context_window": cfg.context_window,
            "max_output_tokens": cfg.max_output_tokens,
            "request_max_tokens": cfg.request_max_tokens,
            "output_limit_param": cfg.output_limit_param,
            "chars_per_token": cfg.chars_per_token, "margin_ratio": cfg.margin_ratio}
        env_report["max_tokens_consistency"] = (
            cfg.request_max_tokens == AUTH["request_max_tokens"]
            and cfg.output_limit_param == AUTH["output_limit_param"])
    print(json.dumps(env_report, ensure_ascii=False, indent=1))

    print("\n== C. 离线逐题复算（105598 节选输入） ==")
    with zipfile.ZipFile(V3_ZIP) as zf:
        v3 = json.loads(zf.read("final_freeze_12_105598.json"))
    specs_src = []
    for z, key, sub in (("d3_rescan_105341_specs.zip", "d3_rescan_105341_specs.json", "frozen_tasks"),
                        ("d3_105439_specs8.zip", "d3_105439_specs8.json", "tasks"),
                        ("d3_batch_105446_specs.zip", "new_specs_105446.json", "tasks")):
        with zipfile.ZipFile(ROOT / z) as zf2:
            specs_src.extend(json.loads(zf2.read(key))[sub])
    docs = load_docs()
    entries, _ = render_exec_plan(
        specs_src, docs, seed_id_of=lambda t: f"D3-105506-{t}", send_params=SEND,
        budget_config=None, digest_fields=DIGEST_FIELDS,
        digest_of=lambda s: canonical_json_digest(s, DIGEST_FIELDS),
        excerpt_of=lambda s: build_excerpt(s, docs))
    rows, fingerprint_ok = [], True
    for e, t in zip(entries, v3["tasks"]):
        same = e.prompt_sha256 == t["prompt_sha256"]
        fingerprint_ok &= same
        est = math.ceil(e.prompt_chars / AUTH["chars_per_token"])
        rows.append({"task_id": e.task_id, "prompt_sha256_match": same,
                     "prompt_chars": e.prompt_chars, "est": est,
                     "budget_total": est + AUTH["request_max_tokens"]
                     + math.ceil(AUTH["budget_margin_ratio"] * est)})
    sum_est = sum(r["est"] for r in rows)
    sum_margin = sum(math.ceil(AUTH["budget_margin_ratio"] * r["est"]) for r in rows)
    plan = sum_est + AUTH["batch_calls_cap"] * AUTH["request_max_tokens"] + sum_margin
    recalc_ok = (fingerprint_ok and plan == AUTH["plan_expected"])
    print(f"指纹逐题一致: {fingerprint_ok} | Σest={sum_est:,} | 规划={plan:,} "
          f"(期望 {AUTH['plan_expected']:,}) → {'一致' if plan == AUTH['plan_expected'] else '不一致'}")

    preflight = {
        "demand": 105721, "version": QAD3_EXEC_GATE_VERSION,
        "authorization": "N1-N12；12 次封顶/每题 1 次/零补试/token 硬上限 112,060；"
                         "独立授权与账本；105598 冻结输入+105683 预算清单",
        "A_env": env_report,
        "B_send_params": {"seed": AUTH["seed"],
                          "max_tokens_reservation_and_request": {
                              "authorized": 8192, "env_actual": cfg.request_max_tokens if cfg else None,
                              "same_source": "Provider 构造与 BudgetConfig 同读 "
                                             "OPENKB_S2_LLM_REQUEST_MAX_TOKENS（105683 单测验证）"},
                          "sdk_max_retries": AUTH["sdk_max_retries"],
                          "status": "环境在位后随 A 项一并实测生效"},
        "C_recalc": {"fingerprint_all_match": fingerprint_ok,
                     "per_task": rows, "sum_est": sum_est, "sum_margin": sum_margin,
                     "plan": plan, "plan_expected": AUTH["plan_expected"],
                     "recalc_ok": recalc_ok},
        "verdict": "STOP_ZERO_SEND" if not (env_ok and recalc_ok) else "PASS",
        "blocking": [] if env_ok else [
            {"item": "六预算变量缺失", "vars": missing_envs,
             "required_values": {"OPENKB_S2_LLM_CONTEXT_WINDOW": "128000",
                                 "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS": "8192",
                                 "OPENKB_S2_LLM_REQUEST_MAX_TOKENS": "8192",
                                 "OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM": "max_tokens",
                                 "OPENKB_S2_LLM_CHARS_PER_TOKEN": "2.2",
                                 "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO": "0.05"},
             "owner": "批执行 Job 环境调度方（历史批 99813/103965 的环境注入者）"},
            {"item": "reasoning_effort 未配置", "vars": ["OPENKB_S2_LLM_REASONING_EFFORT"],
             "required_values": {"OPENKB_S2_LLM_REASONING_EFFORT": "low"}, "owner": "同上"},
            {"item": "端点配置缺失", "vars": endpoint_missing,
             "required_values": "按历史批注入（密钥只入环境变量，勿在聊天粘贴）",
             "owner": "同上"}],
        "note": "profile 模式下（OPENKB_S2_LLM_PROFILE 已激活）变量名映射 "
                "OPENKB_S2_LLM__<profile>__X；当前为扁平模式",
        "model_calls": 0,
    }

    members = {"preflight_105721.json": json.dumps(preflight, ensure_ascii=False, indent=1)}
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    assert verify_zip_sha256sums(OUT_ZIP) == []

    print(f"\n=== 预检结论: {preflight['verdict']}（零发送，模型调用 0）===")
    if not env_ok:
        print("阻断项：环境配置缺失（具体缺项与要求值见 preflight_105721.json blocking 段）")
        print("负责入口：批执行 Job 环境调度方（历史批 99813/103965 的环境注入者）")
    print(f"离线复算：指纹 {12 if fingerprint_ok else '?'}/12 一致 | 规划 {plan:,} "
          f"{'== 期望 112,059 ✓' if plan == AUTH['plan_expected'] else '≠ 期望（阻断）'}")
    print(f"交付包: {OUT_ZIP.name} sha256="
          f"{hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()[:16]}… SUMS 复验零问题")


if __name__ == "__main__":
    main()
