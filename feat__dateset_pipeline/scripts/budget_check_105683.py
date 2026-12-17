# -*- coding: utf-8 -*-
"""105683：实际执行环境预算配置核对+逐题复算整批 token 硬上限（零模型调用）。

配置依据（授权/执行留痕考古，非当前 shell 环境推测）：
- 99813（D3 批）authorization：「GLM-5.3/temp 0.0/seed 20261029/reasoning low/
  max_tokens 8192/SDK 重试 0；Σest 7,465/规划 40,607/硬上限 40,608」
- 103965（D1 批）authorization：「生产口径 2.2/0.1 … seed=20261029/low/
  max_tokens=8192/SDK 重试 0」+ 执行留痕「OpenAICompatProvider 构造
  （max_retries=0/output_limit_param=max_tokens/request_max_tokens=8192）」
- 公式验证（99813 数字精确闭合）：Σest=1,832+1,854+1,997+1,782=7,465；
  规划=Σest+n×8,192+ceil(5%×Σest)=7,465+32,768+374=40,607；硬上限=规划+1
  （等额即拦，>= 拦截口径）→ chars_per_token=2.2、margin=5%、
  request=max_output=8192
- 97979（D5 诊断批）记录「覆盖仓库 .env 陈旧值 2.2/4096/128000/0.1」→
  context_window 生产值 128,000（.env 陈旧值，103965/99813 未覆盖此项）

修正项（相对 105598）：send seed 20261110→20261029（99813 授权显式值；
  20261110 仅为代码默认，历史 D3 批未用）；prompt_sha256 不受影响（seed
  不进入渲染文本）。

环境结论：本会话核对环境六预算变量缺失（load_budget_config 实测）；
生产值仅存在于批执行 Job 环境（调度方注入）与上述授权留痕——执行前
须由调度方按本清单注入。
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import (  # noqa: E402
    QAD3_EXEC_GATE_VERSION,
    estimate_tokens_for_chars,
)
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    verify_zip_sha256sums,
)

HOME = Path.home()
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
V3_ZIP = ROOT / "d3_exec_105598.zip"
OUT_ZIP = ROOT / "d3_budget_check_105683.zip"

#: 生产执行配置（授权留痕考古值；99813/103965 两批实证生效）
PROD = {
    "model": "glm-5.3",
    "temperature": 0.0,
    "seed": 20261029,                 # 99813/103965 authorization 显式值
    "reasoning_effort": "low",        # 同上（请求体带该键）
    "output_limit_param": "max_tokens",   # provider 构造留痕（网关接受性实证：两批成功响应）
    "request_max_tokens": 8192,       # 授权显式（覆盖仓库 .env 陈旧 4096）
    "max_output_tokens": 8192,        # 97979「request=max_output=8192」
    "chars_per_token": 2.2,           # 103965「生产口径 2.2」；99813 est 精确闭合
    "budget_margin_ratio": 0.05,      # 99813 规划数字闭合（ceil(5%×7,465)=374）
    "context_window": 128_000,        # 仓库 .env 值（97979 记载；两批未覆盖）
    "sdk_max_retries": 0,             # 97190-④ 授权路径强制
}
BATCH_CALLS_CAP = 12


def main() -> None:
    with zipfile.ZipFile(V3_ZIP) as zf:
        v3 = json.loads(zf.read("final_freeze_12_105598.json"))
    tasks = v3["tasks"]
    assert len(tasks) == 12

    # —— 本会话核对环境实测（与生产 Job 环境区分） ——
    cfg, missing_envs, allow_no = load_budget_config()

    # —— 逐题复算（105598 节选输入原样；est=ceil(chars/2.2)） ——
    rows = []
    for t in tasks:
        est = estimate_tokens_for_chars(t["prompt_chars"], PROD["chars_per_token"])
        budget_total = est + PROD["request_max_tokens"] + math.ceil(
            PROD["budget_margin_ratio"] * est)
        headroom = PROD["context_window"] - budget_total
        rows.append({
            "task_id": t["task_id"], "prompt_sha256": t["prompt_sha256"],
            "prompt_chars": t["prompt_chars"], "est_input_tokens": est,
            "request_max_tokens": PROD["request_max_tokens"],
            "margin_tokens": math.ceil(PROD["budget_margin_ratio"] * est),
            "budget_total": budget_total, "headroom_vs_context_window": headroom,
            "budget_gate": "estimate_pass" if headroom >= 0 else "blocked_context_too_long",
        })
    sum_est = sum(r["est_input_tokens"] for r in rows)
    sum_margin = sum(r["margin_tokens"] for r in rows)
    plan = sum_est + BATCH_CALLS_CAP * PROD["request_max_tokens"] + sum_margin
    hard_cap = plan + 1   # 等额即拦（>= 口径，99813/103965 同型）

    report = {
        "demand": 105683, "version": QAD3_EXEC_GATE_VERSION,
        "basis": "105598 节选输入与题目/证据原样沿用（prompt_sha256 逐题一致）；"
                 "配置依据=授权/执行留痕考古；零模型调用",
        "prod_config": {**PROD,
                        "evidence": {
                            "99813_authorization": "GLM-5.3/temp 0.0/seed 20261029/"
                                                   "reasoning low/max_tokens 8192/SDK 重试 0；"
                                                   "Σest 7,465/规划 40,607/硬上限 40,608",
                            "99813_formula_closure": "est 留痕 1832+1854+1997+1782=7,465；"
                                                     "7,465+4×8,192+ceil(5%×7,465)=40,607；"
                                                     "+1=40,608 —— cpt=2.2/margin=5%/8192 精确闭合",
                            "103965_authorization": "生产口径 2.2/0.1…seed 20261029/low/"
                                                    "max_tokens=8192/SDK 重试 0；provider 构造 "
                                                    "output_limit_param=max_tokens（网关接受性："
                                                    "两批成功响应实证）",
                            "97979_note": "仓库 .env 陈旧值 2.2/4096/128000/0.1 被 97979 记载"
                                          "（context_window=128,000 由此；request 4096 已被授权"
                                          "8192 覆盖）"}},
        "correction_vs_105598": {
            "seed": "20261110→20261029（99813 授权显式值；20261110 仅为代码默认，"
                    "历史 D3 批未使用）——prompt_sha256 不受影响（seed 不进入渲染文本）",
            "reasoning_effort": "105598 登记『未配置→请求不带键』；按 99813 生产口径应为 "
                                "low——生产环境须配置 OPENKB_S2_LLM_REASONING_EFFORT=low"},
        "env_check_now": {
            "method": "load_budget_config() 于本会话核对环境实测",
            "result": "六预算变量缺失（missing=" + ",".join(missing_envs) + "）"
                      if missing_envs else "配置在位",
            "conclusion": "生产值仅存在于批执行 Job 环境（调度方注入）与授权留痕——"
                          "本会话环境不可见，不代表生产缺失"},
        "per_task_budget": rows,
        "batch_budget": {
            "sum_est": sum_est, "sum_margin": sum_margin,
            "plan": plan, "hard_cap": hard_cap,
            "formula": "规划=Σest+12×8,192+Σceil(5%×est)；硬上限=规划+1（等额即拦，"
                       ">= 拦截口径，99813/103965 同型）",
            "requests_cap": {"calls": BATCH_CALLS_CAP, "per_task": 1,
                             "auto_retry": 0, "sdk_max_retries": 0},
        },
        "to_be_injected": {
            "who": "批执行 Job 环境的调度方（99813/103965 历史批的执行环境注入者；"
                   "项目记录中无具体姓名，非语料侧陈宇）",
            "vars": {
                "OPENKB_S2_LLM_CONTEXT_WINDOW": 128000,
                "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS": 8192,
                "OPENKB_S2_LLM_REQUEST_MAX_TOKENS": 8192,
                "OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM": "max_tokens",
                "OPENKB_S2_LLM_CHARS_PER_TOKEN": 2.2,
                "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO": 0.05,
                "OPENKB_S2_LLM_REASONING_EFFORT": "low",
            },
            "note": "BASE_URL/API_KEY/MODEL 等鉴权与端点变量沿用历史批配置（值不落件）；"
                    "profile 模式下变量名映射 OPENKB_S2_LLM__<profile>__X",
        },
        "send_params_final": {"model": PROD["model"], "temperature": PROD["temperature"],
                              "seed": PROD["seed"], "reasoning_effort": PROD["reasoning_effort"],
                              "output_limit": {"max_tokens": 8192},
                              "sdk_max_retries": 0},
        "awaiting": "硬上限已按生产口径复算——等用户明确授权后执行（12 次/每题 1 次/零补试）",
    }

    members = {"budget_check_105683.json": json.dumps(report, ensure_ascii=False, indent=1)}
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    assert verify_zip_sha256sums(OUT_ZIP) == []

    print("生产配置（授权留痕考古）：cpt=2.2 / margin=5% / max_tokens=8192（键名 max_tokens）"
          " / seed=20261029 / reasoning=low / ctx=128,000 / SDK 重试 0")
    print("99813 公式闭合验证：Σest 7,465+4×8,192+ceil(5%)=40,607 → 硬上限 40,608 ✓")
    print(f"本会话环境实测：六变量{'缺失（生产值在批执行 Job 环境）' if missing_envs else '在位'}")
    print("逐题复算（105598 节选输入原样）：")
    for r in rows:
        print(f"  {r['task_id']}: chars={r['prompt_chars']:,} est={r['est_input_tokens']:,} "
              f"budget={r['budget_total']:,} headroom={r['headroom_vs_context_window']:,} "
              f"{r['budget_gate']}")
    print(f"\nΣest={sum_est:,} | Σmargin={sum_margin:,} | 规划={plan:,} | "
          f"整批硬上限={hard_cap:,}（等额即拦）| 请求封顶 {BATCH_CALLS_CAP} 次/每题 1 次/零补试")
    print(f"修正：seed 20261110→20261029；reasoning_effort 补登记 low（生产口径）")
    print(f"交付包: {OUT_ZIP.name} sha256="
          f"{hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()[:16]}… SUMS 复验零问题")
    print("零模型调用；等明确授权。")


if __name__ == "__main__":
    main()
