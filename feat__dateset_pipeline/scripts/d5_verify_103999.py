# -*- coding: utf-8 -*-
"""103999：批级核验 + 全量四要素内检（零模型调用）。

① 产物核验：43 run/43 候选、题号段连续、身份与请求参数留痕、用量合计、指纹自检；
② 批级四要素内检（首题门同一检查器对全部候选执行）：维度覆盖/主体/条件例外/原文支持；
③ 语义质量不判定——交 S3（候选保持 model_draft_pending_verification / left_to_S3）。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))
PREP = Path.home() / "maifast/private_corpora/d5_prep_103975"
RUNS = PREP / "runs_103999"

from openkb_eval.datasets.builder.s2_generate.qad5_gen import (  # noqa: E402
    D5GenTaskSpec,
    snapshot_text,
)

EXC_KEYS = ("除外", "不适用", "但是", "无需", "免于", "不受", "另有规定", "优先", "例外")
DIM_KEYS = {
    "职责": ["负责", "职责", "主管", "监督管理", "组织实施", "统筹"],
    # 「须」匹配「必须」（103999 内检修正：0043 类技术文档以「必须」表达条件）
    "条件": ["应当", "须", "条件", "要求", "不得", "资格", "适用范围", "取值"],
    "流程": ["申请", "申报", "程序", "报送", "审核", "审批", "材料", "期限", "办理", "提交", "受理"],
    # 「例外」本体入锚（103999 内检修正：0053/0066 题面与答案逐字含「例外」，原词表
    # 仅法规例外语形——技术文档例外以「例外/不是…而是/允许」表达，非漏答）
    "例外": list(EXC_KEYS),
    "对比": ["分别", "区别", "相比", "两类", "三种", "分档", "新增", "各自", "不同", "差异", "升级"],
}


def four_element_check(rec: dict, spec: D5GenTaskSpec, facets: list[str], title: str) -> list[str]:
    case = rec["case"]
    md = case["metadata"]
    q, gold, kfs = case["question"], case["gold_answer"], case["key_facts"]
    ev = [e["evidence_span"] for e in md["key_fact_evidence"]]
    snap = snapshot_text(spec)
    body = q + "\n" + gold + "\n" + "\n".join(kfs)
    issues = []
    for i, s in enumerate(ev):
        if s not in snap:
            issues.append(f"①原文支持：key_fact[{i}] span 不在快照")
    for facet in facets:
        if not any(k in body for k in DIM_KEYS.get(facet, [facet])):
            issues.append(f"②维度：「{facet}」无判别词")
    subjects = {f["group"] for f in spec.reference_facts}
    topic = re.sub(r"[《》\s]", "", title)[:10]
    if not any(s in q or s in body for s in subjects) and topic not in re.sub(r"[《》\s]", "", q):
        issues.append("③主体：题面未出现任务主体")
    if "例外" in facets and not any(k in body for k in EXC_KEYS):
        issues.append("④条件例外：intent 含「例外」但无例外锚")
    return issues


def main() -> int:
    specs = {}
    for l in (PREP / "specs_d5_103975.jsonl").read_text(encoding="utf-8").splitlines():
        if l.strip():
            d = json.loads(l)
            specs[d["task_id"]] = D5GenTaskSpec(**{**d, "est_input_tokens": d.get("est_input_tokens") or 0})
    rep = json.loads((PREP / "prep_report_103975.json").read_text(encoding="utf-8"))
    rep_by_task = {t["task_id"]: t for t in rep["tasks"]}

    run_dirs = sorted(RUNS.glob("run-d5-103975-*"))
    ids, rows, usage_sum, identity_bad, digest_bad = [], [], 0, [], []
    gate_fail = []
    for rd in run_dirs:
        cands = [json.loads(l) for l in (rd / "candidates.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        summ = json.loads((rd / "summary.json").read_text(encoding="utf-8"))
        pcs = [json.loads(l) for l in (rd / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        for r in cands:
            cid = r["case"]["case_id"]
            ids.append(cid)
            tid = r["trace"]["sample_id"]
            rows.append({"case_id": cid, "task_id": tid, "run": rd.name,
                         "question_head": r["case"]["question"][:56]})
            # ② 四要素内检
            issues = four_element_check(r, specs[tid], rep_by_task[tid]["facets"],
                                        rep_by_task[tid]["title"])
            if issues:
                gate_fail.append({"case_id": cid, "task_id": tid, "issues": issues})
        # 身份/参数/指纹/用量
        for p in pcs:
            usage_sum += int((p.get("usage") or {}).get("total_tokens") or 0)
            rp = p.get("request_params") or {}
            if not (str(p.get("model_configured")) == "GLM-5.3"
                    and rp.get("seed") == 20261029 and rp.get("temperature") == 0.2
                    and rp.get("max_tokens") == 8192 and rp.get("reasoning_effort") == "low"):
                identity_bad.append((rd.name, p.get("model_configured"), rp))
            mr = str(p.get("model_reported") or "").strip().lower()
            if mr != "glm-5.3":
                identity_bad.append((rd.name, "model_reported=" + mr))
        dg = (summ.get("delivery_digests") or {}).get("candidates.jsonl")
        actual = hashlib.sha256((rd / "candidates.jsonl").read_bytes()).hexdigest()
        if dg != actual:
            digest_bad.append(rd.name)

    nums = sorted(int(x.split("-")[1]) for x in ids)
    print(f"run 目录: {len(run_dirs)} | 候选: {len(ids)} | 题号段: QAD5-{nums[0]:04d}..QAD1-{nums[-1]:04d}"
          if nums else "无候选")
    print(f"连续无缺号: {nums == list(range(nums[0], nums[-1] + 1))}")
    print(f"身份/参数留痕异常: {len(identity_bad)} | 指纹自检异常: {len(digest_bad)}")
    print(f"用量合计(total_tokens): {usage_sum:,}")
    print(f"四要素内检未过: {len(gate_fail)}")
    for g in gate_fail[:8]:
        print("  ✗", g["case_id"], g["task_id"], g["issues"][:3])
    # 状态标注核验（诊断待审）
    marks = {r.get("case", {}).get("metadata", {}).get("gold_answer_status") for r in rows[:0]}
    st = set()
    for rd in run_dirs:
        for l in (rd / "candidates.jsonl").read_text(encoding="utf-8").splitlines():
            if l.strip():
                c = json.loads(l)["case"]
                st.add((c["metadata"].get("gold_answer_status"), c["metadata"].get("semantic_check"),
                        c.get("is_test_output")))
    print("诊断状态标注:", st)
    (PREP / "verify_103999.json").write_text(json.dumps({
        "runs": len(run_dirs), "candidates": len(ids),
        "case_ids": sorted(ids), "contiguous": nums == list(range(nums[0], nums[-1] + 1)),
        "usage_total_tokens": usage_sum, "identity_bad": identity_bad[:6],
        "digest_bad": digest_bad, "four_element_failures": gate_fail,
    }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    ok = (len(ids) == 43
          and nums == list(range(24, 24 + 43))
          and not identity_bad and not digest_bad and not gate_fail)
    print("总体:", "通过" if ok else "存在未过项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
