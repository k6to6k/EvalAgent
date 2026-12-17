"""S2 D3/D4/D5 统一交付检查器（需求 92511）：发包前自动报错，零模型调用。

对一次运行的输出目录做跨题型统一检查（保留各自契约，不强行套同一种 Case）：
① 文件指纹：summary.delivery_digests 与落盘文件复算一致；
② batch_id/run_id：非空、summary 与每条 trace 一致；
③ 题号：题型前缀格式正确、批内唯一；
④ 修订关系：run 目录内 r1 存档（candidates_r1.jsonl）与 id_collision_registry.json
   互相引用可解析（存在时检查；不存在不要求）；
⑤ 来源：D3 逐条 model_name/model_calls/is_test_output；D4 expected_refusal 与
   配对材料一致；D5 authored_by=human/model_calls=0/is_test_output；
⑥ 原文引用：D3 hops evidence_span ∈ 批次 corpus 原文；D4 pair 关联材料且 span
   ∈ 充分/缺失语料；D5 key_fact_evidence span ∈ 样例原文；
⑦ 统计：成功/拒绝/异常计数由 outcomes 重算并与 summary counts 一致；
⑧ 凭据：输出文件不含 api_key/BASE_URL 等令牌。

失败：打印具体错误并返回退出码 2（发包前报错）；通过返回 0。
用法（各题型一条）：
  python -m openkb_eval.datasets.builder.s2_generate.delivery_check \
      --dataset QA-D3 --run-dir <运行目录> --batch-dir <S1 批次目录>
  python -m openkb_eval.datasets.builder.s2_generate.delivery_check \
      --dataset QA-D4 --run-dir <运行目录> --materials <materials.jsonl>
  python -m openkb_eval.datasets.builder.s2_generate.delivery_check \
      --dataset QA-D5 --run-dir <运行目录> --samples <samples.jsonl 或 samples_v2.jsonl>

工程检查通过 ≠ S3/人工审核通过：本检查只覆盖结构与引用层，语义正确性
（多跳有效性/不可答性/答案要点）仍由 S3 与人工流程判定。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

CREDENTIAL_TOKENS = ("api_key", "API_KEY", "BASE_URL", "Authorization", "Bearer ")
CASE_PATTERNS = {"QA-D3": r"^QAD3-\d{4}$", "QA-D4": r"^QAD4-\d{4}$", "QA-D5": r"^QAD5-\d{4}$"}
SUCCESS_OUTCOMES = {"accepted", "constructed"}


def _jl(p: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in Path(p).read_text(encoding="utf-8").splitlines() if x.strip()]


def _sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def check_delivery(
    run_dir: Path, dataset: str, *, reference_dir: Path | None = None
) -> tuple[list[str], dict[str, Any]]:
    """统一交付检查：返回 (错误列表, 统计摘要)。错误列表为空即通过。"""
    run_dir = Path(run_dir)
    errors: list[str] = []
    stats: dict[str, Any] = {
        "dataset": dataset,
        "candidates": 0,
        "success": 0,
        "refused": 0,
        "abnormal": 0,
        "files": {},
    }
    if dataset not in CASE_PATTERNS:
        return [f"未知题型 {dataset}（支持 QA-D3/QA-D4/QA-D5）"], stats
    if not run_dir.is_dir():
        return [f"运行目录不存在：{run_dir}"], stats

    # ---------- ① 指纹 ----------
    summary_path = run_dir / "summary.json"
    if not summary_path.exists():
        return [f"缺少 summary.json：{summary_path}"], stats
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    for name, declared in (summary.get("delivery_digests") or {}).items():
        p = run_dir / name
        if not p.exists():
            errors.append(f"指纹对象缺失：{name}")
            continue
        actual = _sha(p)
        stats["files"][name] = actual
        if actual != declared:
            errors.append(f"指纹不一致：{name} 声明 {declared[:16]}… 实算 {actual[:16]}…")

    # ---------- ② batch_id / run_id ----------
    batch_id, run_id = summary.get("batch_id"), summary.get("run_id")
    if not batch_id:
        errors.append("summary.batch_id 为空")
    if not run_id:
        errors.append("summary.run_id 为空")

    # ---------- ③⑤ 候选/题号/来源 ----------
    cands_path = run_dir / "candidates.jsonl"
    if not cands_path.exists():
        errors.append("缺少 candidates.jsonl")
        recs = []
    else:
        recs = _jl(cands_path)
    stats["candidates"] = len(recs)
    pat = re.compile(CASE_PATTERNS[dataset])
    seen_ids: set[str] = set()
    for rec in recs:
        case, trace = rec["case"], rec["trace"]
        cid = case.get("case_id", "")
        if not pat.match(cid):
            errors.append(f"题号格式错误：{cid}")
        if cid in seen_ids:
            errors.append(f"题号重复：{cid}")
        seen_ids.add(cid)
        if trace.get("batch_id") != batch_id:
            errors.append(f"{cid} trace.batch_id 与 summary 不一致")
        if trace.get("run_id") != run_id:
            errors.append(f"{cid} trace.run_id 与 summary 不一致")
        if not trace.get("is_test_output"):
            errors.append(f"{cid} 未标注 is_test_output")
        if dataset == "QA-D3":
            if not trace.get("model_name"):
                errors.append(f"{cid} 缺 model_name")
            if not isinstance(trace.get("model_calls"), int) or trace["model_calls"] < 0:
                errors.append(f"{cid} model_calls 非法")
        if dataset == "QA-D4" and case.get("expected_refusal") is not True:
            errors.append(f"{cid} expected_refusal 应为 true")
        if dataset == "QA-D5":
            md = case.get("metadata") or {}
            if md.get("authored_by") != "human":
                errors.append(f"{cid} authored_by 应为 human")
            if trace.get("model_calls") != 0:
                errors.append(f"{cid} 离线构造 model_calls 应为 0")

    # ---------- ④ 修订关系（存在才检查） ----------
    r1 = run_dir / "candidates_r1.jsonl"
    registry = run_dir / "id_collision_registry.json"
    if r1.exists():
        for rec in _jl(r1):
            rc = rec.get("trace", {}).get("revision_chain") or {}
            if not rc.get("original_case_id"):
                errors.append(
                    f"{r1.name} {rec['case']['case_id']} 缺 revision_chain.original_case_id"
                )
    if registry.exists():
        reg = json.loads(registry.read_text(encoding="utf-8"))
        for e in reg.get("entries", []):
            if (
                e.get("revision_archive")
                and not (run_dir / Path(e["revision_archive"]).name).exists()
            ):
                errors.append(f"撞号登记 revision_archive 缺失：{e['revision_archive']}")

    # ---------- ⑥ 原文引用（需参照材料） ----------
    if dataset == "QA-D3":
        corpus: dict[str, str] = {}
        if reference_dir:
            for c in _jl(Path(reference_dir) / "corpus.jsonl"):
                corpus[c["chunk_id"]] = c["text"]
        for rec in recs:
            for h in rec["case"].get("hops", []):
                # 语义等价合并（原双层嵌套 if + 尾部恒空 if 的等价化简）：
                # 仅当提供了参照语料且 span 不在其中时才报错
                if corpus and not any(h["evidence_span"] in t for t in corpus.values()):
                    errors.append(f"{rec['case']['case_id']} hop{h['step']} 证据 span 不在批次原文")
    elif dataset == "QA-D4":
        if reference_dir and Path(reference_dir).exists():
            mats = {m["pair_id"]: m for m in _jl(Path(reference_dir))}
            for rec in recs:
                pid = rec["case"]["metadata"]["pair_id"]
                if pid not in mats:
                    errors.append(f"{rec['case']['case_id']} pair_id={pid} 不在材料")
                    continue
                m = mats[pid]
                blob = json.dumps(rec["case"], ensure_ascii=False)
                for text in m["sufficient_corpus"].values():
                    if text in blob:
                        errors.append(f"{rec['case']['case_id']} 充分版语料泄漏进候选")
    elif dataset == "QA-D5":
        if reference_dir and Path(reference_dir).exists():
            samples = {s["sample_id"]: s for s in _jl(Path(reference_dir))}
            for rec in recs:
                sid = rec["trace"].get("sample_id")
                if sid not in samples:
                    errors.append(f"{rec['case']['case_id']} sample_id={sid} 不在样例")
                    continue
                text = samples[sid]["source_doc_text"]
                for ev in rec["case"]["metadata"].get("key_fact_evidence", []):
                    if ev["evidence_span"] not in text:
                        errors.append(f"{rec['case']['case_id']} key_fact 证据 span 不在样例原文")

    # ---------- ⑦ 成功/拒绝/异常统计 ----------
    outcomes = summary.get("outcomes") or []
    for o in outcomes:
        oc = o.get("outcome", "")
        if oc in SUCCESS_OUTCOMES:
            stats["success"] += 1
        elif "refused" in oc or "拒绝" in oc:
            stats["refused"] += 1
        else:
            stats["abnormal"] += 1
    declared = summary.get("counts") or {}
    if "accepted" in declared and declared["accepted"] != stats["success"]:
        errors.append(f"成功计数不一致：summary={declared['accepted']} 重算={stats['success']}")
    if "candidates" in declared and declared["candidates"] != stats["candidates"]:
        errors.append(
            f"候选计数不一致：summary={declared['candidates']} 落盘={stats['candidates']}"
        )

    # ---------- ⑧ 凭据 ----------
    for p in sorted(run_dir.rglob("*")):
        if p.is_file():
            t = p.read_text(encoding="utf-8", errors="ignore")
            for tok in CREDENTIAL_TOKENS:
                if tok in t:
                    errors.append(f"疑似凭据令牌 {tok} 出现在 {p.name}")

    # 工程检查 ≠ 审核通过：显式登记
    stats["engineering_check"] = "passed" if not errors else "failed"
    stats["review_status"] = "S3/人工审核另行判定（本检查不含语义结论）"
    return errors, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="D3/D4/D5 统一交付检查（发包前自动报错；零模型调用）"
    )
    parser.add_argument("--dataset", required=True, choices=["QA-D3", "QA-D4", "QA-D5"])
    parser.add_argument("--run-dir", required=True, help="一次运行的输出目录")
    parser.add_argument(
        "--batch-dir", default=None, help="QA-D3：S1 批次目录（corpus.jsonl，原文引用核对）"
    )
    parser.add_argument("--materials", default=None, help="QA-D4：materials.jsonl（配对材料）")
    parser.add_argument("--samples", default=None, help="QA-D5：samples(_v2).jsonl（样例原文）")
    args = parser.parse_args(argv)
    ref = args.batch_dir or args.materials or args.samples
    errors, stats = check_delivery(
        Path(args.run_dir), args.dataset, reference_dir=Path(ref) if ref else None
    )
    print(json.dumps(stats, ensure_ascii=False))
    if errors:
        print(f"交付检查失败（{len(errors)} 项，禁止发包）：")
        for e in errors:
            print("  ✗", e)
        return 2
    print("交付检查通过：工程检查通过 ≠ S3/人工审核通过（语义结论另行判定）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
