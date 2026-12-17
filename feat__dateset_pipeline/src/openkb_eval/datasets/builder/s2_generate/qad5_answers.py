"""QA-D5 回答输入离线适配（需求 92541-②）：零模型调用，不新增评分器。

**契约复用（不发明生产接口）**：query 探针契约取自《OpenKB-Eval 适配器协议规范》
§3.1（v1.3）——`adapter.query(question, timeout_ms, trace) -> QueryResult`：
answer / citations[{doc_id,span,score}] / latency_ms / tokens_in / tokens_out /
refusal / refusal_reason / detection_signals / trace_info；语义约束 1：拒答是
正常结果而非错误。本模块只做**离线读取适配**：把按该契约记录的 QueryResult
转储（JSONL，每行一题）与 D5 候选对齐，输出可追溯诊断输入；不发起任何探针
调用、不实现任何评分。

**记录行契约（本适配的输入，字段名与 QueryResult 一致）**：
{"case_id": "QAD5-0001", "question_used": str, "answer": str,
 "citations": [...], "latency_ms": int, "tokens_in": int, "tokens_out": int,
 "refusal": bool, "refusal_reason": str|null, "error_code": int|null,
 "captured_at": "ISO8601", "capture_source": "test-fixture"|"live-probe",
 "is_test_fixture": bool, "run_id": str}
error_code 非 null 表示探针调用本身失败（1001 超时等），answer 视为不可用。

**输出（diagnostic_inputs.jsonl）**：每行保留题号、运行身份、实际 answer、
检索上下文（citations→doc_id/span/score + 上下文快照可得性标记）、文档标识、
调用状态（refusal/error/tokens/latency）与夹具标注；faithfulness 依规范
§3.3「实际上下文快照缺失时标 N/A」——上下文快照由 citations/trace_info
承载，缺失时 faithfulness_applicable=false，**不伪造上下文**。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROBE_CONTRACT = {
    "spec": "OpenKB-Eval 适配器协议规范 §3.1（v1.3）query 探针",
    "signature": "adapter.query(question, *, timeout_ms=30000, trace=False) -> QueryResult",
    "fields": [
        "answer",
        "citations",
        "latency_ms",
        "tokens_in",
        "tokens_out",
        "refusal",
        "refusal_reason",
        "detection_signals",
        "trace_info",
    ],
    "semantics": [
        "拒答是正常结果而非错误（refusal=true 仍为成功调用）",
        "citations 允许为空；refusal=false 且 citations 空时标注『无引用』降级统计",
        "tokens 允许估算值（capability 声明 tokens: estimated）",
    ],
}

REQUIRED_RECORD_FIELDS = ("case_id", "answer", "refusal", "is_test_fixture", "run_id")


def _jl(p: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in Path(p).read_text(encoding="utf-8").splitlines() if x.strip()]


def validate_records(records: list[dict[str, Any]]) -> list[str]:
    """记录行契约校验：字段名与 QueryResult 对齐；缺字段/夹具未标即报错（防伪装真实）。"""
    issues: list[str] = []
    for i, r in enumerate(records):
        for f in REQUIRED_RECORD_FIELDS:
            if f not in r:
                issues.append(f"记录[{i}]（case_id={r.get('case_id', '?')}）缺必填字段 {f}")
        if not isinstance(r.get("is_test_fixture"), bool):
            issues.append(f"记录[{i}] is_test_fixture 必须显式布尔——测试夹具不得伪装真实探针响应")
        if r.get("error_code") is None and not isinstance(r.get("refusal"), bool):
            issues.append(f"记录[{i}] 缺 refusal（QueryResult 必填）")
    return issues


def build_diagnostic_inputs(
    *,
    records: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    fixture_run_id: str,
) -> list[dict[str, Any]]:
    """QueryResult 记录 × D5 候选 → 可追溯诊断输入（不评分、不改候选）。"""
    by_cid = {rec["case"]["case_id"]: rec for rec in candidates}
    outputs: list[dict[str, Any]] = []
    for r in records:
        cid = r["case_id"]
        cand = by_cid.get(cid)
        if cand is None:
            raise ValueError(f"记录 {cid} 在 D5 候选中不存在（题号必须对齐候选清单）")
        citations = r.get("citations") or []
        context_snapshot_available = bool(citations) or bool(r.get("trace_info"))
        outputs.append(
            {
                "case_id": cid,
                "sample_id": cand["trace"].get("sample_id"),
                "candidate_batch_id": cand["trace"]["batch_id"],
                "candidate_run_id": cand["trace"]["run_id"],
                "answer_run_id": r["run_id"],
                "run_id_match": r["run_id"] == cand["trace"]["run_id"],
                "question_used": r.get("question_used") or cand["case"]["question"],
                "answer_actual": r.get("answer"),
                "call_status": {
                    "refusal": r.get("refusal", False),
                    "refusal_reason": r.get("refusal_reason"),
                    "error_code": r.get("error_code"),
                    "latency_ms": r.get("latency_ms"),
                    "tokens_in": r.get("tokens_in"),
                    "tokens_out": r.get("tokens_out"),
                },
                "retrieval_context": {
                    "citations": [
                        {"doc_id": c.get("doc_id"), "span": c.get("span"), "score": c.get("score")}
                        for c in citations
                    ],
                    "cited_doc_ids": sorted(
                        {c.get("doc_id") for c in citations if c.get("doc_id")}
                    ),
                    "context_snapshot_available": context_snapshot_available,
                    "no_citation_note": None
                    if (citations or r.get("refusal"))
                    else "refusal=false 且 citations 为空——按协议语义约束 3 计入『无引用』降级统计",
                },
                "faithfulness_applicable": bool(r.get("answer"))
                and r.get("error_code") is None
                and context_snapshot_available,
                "faithfulness_note": None
                if (
                    bool(r.get("answer"))
                    and r.get("error_code") is None
                    and context_snapshot_available
                )
                else (
                    "探针调用失败（error_code 非 null）→ answer 不可用"
                    if r.get("error_code") is not None
                    else "实际上下文快照缺失（无 citations/trace_info）→ faithfulness 按 §3.3 标 N/A，不伪造上下文"
                ),
                "is_test_fixture": r["is_test_fixture"],
                "capture_source": r.get("capture_source"),
                "fixture_run_id": fixture_run_id,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "pipeline_note": "离线读取适配（协议 §3.1 query 契约）；非真实系统回答、非评分器",
            }
        )
    return outputs


def run_qad5_answer_ingest(
    *,
    records_path: Path,
    candidates_path: Path,
    out_dir: Path,
) -> dict[str, Any]:
    out_dir = Path(out_dir)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(f"输出目录非空（避免覆盖）：{out_dir}")
    records = _jl(records_path)
    candidates = _jl(candidates_path)
    issues = validate_records(records)
    if issues:
        raise ValueError("探针响应记录契约校验未通过：" + " | ".join(issues)[:500])
    fixture_run_id = "fixture-" + hashlib.sha256(Path(records_path).read_bytes()).hexdigest()[:8]
    outputs = build_diagnostic_inputs(
        records=records, candidates=candidates, fixture_run_id=fixture_run_id
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    # 93035：显式 newline="\n" 写盘（Windows 默认 CRLF 翻译防护）+ 摘要按落盘字节复算
    with open(out_dir / "diagnostic_inputs.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for o in outputs:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    summary = {
        "pipeline": "qad5-answer-ingest/0.1.0",
        "probe_contract": PROBE_CONTRACT,
        "counts": {
            "records": len(records),
            "diagnostic_inputs": len(outputs),
            "fixtures": sum(1 for o in outputs if o["is_test_fixture"]),
            "faithfulness_applicable": sum(1 for o in outputs if o["faithfulness_applicable"]),
            "refusals": sum(1 for o in outputs if o["call_status"]["refusal"]),
            "probe_errors": sum(1 for o in outputs if o["call_status"]["error_code"] is not None),
        },
        "fixture_run_id": fixture_run_id,
        "all_test_fixtures": all(o["is_test_fixture"] for o in outputs) if outputs else True,
        "disclaimer": "本输出为诊断输入适配：夹具响应非真实系统回答；不含评分结论",
        "delivery_digests": {
            "diagnostic_inputs.jsonl": hashlib.sha256(
                (out_dir / "diagnostic_inputs.jsonl").read_bytes()
            ).hexdigest()
        },
        "model_calls": 0,
    }
    with open(out_dir / "summary.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="QA-D5 回答输入离线适配（协议 §3.1 query 契约记录→诊断输入；零调用、不评分）"
    )
    parser.add_argument(
        "--records", required=True, help="QueryResult 记录 JSONL（契约见模块 docstring）"
    )
    parser.add_argument("--candidates", required=True, help="D5 候选 candidates.jsonl")
    parser.add_argument("--out-dir", required=True, help="独立输出目录（非空即拒绝）")
    args = parser.parse_args(argv)
    try:
        s = run_qad5_answer_ingest(
            records_path=Path(args.records),
            candidates_path=Path(args.candidates),
            out_dir=Path(args.out_dir),
        )
    except ValueError as exc:
        print(f"拒绝运行：{exc}")
        return 2
    print(
        f"完成：records={s['counts']['records']} 输出={s['counts']['diagnostic_inputs']} "
        f"faithfulness 可评={s['counts']['faithfulness_applicable']} "
        f"夹具={s['counts']['fixtures']} 模型调用=0"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
