"""91333：QA-D3 首轮真实试跑（已批准 ≤3 次真实 HTTP 请求；SDK 重试 0、不补发、不额外探测）。

前置：source .env 加载 + dry-run 通过（91271 验证）。输入只含两份文档+种子+
生成要求（v0.2.0 模板，无人工参考内容，防夹带运行时拦截）。逐次留痕
成功/拒绝/异常；独立目录输出，不覆盖人工参考包与预审包。
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.provider import OpenAICompatProvider  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.provider import ENV_MODEL_NAME  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad2 import NativeEntry  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3 import (  # noqa: E402
    QAD3_GEN_TEMPLATE_ID, QAD3_GEN_TEMPLATE_VERSION, build_qad3_allocator,
    run_qad3_generation, write_case,
)

SRC = REPO / "data/s2_integration/qad3_bridge_selfauthored_20261110"
OUT = REPO / "data/s2_integration/qad3_real_run_20261114"
REQUEST_CAP = 3
REFS = [  # 人工参考样例字段（防夹带；文档原文重合值自动放行）
    {"question": "员工张伟出差乘坐高铁时，按公司标准可乘坐什么座位等级？",
     "final_answer": "张伟出差乘坐高铁时可乘坐高铁一等座", "hops": [
         {"sub_question": "员工张伟的岗位等级是什么？", "step_result": "张伟的岗位等级为 M5 级",
          "evidence_span": "张伟的岗位等级为 M5 级"}]},
    {"question": "设备 SRV-01 按公司规定的维护巡检周期是什么？",
     "final_answer": "SRV-01 应每季度巡检一次", "hops": []},
    {"question": "项目 PRJ-2026-Alpha 的立项申请按公司规定由谁审批？",
     "final_answer": "PRJ-2026-Alpha 的立项申请由总经理审批", "hops": []},
]


def main() -> int:
    assert os.environ.get("OPENKB_S2_LLM_BASE_URL"), "配置未加载：先 source .env"
    budget_config, missing, allow = load_budget_config()
    assert budget_config is not None and not missing, f"预算配置缺失 {missing}"

    provider = OpenAICompatProvider(
        max_retries=0,  # 需求 91333：SDK 重试 0，真实 HTTP ≤3
        output_limit_param=os.environ.get("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM"),
        request_max_tokens=int(os.environ.get("OPENKB_S2_LLM_REQUEST_MAX_TOKENS") or 0) or None,
    )  # base_url/api_key/model 由 provider 自行从环境读取（不在此处触碰密钥值）
    model_name = os.environ[ENV_MODEL_NAME]

    seeds = [json.loads(x) for x in open(SRC / "seed_queue.jsonl", encoding="utf-8") if x.strip()]
    corpus = {json.loads(x)["chunk_id"]: json.loads(x) for x in open(SRC / "corpus.jsonl", encoding="utf-8") if x.strip()}
    assert len(seeds) == 3

    allocator = build_qad3_allocator(REPO / "data")
    records, call_log, outcomes = [], [], []
    http_used = 0
    started = datetime.now(timezone.utc).isoformat()
    run_id = "run-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-d3r1"

    for seed in seeds:
        if http_used >= REQUEST_CAP:
            outcomes.append({"seed": seed["seed_id"], "outcome": "skipped_cap_reached", "provider_call": 0})
            continue
        a, b = seed["chunk_ids"]
        ca, cb = corpus[a], corpus[b]
        case_id = allocator.next_id()
        t0 = time.time()
        case, outcome = run_qad3_generation(
            seed_id=seed["seed_id"], doc_a_id=ca["doc_id"], doc_a_text=ca["text"],
            doc_b_id=cb["doc_id"], doc_b_text=cb["text"],
            provider=provider, model_name=model_name, budget_config=budget_config,
            case_id=case_id, reference_samples=REFS,
        )
        elapsed = round(time.time() - t0, 3)
        http_used += outcome.get("provider_call", 0)
        outcomes.append({"seed": seed["seed_id"], "case_id": case_id, **outcome, "elapsed_s": elapsed})
        # 脱敏调用记录（不含 API key；base_url 只记 host 级? 保守：不记 URL 值）
        call_log.append({
            "seed_id": seed["seed_id"], "case_id": case_id,
            "prompt_chars": outcome.get("prompt_chars"), "est_input_tokens": outcome.get("est_input_tokens"),
            "budget_total": outcome.get("budget_total"), "elapsed_s": elapsed,
            "outcome": outcome["outcome"], "detail": outcome.get("detail", ""),
            "template_id": QAD3_GEN_TEMPLATE_ID, "template_version": QAD3_GEN_TEMPLATE_VERSION,
            "model": model_name, "sdk_retries": 0,
        })
        print(f"{seed['seed_id']} -> {case_id}: {outcome['outcome']} ({elapsed}s) 累计HTTP={http_used}/{REQUEST_CAP}")
        if case is not None:
            records.append({
                "case": case.model_dump(mode="json"),
                "trace": {
                    "case_id": case_id, "dataset_id": "QA-D3", "batch_id": SRC.name,
                    "run_id": run_id, "seed_id": seed["seed_id"],
                    "build_method": "s2_llm_generate", "dataset_source_mark": "SELF_GEN",
                    "chunk_ids": [a, b], "doc_ids": [ca["doc_id"], cb["doc_id"]],
                    "model_name": model_name, "model_calls": 1,
                    "template_id": QAD3_GEN_TEMPLATE_ID, "template_version": QAD3_GEN_TEMPLATE_VERSION,
                    "pipeline_version": "s2-qad3/0.1.0-offline-proto",
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "is_test_output": True,
                    "case_origin": {"kind": "model_generated_candidate", "real_generation_executed": True,
                                    "demand": 91333, "http_requests_used_so_far": http_used},
                    "semantic_check": "left_to_S3",
                    "attempts": [{"attempt_no": 1, "outcome": "accepted"}],
                },
            })

    summary = {
        "handover": "QA-D3 首轮真实生成（需求 91333，负责人批准 ≤3 真实 HTTP）",
        "run_id": run_id, "started_at": started,
        "template": {"id": QAD3_GEN_TEMPLATE_ID, "version": QAD3_GEN_TEMPLATE_VERSION},
        "model": model_name, "sdk_retries": 0, "request_cap": REQUEST_CAP,
        "http_requests_used": http_used, "extra_probing": "无（不补发、不额外探测）",
        "outcomes": outcomes,
        "counts": {"accepted": len(records), "total_seeds": len(seeds),
                   "http_used": http_used},
        "input_purity": "模型输入仅两份文档+种子+生成要求；防夹带运行时拦截开启（人工参考字段不进入 prompt）",
        "is_test_output": True,
        "semantic_disclaimer": "结构校验通过≠多跳语义结论；逐题语义验证留 S3",
        "deliver_to": "S3（data/s3_handover 后续打包；本目录为原始运行产物）",
    }
    write_case(OUT, records, summary)
    with open(OUT / "provider_calls_sanitized.jsonl", "w", encoding="utf-8") as f:
        for c in call_log:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    print(f"\nOUT: {OUT}\naccepted={len(records)}/3  http={http_used}/3")
    print("outcomes:", json.dumps([{k: v for k, v in o.items() if k in ('seed','case_id','outcome','elapsed_s')} for o in outcomes], ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
