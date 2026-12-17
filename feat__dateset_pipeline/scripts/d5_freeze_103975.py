# -*- coding: utf-8 -*-
"""103975：QA-D5 冻结清单（零模型调用）——逐项授权依据 + 指纹 + 预算。

冻结=登记待新批授权执行的任务规格（prompt/快照指纹、est、预算、逐项授权依据）；
实际生成使用新批授权（本条仅离线准备）。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
OUT = Path.home() / "maifast/private_corpora/d5_prep_103975"

plan = json.loads((OUT / "plan_d5_gen_103975.json").read_text(encoding="utf-8"))
rep = json.loads((OUT / "prep_report_103975.json").read_text(encoding="utf-8"))
by_task = {t["task_id"]: t for t in plan["tasks"]}
report_by_task = {t["task_id"]: t for t in rep["tasks"]}

tasks = []
for tid, t in sorted(by_task.items()):
    r = report_by_task[tid]
    tasks.append({
        "task_id": tid, "run_id": t["run_id"], "doc_id": t["doc_id"],
        "title": r["title"], "domain": r["domain"], "license": r["license"],
        "authorization_basis": [
            "材料层-来源许可：" + r["license"] + "（registry 逐篇登记；source_url 可溯）",
            "材料层-模型处理授权：99836 明确授权 PUBLIC 池文档的模型处理"
            "（gen_run/corrections_99847/02_授权核查.json 可溯；QA-D2 99836 批同源材料已执行）",
            "调用层：新批授权（本条 103975 仅离线准备，零调用）",
        ],
        "facets": r["facets"], "fact_count": r["fact_count"],
        "context_chunks": r["context_chunks"],
        "prompt_sha256": t["prompt_sha256"],
        "context_snapshot_sha256": t["context_snapshot_sha256"],
        "prompt_chars": t["prompt_chars"],
        "est_input_tokens": t["est_input_tokens"],
        "max_output_tokens": t["max_output_tokens"],
        "margin_tokens": t["margin_tokens"],
        "projected_tokens": t["projected_tokens"],
    })

manifest = {
    "schema_version": "qad5-103975-frozen/1",
    "demand": 103975,
    "frozen_at": datetime.now(timezone.utc).isoformat(),
    "batch_id": "D5R103975",
    "template": {"id": plan["template_version"],
                 "note": plan["template_note"]},
    "model_and_protection": {
        "model_proposed": plan["model_proposed"],
        "protections": "run_d5_gen 门控链（沿用）：①参考事实 span 逐字命中快照；"
                       "②est_verify 冻结值与实际渲染精确匹配；③预算累计+前瞻（est+输出上限+5% 余量）"
                       "触顶即停；④逐任务单次调用；⑤模型身份守卫（MISMATCH/UNCONFIRMED 持久化暂停）；"
                       "⑥pause_state 未清除前拒绝再次执行",
        "sampling_params": "temperature=0.2（D5 入口常量，98141 对账）/ seed=crc32(task_id)"
                           "（确定性）/ reasoning low / max_tokens 8192 / SDK 重试 0",
    },
    "ready": len(tasks),
    "budget_recomputed": {
        "chars_per_token": plan["chars_per_token"],
        "formula": plan["est_formula"],
        "totals": plan["totals"],
        "execution_cap_suggestion": f"Σprojected={plan['totals']['projected_total']}；"
                                     f"沿用前瞻门 >= 拦截口径时执行硬上限建议 "
                                     f"{plan['totals']['projected_total'] + 1}",
    },
    "numbering": rep["numbering"],
    "s3_lesson_checks": rep["checks"],
    "d6_d7": "D6 标注回流与 D7 派生接入照常推进——本准备不改动其流程与材料",
    "tasks": tasks,
    "model_calls": 0,
}
(OUT / "frozen_manifest_103975.json").write_text(
    json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
print(f"冻结 {len(tasks)} 题 | Σest={plan['totals']['est_input_tokens_total']:,} "
      f"| Σprojected={plan['totals']['projected_total']:,}")
print("冻结清单:", OUT / "frozen_manifest_103975.json")
