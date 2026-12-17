"""QA-D3 批量生成入口（需求 91819-②）：复用现有组件的正式 CLI。

复用：S1BatchReader（输入契约读取）、load_budget_config（预算）、
OpenAICompatProvider（模型，max_retries 显式 0）、build_dedup_registry +
check_cross_run_duplicate（跨运行精确去重）、build_qad3_allocator（QAD3
编号，max+1 只递增）、read_report_batch_id（batch_id 权威）、new_run_id、
run_qad3_generation（单条生成与失败留痕）。

成功与失败均自动落盘：candidates.jsonl（成功）、provider_calls_sanitized.jsonl
（逐次完整调用报告，含失败原始响应；不含凭据）、summary.json（含
candidates.jsonl 的 sha256 交付指纹）。交付后自检指纹（verify 函数复算）。
不自动重试、不猜补 JSON、不修改模型答案。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config
from openkb_eval.datasets.builder.s2_generate.generate import (
    build_dedup_registry,
    new_run_id,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader
from openkb_eval.datasets.builder.s2_generate.qad3 import (
    QAD3_GEN_TEMPLATE_ID,
    QAD3_GEN_TEMPLATE_VERSION,
    build_qad3_allocator,
    run_qad3_generation,
)
from openkb_eval.datasets.builder.s2_generate.trial import read_report_batch_id

QAD3_BATCH_PIPELINE_VERSION = "s2-qad3-batch/0.1.0"
DATA_ROOT_ENV = "OPENKB_QAD3_DATA_ROOT"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def verify_delivery_digest(output_dir: Path) -> dict[str, Any]:
    """交付指纹自检：复算 candidates.jsonl 的 sha256 并与 summary 比对。"""
    summary = json.loads((output_dir / "summary.json").read_text(encoding="utf-8"))
    declared = summary.get("delivery_digests", {}).get("candidates.jsonl")
    actual = _sha256_file(output_dir / "candidates.jsonl")
    return {"declared": declared, "actual": actual, "match": declared == actual}


def run_batch(
    *,
    batch_dir: Path,
    output_dir: Path,
    provider: Any,
    model_name: str,
    budget_config: Any,
    request_cap: int = 3,
    dedup_scan_root: Path | None = None,
    max_seeds: int = 10,
    dataset_id: str = "QA-D3",
) -> dict[str, Any]:
    """D3 批量生成主流程（成功与失败全部落盘；不重试不补发）。

    99433：调用留痕含 prompt_sha256 指纹；单条生成出现模型身份异常
    （identity_mismatch / identity_unconfirmed）即暂停——剩余种子标记
    skipped_identity_pause、持久化 pause_state.json，不自动重试。
    """
    batch_dir, output_dir = Path(batch_dir), Path(output_dir)
    outcome_check = S1BatchReader(
        batch_dir=batch_dir, dataset_id=dataset_id, max_seeds=max_seeds, batch_id=batch_dir.name
    ).check()
    s = outcome_check.summary
    if s.error:
        raise ValueError(f"输入批次契约错误 {s.error} 条，拒绝运行")

    batch_id = read_report_batch_id(batch_dir)
    run_id = new_run_id()
    scan_root = Path(dedup_scan_root) if dedup_scan_root else batch_dir
    if not scan_root.is_dir():  # 91843-②：扫描根须存在，不静默降级
        raise ValueError(f"编号/去重扫描根不存在：{scan_root}")
    allocator = build_qad3_allocator(scan_root)
    dedup_registry = build_dedup_registry(scan_root) if dedup_scan_root else None

    output_dir.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc).isoformat()
    records, call_log, outcomes = [], [], []
    http_used = 0
    batch_seen: set[str] = set()

    for _seed_idx, sc in enumerate(outcome_check.selected):
        if http_used >= request_cap:
            outcomes.append(
                {"seed": sc.seed.seed_id, "outcome": "skipped_cap_reached", "provider_call": 0}
            )
            continue
        case_id = allocator.next_id()
        a, b = sc.chunks[0], sc.chunks[1] if len(sc.chunks) >= 2 else sc.chunks[0]
        t0 = time.time()
        case, outcome = run_qad3_generation(
            seed_id=sc.seed.seed_id,
            doc_a_id=a.doc_id,
            doc_a_text=a.text,
            doc_b_id=b.doc_id,
            doc_b_text=b.text,
            provider=provider,
            model_name=model_name,
            budget_config=budget_config,
            case_id=case_id,
            dedup_registry=dedup_registry,
            batch_seen=batch_seen,
        )
        elapsed = round(time.time() - t0, 3)
        http_used += outcome.get("provider_call", 0)
        outcomes.append(
            {"seed": sc.seed.seed_id, "case_id": case_id, **outcome, "elapsed_s": elapsed}
        )
        call_log.append(
            {
                "seed_id": sc.seed.seed_id,
                "case_id": case_id,
                "prompt_chars": outcome.get("prompt_chars"),
                "prompt_sha256": outcome.get("prompt_sha256"),
                "est_input_tokens": outcome.get("est_input_tokens"),
                "budget_total": outcome.get("budget_total"),
                "outcome": outcome["outcome"],
                "classification": outcome.get("classification"),
                "elapsed_s": elapsed,
                "sdk_retries": 0,
                "template_id": QAD3_GEN_TEMPLATE_ID,
                "template_version": QAD3_GEN_TEMPLATE_VERSION,
                "model": model_name,
                # 失败留痕：完整原始响应 + 分类明细（成功时模型输出已在 candidates）
                **(
                    {
                        "raw_response_full": outcome["raw_response_full"],
                        "provider_report": outcome["provider_report"],
                        **(
                            {"parse_error_position": outcome["parse_error_position"]}
                            if "parse_error_position" in outcome
                            else {}
                        ),
                        **(
                            {"fence_stripped": outcome["fence_stripped"]}
                            if outcome.get("fence_stripped")
                            else {}
                        ),
                    }
                    if not outcome["outcome"].startswith("accepted")
                    else {}
                ),
            }
        )
        # 99433：身份异常暂停（与 run_d5_gen / pack_runner-D1 同纪律）——
        # 不重试、不切模型；剩余种子统一标记 skipped_identity_pause 并持久化
        # pause_state.json（人工确认恢复依据后清除本文件方可继续）。
        if str(outcome.get("outcome", "")).startswith("identity_"):
            for _rest in outcome_check.selected[_seed_idx + 1 :]:
                outcomes.append(
                    {"seed": _rest.seed.seed_id, "outcome": "skipped_identity_pause", "provider_call": 0}
                )
            with open(output_dir / "pause_state.json", "w", encoding="utf-8", newline="\n") as f:
                json.dump(
                    {
                        "paused": True,
                        "reason": outcome.get("fail_reason"),
                        "seed": sc.seed.seed_id,
                        "case_id": case_id,
                        "model_configured": model_name,
                        "model_reported": (outcome.get("provider_report") or {}).get(
                            "model_reported"
                        ),
                        "resume_rule": "人工确认恢复依据（如网关侧路由结论）后清除本文件方可继续；不自动重试",
                        "paused_at": datetime.now(timezone.utc).isoformat(),
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
                f.write("\n")
            break
        if case is not None:
            records.append(
                {
                    "case": case.model_dump(mode="json"),
                    "trace": {
                        "case_id": case_id,
                        "dataset_id": dataset_id,
                        "batch_id": batch_id,
                        "run_id": run_id,
                        "seed_id": sc.seed.seed_id,
                        "build_method": "s2_llm_generate",
                        "dataset_source_mark": "SELF_GEN",
                        "chunk_ids": [a.chunk_id, b.chunk_id],
                        "doc_ids": [a.doc_id, b.doc_id],
                        "model_name": model_name,
                        "model_calls": 1,
                        "template_id": QAD3_GEN_TEMPLATE_ID,
                        "template_version": QAD3_GEN_TEMPLATE_VERSION,
                        "pipeline_version": QAD3_BATCH_PIPELINE_VERSION,
                        "generated_at": datetime.now(timezone.utc).isoformat(),
                        "is_test_output": True,
                        "semantic_check": "left_to_S3",
                        "attempts": [{"attempt_no": 1, "outcome": "accepted"}],
                    },
                }
            )

    # 落盘：candidates + 调用报告 + summary（含交付指纹）
    # 93035：显式 newline="\n"（Windows 文本模式默认 CRLF 翻译会改变落盘字节）；
    # 摘要自 _sha256_file 重读最终落盘字节复算（不以写入前字符串代替）。
    with open(output_dir / "candidates.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    with open(
        output_dir / "provider_calls_sanitized.jsonl", "w", encoding="utf-8", newline="\n"
    ) as f:
        for c in call_log:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    summary = {
        "pipeline_version": QAD3_BATCH_PIPELINE_VERSION,
        "batch_id": batch_id,
        "run_id": run_id,
        "started_at": started,
        "batch_dir": str(batch_dir),
        "model": model_name,
        "template": {"id": QAD3_GEN_TEMPLATE_ID, "version": QAD3_GEN_TEMPLATE_VERSION},
        "request_cap": request_cap,
        "http_requests_used": http_used,
        "sdk_retries": 0,
        "reader": {"applicable": s.applicable, "valid": s.valid, "errors": s.error},
        "outcomes": outcomes,
        "counts": {"accepted": len(records), "seeds": s.valid, "http_used": http_used},
        "delivery_digests": {
            "candidates.jsonl": _sha256_file(output_dir / "candidates.jsonl"),
            "provider_calls_sanitized.jsonl": _sha256_file(
                output_dir / "provider_calls_sanitized.jsonl"
            ),
        },
        "is_test_output": True,
        "semantic_disclaimer": "结构校验通过≠多跳语义结论；语义验证留 S3",
    }
    with open(output_dir / "summary.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
        f.write("\n")
    verify = verify_delivery_digest(output_dir)
    if not verify["match"]:  # 自检失败即异常上抛（写入损坏）
        raise RuntimeError(f"交付指纹自检失败：{verify}")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="QA-D3 批量生成（复用 S1 契约读取/预算/编号/去重/留痕；不重试不补发）"
    )
    parser.add_argument(
        "--batch-dir",
        required=True,
        help="S1 契约批次目录（corpus.jsonl+seed_queue.jsonl+s1_report.json）",
    )
    parser.add_argument("--output-dir", required=True, help="独立输出目录（勿指向历史运行目录）")
    parser.add_argument("--request-cap", type=int, default=3, help="真实 HTTP 请求上限（默认 3）")
    parser.add_argument("--max-seeds", type=int, default=10)
    parser.add_argument(
        "--dry-run", action="store_true", help="只做契约+配置预检，不调用模型、不建目录、不占题号"
    )
    parser.add_argument(
        "--data-root",
        default=None,
        help="编号/去重扫描根（真实运行必填：--data-root 或环境 OPENKB_QAD3_DATA_ROOT，缺省拒绝）",
    )
    parser.add_argument(
        "--confirm-intranet",
        action="store_true",
        help="确认端点为本地/内网部署（track=PRIVATE 硬约束），缺省拒绝运行",
    )
    parser.add_argument(
        "--confirm-synthetic-test",
        action="store_true",
        help="确认合成语料单独测试口径（track=PRIVATE，轨归属不变）；与 --confirm-intranet 互斥",
    )
    parser.add_argument(
        "--stub-responses",
        default=None,
        help="测试替身响应文件（每行一个响应字符串）：走完整生成流程但零真实 HTTP，"
        "仅工程端到端验收用（92511）；真实运行不传此参数",
    )
    args = parser.parse_args(argv)

    batch_dir, output_dir = Path(args.batch_dir), Path(args.output_dir)
    if output_dir.exists() and any(output_dir.iterdir()):
        print(f"拒绝运行：输出目录非空（避免覆盖）：{output_dir}")
        return 2
    budget_config, missing, _allow = load_budget_config()
    if budget_config is None or missing:
        print(f"配置未齐备：预算缺失 {missing}（先 source .env）")
        return 2
    check = S1BatchReader(
        batch_dir=batch_dir, dataset_id="QA-D3", max_seeds=args.max_seeds, batch_id=batch_dir.name
    ).check()
    if check.summary.error:
        print(f"输入契约错误 {check.summary.error} 条")
        return 2
    if args.dry_run:
        print(
            f"[dry-run] 契约 applicable={check.summary.applicable} valid={check.summary.valid} "
            f"配置齐备=True 请求上限={args.request_cap} 输出={output_dir}"
        )
        return 0

    # 91843-①：track=PRIVATE 合成语料确认口径（与 trial.py 同源约束）——
    # 两个授权口径二选一：--confirm-intranet 或 --confirm-synthetic-test；缺省拒绝。
    if args.confirm_intranet and args.confirm_synthetic_test:
        print("拒绝运行：--confirm-intranet 与 --confirm-synthetic-test 互斥，只能选一个授权口径。")
        return 2
    if not (args.confirm_intranet or args.confirm_synthetic_test):
        print(
            "拒绝运行：track=PRIVATE 语料默认只允许内网端点（--confirm-intranet）；"
            "如为负责人批准的合成语料单独测试，请用 --confirm-synthetic-test。不擅自绕过限制。"
        )
        return 2

    # 91843-②：真实运行的编号/去重扫描根必须显式配置且目录存在——
    # 不因遗漏 --data-root 而静默漏扫历史编号。
    data_root = (
        Path(args.data_root)
        if args.data_root
        else (Path(os.environ[DATA_ROOT_ENV]) if os.environ.get(DATA_ROOT_ENV) else None)
    )
    if data_root is None:
        print(
            "拒绝运行：真实运行必须显式配置编号/去重扫描根"
            "（--data-root 或环境 OPENKB_QAD3_DATA_ROOT），避免静默漏扫历史编号。"
        )
        return 2
    if not data_root.is_dir():
        print(f"拒绝运行：扫描根目录不存在：{data_root}")
        return 2

    if not os.environ.get("OPENKB_S2_LLM_BASE_URL"):
        print("模型配置未加载（先 source .env）")
        return 2
    from openkb_eval.datasets.builder.s2_generate.provider import (
        LLMProvider,
        OpenAICompatProvider,
        resolve_model_name,
    )

    if args.stub_responses:
        # 92511：测试替身端到端路径——显式提供响应文件即用替身 provider（零真实
        # HTTP 调用），用于固定材料的工程验收；真实运行不受影响（缺省无此参数）。
        # 文件格式：每行一个响应字符串（JSON 文本/非 JSON 均可，覆盖成功/失败路径）。
        class _StubProvider:
            def __init__(self, path: Path) -> None:
                self._responses = [
                    line
                    for line in Path(path).read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                self.calls = 0

            def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
                raw = self._responses[self.calls] if self.calls < len(self._responses) else ""
                self.calls += 1
                return raw

        provider: LLMProvider = _StubProvider(Path(args.stub_responses))
        summary = run_batch(
            batch_dir=batch_dir,
            output_dir=output_dir,
            provider=provider,
            model_name=resolve_model_name(),  # 96230：严格解析（缺失/占位值抛错）
            budget_config=budget_config,
            request_cap=args.request_cap,
            dedup_scan_root=data_root,
            max_seeds=args.max_seeds,
        )
        summary["stub_mode"] = True
        summary["stub_note"] = "测试替身运行（--stub-responses）：零真实 HTTP；仅工程验收用"
        with open(output_dir / "summary.json", "w", encoding="utf-8", newline="\n") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
            f.write("\n")
        c = summary["counts"]
        print(
            f"完成[stub]：accepted={c['accepted']}/{c['seeds']}  "
            f"真实HTTP=0（stub；流程调用计数={c['http_used']}/{summary['request_cap']}）  "
            f"run_id={summary['run_id']}  batch_id={summary['batch_id']}"
        )
        for o in summary["outcomes"]:
            print(
                f"  {o['seed']} -> {o.get('case_id')} {o['outcome']}"
                + (f" [{o.get('classification')}]" if o.get("classification") else "")
            )
        return 0
    provider = OpenAICompatProvider(
        max_retries=0,
        output_limit_param=os.environ.get("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM"),
        request_max_tokens=int(os.environ.get("OPENKB_S2_LLM_REQUEST_MAX_TOKENS") or 0) or None,
    )
    # data_root 已在上方守卫校验（非空且存在），此处直接使用
    summary = run_batch(
        batch_dir=batch_dir,
        output_dir=output_dir,
        provider=provider,
        model_name=resolve_model_name(),  # 96230：严格解析（缺失/占位值抛错）
        budget_config=budget_config,
        request_cap=args.request_cap,
        dedup_scan_root=data_root,
        max_seeds=args.max_seeds,
    )
    c = summary["counts"]
    print(
        f"完成：accepted={c['accepted']}/{c['seeds']}  http={c['http_used']}/{summary['request_cap']}  "
        f"run_id={summary['run_id']}  batch_id={summary['batch_id']}"
    )
    for o in summary["outcomes"]:
        print(
            f"  {o['seed']} -> {o.get('case_id')} {o['outcome']}"
            + (f" [{o.get('classification')}]" if o.get("classification") else "")
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
