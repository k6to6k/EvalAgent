# -*- coding: utf-8 -*-
"""105598：最终核清输入与预算（零模型调用；12 次封顶/每题 1 次/零补试/暂停守卫沿用）。

- 输入策略（99433/99813 同型）：全文继续用于离线消融（规格证据即全文锚定，
  题面及权威证据零改动）；生成 prompt 用**可逐字回锚的条款级原文节选**
  ——锚点=hop1/hop2 权威证据+桥接句，每段为原 doc 连续逐字切片，完整条款
  自带但书/项列举例外与适用前提；超 EXCERPT_ARTICLE_CAP 的题改全文并单列
  原因与新增预算。
- 生产入口 build_qad3_gen_prompt 逐题重渲染：登记完整 prompt SHA-256、
  prompt_chars、发送参数与节选明细（条款号/段长/段数）。
- 配置依据核对：seed=20261110（qad3.py 默认，99813 沿用未覆盖）、
  max_tokens（OUTPUT_LIMIT_PARAM+REQUEST_MAX_TOKENS 未配置即不发送该键）、
  推理档位（REASONING_EFFORT 可选键，配置状态登记）、SDK 重试
  （授权路径强制 max_retries=0，HTTP 请求上限=调用次数）。
- 预算：按实际预算配置逐题列出；六变量当前缺失→列变量名+配置来源
  （profile 机制说明），不用敏感性估算登记执行硬上限。
"""
from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.config import (  # noqa: E402
    ENV_PROFILE,
    current_profile,
    getenv as profile_getenv,
)
from openkb_eval.datasets.builder.s2_generate.provider import (  # noqa: E402
    ENV_REASONING_EFFORT,
)
from openkb_eval.datasets.builder.s2_generate.qad3 import run_qad3_generation  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import (  # noqa: E402
    EXCERPT_ARTICLE_CAP,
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
V2_ZIP = ROOT / "d3_exec_105518.zip"
OUT_ZIP = ROOT / "d3_exec_105598.zip"

BATCH_CALLS_CAP = 12
DIGEST_FIELDS = ("task_id", "question", "hop1", "hop2", "bridge_anchor")
import inspect  # noqa: E402

DEFAULT_SEED = inspect.signature(run_qad3_generation).parameters["seed"].default
DEFAULT_TEMPERATURE = inspect.signature(
    run_qad3_generation).parameters["temperature"].default
SEND_PARAMS = {"model": "glm-5.3", "temperature": DEFAULT_TEMPERATURE,
               "seed": DEFAULT_SEED}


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


def load_specs() -> list[dict]:
    specs: list[dict] = []
    with zipfile.ZipFile(ROOT / "d3_rescan_105341_specs.zip") as zf:
        specs.extend(json.loads(zf.read("d3_rescan_105341_specs.json"))["frozen_tasks"])
    with zipfile.ZipFile(ROOT / "d3_105439_specs8.zip") as zf:
        specs.extend(json.loads(zf.read("d3_105439_specs8.json"))["tasks"])
    with zipfile.ZipFile(ROOT / "d3_batch_105446_specs.zip") as zf:
        specs.extend(json.loads(zf.read("new_specs_105446.json"))["tasks"])
    assert len(specs) == 12
    return specs


def main() -> None:
    with zipfile.ZipFile(V2_ZIP) as zf:
        v2_tasks = json.loads(
            zf.read("final_freeze_12_105518.json"))["tasks"]
    specs = load_specs()
    docs = load_docs()
    budget_config, missing_envs, allow_no = load_budget_config()
    reasoning_effort_cfg = profile_getenv(ENV_REASONING_EFFORT)
    profile_active = current_profile()

    # —— 节选构造（全文题判定：truncated 或锚点无法条款定位） ——
    excerpts, full_text_tasks = {}, []
    for s in specs:
        try:
            exc = build_excerpt(s, docs)
        except ValueError:
            full_text_tasks.append({"task_id": s["task_id"],
                                    "reason": "锚点未逐字命中（回锚失败）"})
            continue
        if exc["truncated"]:
            full_text_tasks.append({
                "task_id": s["task_id"],
                "reason": f"单条款超 {EXCERPT_ARTICLE_CAP} 字（完整条款截断风险）"})
        else:
            excerpts[s["task_id"]] = exc
    excerpt_of = lambda s: (excerpts[s["task_id"]] if s["task_id"] in excerpts
                            else {"a": docs[s["doc_a_id"]], "b": docs[s["doc_b_id"]],
                                  "segments": [{"doc_id": s["doc_a_id"], "article": "（全文）",
                                                "chars": len(docs[s["doc_a_id"]]), "kind": "full"},
                                               {"doc_id": s["doc_b_id"], "article": "（全文）",
                                                "chars": len(docs[s["doc_b_id"]]), "kind": "full"}],
                                  "truncated": False})

    entries, meta = render_exec_plan(
        specs, docs, seed_id_of=lambda t: f"D3-105506-{t}",
        send_params=SEND_PARAMS, budget_config=budget_config,
        digest_fields=DIGEST_FIELDS,
        digest_of=lambda s: canonical_json_digest(s, DIGEST_FIELDS),
        excerpt_of=excerpt_of)
    for e, t in zip(entries, v2_tasks):   # 题面/证据未改：digest 与 105518 一致
        assert e.canonical_digest == t["canonical_digest"], e.task_id

    tasks_out = []
    for e, s in zip(entries, specs):
        exc = excerpt_of(s)
        seg_a = [x for x in exc["segments"] if x["doc_id"] == s["doc_a_id"]]
        seg_b = [x for x in exc["segments"] if x["doc_id"] == s["doc_b_id"]]
        tasks_out.append({
            "task_id": e.task_id, "seed_id": e.seed_id, "chain_id": s["chain_id"],
            "question": s["question"],
            "canonical_digest": e.canonical_digest,
            "input_mode": "excerpt" if e.task_id in excerpts else "full_text",
            "excerpt": {
                "a_articles": [x["article"] for x in seg_a],
                "b_articles": [x["article"] for x in seg_b],
                "a_chars": len(exc["a"]), "b_chars": len(exc["b"]),
                "segments": exc["segments"],
                "verbatim_anchor": "每段为原 doc 连续逐字切片（构建时 assert 回锚）；"
                                   "hop1/hop2 权威证据完整保留在节选内"},
            "prompt_sha256": e.prompt_sha256, "prompt_chars": e.prompt_chars,
            "est_input_tokens": e.est_input_tokens,
            "send_params": SEND_PARAMS,
        })

    total_chars = sum(e.prompt_chars for e in entries)
    config_audit = {
        "seed": {"value": DEFAULT_SEED,
                 "basis": "run_qad3_generation 代码默认（qad3.py 签名）；99813 批"
                          "未覆盖沿用该默认；103965 D1 批显式 20261029 证明执行器"
                          "可覆盖——D3 本批不覆盖"},
        "temperature": {"value": DEFAULT_TEMPERATURE,
                        "basis": "run_qad3_generation 代码默认 0.0"},
        "model": {"value": "glm-5.3", "basis": "99813 provider_report.model_reported 实测"},
        "max_tokens": {
            "configured": budget_config is not None and budget_config.request_max_tokens,
            "rule": "仅当 OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM（白名单 max_tokens/"
                    "max_completion_tokens）与 OPENKB_S2_LLM_REQUEST_MAX_TOKENS 同时"
                    "显式配置才随请求发送；未配置→请求不带输出上限键（不试探网关）——"
                    "授权前建议配置，否则输出由服务端默认控制"},
        "reasoning_effort": {
            "configured_value": reasoning_effort_cfg or None,
            "rule": "OPENKB_S2_LLM_REASONING_EFFORT 可选（白名单 low/medium/high）；"
                    "未配置→请求不新增该键，与 99813 请求体一致（其 usage 内"
                    "reasoning_tokens 131/55/0 为服务端行为）"},
        "sdk_retry": {
            "value": 0,
            "basis": "97190-④：授权执行路径（run_batch 编排/trial 入口）构造 "
                     "Provider 强制 max_retries=0——实际 HTTP 请求上限=调用次数；"
                     "与 105518 零自动补试/12 次封顶同口径"},
    }

    manifest = {
        "demand": 105598, "version": QAD3_EXEC_GATE_VERSION,
        "basis": "d3_exec_105518.zip 基础上核清输入与预算；题面及权威证据零改动"
                 "（canonical digest 逐题一致）；全文继续用于离线消融",
        "tasks": tasks_out,
        "full_text_tasks": full_text_tasks or "无——12 题均可条款级节选",
        "prompt_chars_total": total_chars,
        "config_audit": config_audit,
        "budget": {
            "formula": meta["est_formula"],
            "budget_config_present": budget_config is not None,
            "missing_budget_envs": missing_envs,
            "config_source": {
                "mechanism": f"环境变量经 profile 机制读取（{ENV_PROFILE} 激活 "
                             f"profile 时变量名映射为 OPENKB_S2_LLM__<profile>__X；"
                             f"当前 profile={profile_active or '（扁平模式，未激活）'}）",
                "who": "由生产调度方（批执行 Job 环境）注入；值不落交付件",
                "required_vars": [
                    "OPENKB_S2_LLM_CONTEXT_WINDOW", "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS",
                    "OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "OPENKB_S2_LLM_CHARS_PER_TOKEN",
                    "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM"],
            },
            "per_task_numbers": "六变量配置后 gate 逐题自动给出 est/输出上限/余量"
                                "（budget_detail）；当前缺失→逐题 est=null，不造数",
            "batch_hard_cap": {
                "requests": BATCH_CALLS_CAP, "calls_per_task": 1, "auto_retry": 0,
                "token_cap": "Σest + 12×request_max_tokens + Σmargin（配置后即得；"
                             "本轮不以估算值登记为执行硬上限）"},
            "reference_only": "99813 同型节选输入实测 est 1,782-1,997 tokens/题、"
                              "completion 399-539——参考基线，非授权上限",
        },
        "awaiting": "等用户明确授权后按 105518 闸门执行（12 次封顶/每题 1 次/"
                    "零补试/失败暂停等放行）",
    }

    members = {"final_freeze_12_105598.json": json.dumps(manifest, ensure_ascii=False, indent=1)}
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    assert verify_zip_sha256sums(OUT_ZIP) == []

    ex_tasks = [t for t in tasks_out if t["input_mode"] == "excerpt"]
    print(f"节选渲染: {len(ex_tasks)} 题条款级节选 / 全文题 {len(full_text_tasks)}")
    for t in tasks_out:
        print(f"  {t['task_id']}: {t['input_mode']:8s} chars={t['prompt_chars']:6,} "
              f"A={t['excerpt']['a_articles']} B={t['excerpt']['b_articles']}")
    print(f"prompt_chars 合计 {total_chars:,}（节选口径）")
    print(f"配置核对: seed={DEFAULT_SEED}（代码默认/99813 沿用） | "
          f"max_tokens={'已配置' if budget_config else '未配置→请求不发送该键'} | "
          f"reasoning_effort={reasoning_effort_cfg or '未配置（请求不带该键）'} | "
          f"sdk_retry=0（授权路径强制）")
    print(f"预算: 实际配置 {'就绪' if budget_config else '缺失'}——六变量名+配置来源已登记；"
          f"硬上限=12 次请求（token 上限配置后即得，不以估算登记）")
    print(f"交付包: {OUT_ZIP.name} sha256="
          f"{hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()[:16]}… SUMS 复验零问题")
    print("零模型调用；等明确授权。")


if __name__ == "__main__":
    main()
