# -*- coding: utf-8 -*-
"""103964：备用任务清单离线准备（7 项；零模型调用，不执行生成）。

来源=103948 冻结草稿 9 项非 ready 中可通过补证据/核清范围解决者 + 换证：
- B1/B2：DEDUP 核清（重叠来自产品名泛词，问点独立）；
- B3：kp 收窄（保全表月交列头受原件丢字段影响——收窄为年交版单版本）；
- B4/B5：数字行补表头 chunk（表头+数字行联合证据，表格可解释）；
- B6：表格可解释性门补表头（c20 含表头行）；
- B7：c125 丢字段区换证（同 doc FAQ Q23/Q27 完整表述所在 c150）。

每项：F1-F7 预检（target 单元视图）→ 真实渲染 est（_render_prompt_for_est）
→ 备用清单与预算（仅登记，限新批授权范围；执行方案=累计净新增 28 道即停，
备用仅替补，不扩大净新增目标）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

P = "insurance-"
TASKS = [
    {"backup_no": 1, "origin": "103948 draft#3（DEDUP 核清）",
     "keep": [f"{P}b8c1b8c5c55a6ac9f19536df#c155"],
     "kp": "平安人生中高端医疗保险(互联网专属)免健告版的保障区域与电子保单查询渠道", "angle": "服务渠道",
     "resolve": "核清范围：与 QAD1-0146/0145/0157/0186 的重叠均为产品全名泛词（12 个 4-gram 来自产品名），问点（保障区域/保单查询渠道）彼此独立"},
    {"backup_no": 2, "origin": "103948 draft#22（DEDUP 核清）",
     "keep": [f"{P}9de34aa3065cd14faab6975c#c99"],
     "kp": "全民星中端医疗2026版相对2025版的升级要点", "angle": "对比",
     "resolve": "核清范围：与 QAD1-0138 重叠 4 个 4-gram 为产品名泛词；升级要点（2026 vs 2025 对比表）与计划对比题问点独立"},
    {"backup_no": 3, "origin": "103948 draft#31（kp 收窄）",
     "keep": [f"{P}bc1324fe8d888b820ab93074#c144"],
     "kp": "尊享e生·重疾险年交版支持的保全服务项目", "angle": "清单",
     "resolve": "核清范围：保全表列头受原件'月交'丢字段影响——kp 收窄为年交版单版本（原双版本比较题证据不完整）"},
    {"backup_no": 4, "origin": "103948 draft#12（补表头）",
     "keep": [f"{P}b8c1b8c5c55a6ac9f19536df#c163", f"{P}b8c1b8c5c55a6ac9f19536df#c165"],
     "kp": "平安人生中高端医疗保险(互联网专属)免健告版高龄段（66-100岁）有社保与无社保的年缴保费", "angle": "数字",
     "resolve": "补证据：c165 为费率数字行（缺列头语义）——联合 c163（| 年龄 | 有社保 | 无社保 | 年缴保费表头）构成可解释证据"},
    {"backup_no": 5, "origin": "103948 draft#32（补表头）",
     "keep": [f"{P}e1d902b5d0cd43561ed6cf61#c34", f"{P}e1d902b5d0cd43561ed6cf61#c37"],
     "kp": "2024精选个人非京津版住院+门诊0免赔计划50-59岁段的各保障选项费率", "angle": "数字",
     "resolve": "补证据：c37 为费率数字行——联合 c34（年龄范围/大中华增强/国际增强列头）构成可解释证据"},
    {"backup_no": 6, "origin": "103948 draft#2 不可解决（表格门）→ 池内新选替补",
     "keep": [f"{P}fb48326c4ae91f76f321fc39#c72"],
     "kp": "MSH大地欣享人生2026版各计划的退保手续费差异与现金价值计算", "angle": "退保",
     "resolve": "原 draft#2（e1d9#c21 免赔额表）补表头仍被 94865-③ 表格可解释性门拒绝——"
                "语料为压缩单行形态，表格头行无法与数据行构成可判定表头单元，登记为不可通过"
                "补证据解决；改为池内新选独立知识点（欣享人生退保规则：犹豫期10天/现金价值公式/"
                "计划A 35% 计划B/C 25% 手续费/退保重投）"},
    {"backup_no": 7, "origin": "103948 draft#6（换证据）",
     "keep": [f"{P}bc1324fe8d888b820ab93074#c150"],
     "kp": "尊享e生·重疾险月交与年交交费方式的关系及选择考量", "angle": "交费",
     "resolve": "换证据：c125 条款区受原件'月交'丢字段影响（F7 拦截）——改用同 doc FAQ 区 c150（Q23/Q27：月交≈年交÷11、年化成本略高、宽限期30天、月交可转年交年交不可转月交）完整表述"},
]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="103964 备用清单准备（7 项，仅登记）")
    ap.add_argument("--batch", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("backup_draft_103964.json"))
    args = ap.parse_args(argv)
    batch = args.batch

    from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index,
    )
    from openkb_eval.datasets.builder.s2_generate.pack_runner import (
        TaskSpec,
        _make_context,
        _render_prompt_for_est,
    )
    from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import (
        precheck_task_spec,
    )

    plan = json.loads((batch / "est_plan_103493.json").read_text(encoding="utf-8"))["tasks"]
    budget_config, missing, _ = load_budget_config()
    if budget_config is not None and not missing:
        cpt = float(budget_config.chars_per_token)
        ratio = float(budget_config.margin_ratio)
        rmt = int(budget_config.request_max_tokens)
        basis = f"est=ceil(prompt_chars/{cpt}); margin=ceil(est×{ratio}); total=est+{rmt}+margin"
    else:
        cpts = sorted(t["prompt_chars"] / t["est_input_tokens"] for t in plan)
        ratios = sorted(t["margin_tokens"] / t["est_input_tokens"] for t in plan)
        cpt, ratio, rmt = cpts[len(cpts) // 2], ratios[len(ratios) // 2], 8192
        basis = f"est=ceil(prompt_chars/{cpt:.4f}[est_plan 反推中位]); margin=ceil(est×{ratio:.4f}); total=est+{rmt}+margin"

    # 组→seed 映射与 corpus 文本
    group_of_chunk: dict[str, str] = {}
    corpus_text: dict[str, str] = {}
    seed_of_group: dict[str, str] = {}
    for g in sorted(batch.glob("input_g*")):
        for line in (g / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                s = json.loads(line)
                seed_of_group.setdefault(g.name, s["seed_id"])
        for line in (g / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = json.loads(line)
                corpus_text[c["chunk_id"]] = c.get("text", "")
                group_of_chunk.setdefault(c["chunk_id"], g.name)

    rows, est_sum, budget_sum = [], 0, 0
    for t in TASKS:
        group = group_of_chunk[t["keep"][0]]
        spec = TaskSpec(
            task_id=f"B{t['backup_no']:03d}", batch_dir=batch / group,
            seed_id=seed_of_group[group], run_id=f"run-backup-{t['backup_no']:03d}",
            keep_chunks=t["keep"], restriction_chunks=[], contextual_chunks=[],
            knowledge_point=t["kp"], angle=t["angle"], manual=True,
            manual_reason="103964 备用任务（限新批授权范围；累计净新增 28 道即停，仅替补不扩目标）",
        )
        try:
            ctx = _make_context(spec)
            idx = build_evidence_unit_index(ctx)
            unit_ids = sorted({u.unit_id for i in idx.values() for u in i.units})
            spec.target_unit_ids = unit_ids
            tgt_text = "\n".join(u.text for i in idx.values() for u in i.units)
            prompt = _render_prompt_for_est(spec)
            pre = precheck_task_spec(
                task_id=spec.task_id, knowledge_point=t["kp"], angle=t["angle"],
                keep_chunks=t["keep"], restriction_chunks=[], contextual_chunks=[],
                target_unit_ids=unit_ids, chunk_text=corpus_text.get,
                target_view_text=tgt_text,
            )
            est = math.ceil(len(prompt) / cpt)
            margin = max(1, math.ceil(est * ratio))
            total = est + rmt + margin
            ok = pre.ok
            if ok:
                est_sum += est
                budget_sum += total
            rows.append({
                "backup_no": t["backup_no"], "origin": t["origin"], "resolve": t["resolve"],
                "keep_chunks": t["keep"], "kp": t["kp"], "angle": t["angle"],
                "prompt_chars": len(prompt), "est_input_tokens": est,
                "margin_tokens": margin, "budget_total": total,
                "target_unit_count": len(unit_ids),
                "precheck": {"disposition": pre.disposition, "findings": pre.findings},
                "status": "BACKUP_READY" if ok else "PRECHECK_RETURNED",
            })
        except Exception as exc:  # noqa: BLE001
            rows.append({"backup_no": t["backup_no"], "origin": t["origin"],
                         "keep_chunks": t["keep"], "kp": t["kp"],
                         "status": "BUILD_FAILED", "detail": str(exc)[:160]})

    ready = [r for r in rows if r.get("status") == "BACKUP_READY"]
    out = {
        "schema_version": "qad1-103964-backup-draft/1",
        "demand": 103964,
        "budget_basis": basis,
        "main_list": {"ready": 28, "budget_total_sum": 257905,
                      "source": "103948 frozen_draft（主清单不变）"},
        "backup": {
            "ready": len(ready), "est_input_tokens_total": est_sum,
            "budget_total_sum": budget_sum,
            "policy": "备用任务限新批授权范围，仅作主清单 28 项执行失败/退回时的替补；"
                      "执行方案=累计净新增 28 道即停，备用不扩大净新增目标",
        },
        "tasks": rows, "model_calls": 0,
    }
    args.out.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8", newline="\n")
    print(f"backup ready {len(ready)}/{len(rows)} | Σbudget={budget_sum}")
    return 0 if len(ready) >= 7 else 2


if __name__ == "__main__":
    raise SystemExit(main())
