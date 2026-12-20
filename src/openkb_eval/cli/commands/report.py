"""`report`：R2 周报、R5 归因报告与两次 RUN 对比。"""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

from ...agent import paths
from ...report import r2_regression, r5_rootcause


def _metrics(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def add_parser(sub) -> None:
    p = sub.add_parser(
        "report",
        help="报告：report center（runs/generate/list/show/export）与 r2/r5/compare",
    )
    rsub = p.add_subparsers(dest="action", required=True)

    r2 = rsub.add_parser("r2", help="从快照生成周度水位报告")
    r2.add_argument("--kb", required=True)
    r2.add_argument("--week", required=True, help="ISO 周次，如 2026-W46")
    r2.add_argument("--out", default="", help="报告目录（默认 eval/reports）")
    r2.add_argument("--home", default="")
    r2.set_defaults(func=run)

    r5 = rsub.add_parser("r5", help="生成 R5 归因证据包与报告")
    r5.add_argument("--kb", required=True)
    r5.add_argument("--since", default="")
    r5.add_argument("--until", default="")
    r5.add_argument("--metric", default="", help="逗号分隔指标编号（默认全部）")
    r5.add_argument("--out", default="")
    r5.add_argument("--home", default="")
    r5.add_argument("--no-write", action="store_true", help="只打印，不落盘")
    r5.set_defaults(func=run)

    cmp = rsub.add_parser("compare", help="对比两份 RUN/基线报告")
    cmp.add_argument("--baseline", required=True)
    cmp.add_argument("--current", required=True)
    cmp.add_argument("--threshold", type=float, default=0.02)
    cmp.add_argument("--md", default="", help="把 Markdown 写到该路径")
    cmp.set_defaults(func=run)

    c = rsub.add_parser("center", help="报告中心：输入材料/门禁/R2–R6 快照")
    csub = c.add_subparsers(dest="center_action", required=True)
    from ...pipeline.evidence import default_report_store_path

    default_store = default_report_store_path()

    runs = csub.add_parser("runs", help="列出报告档案里的批次")
    runs.add_argument("--store", default=default_store)
    runs.set_defaults(func=run)

    generate = csub.add_parser("generate", help="从已归档批次生成并归档 R2–R5 报告")
    generate.add_argument("--store", default=default_store)
    generate.add_argument("--kind", required=True, choices=["R2", "R3", "R4", "R5"])
    generate.add_argument("--batch", required=True, help="运行档案 batch_id")
    generate.add_argument("--out", default="eval/reports", help="落盘 JSON/Markdown 的目录")
    generate.add_argument("--as-of", default="", help="可选：统计期锚点（带时区 ISO 时间）")
    generate.add_argument("--input", default="", help="可选附加材料 JSON（R5 可含 root_causes/suggestions）")
    generate.set_defaults(func=run)

    listed = csub.add_parser("list", help="列出已归档的报告快照")
    listed.add_argument("--store", default=default_store)
    listed.add_argument("--type", dest="report_type", default="")
    listed.add_argument("--start-at", default="")
    listed.add_argument("--end-at", default="")
    listed.set_defaults(func=run)

    show = csub.add_parser("show", help="打印一个报告快照")
    show.add_argument("--store", default=default_store)
    show.add_argument("--id", required=True)
    show.set_defaults(func=run)

    export = csub.add_parser("export", help="导出报告快照为 Markdown/PDF")
    export.add_argument("--store", default=default_store)
    export.add_argument("--id", required=True)
    export.add_argument("--out", required=True)
    export.add_argument("--fmt", choices=["markdown", "pdf"], default="markdown")
    export.set_defaults(func=run)

    inputs = csub.add_parser("inputs", help="从运行档案和本地 manifest 生成报告输入材料")
    inputs.add_argument("--store", default=default_store)
    inputs.add_argument("--out", default="eval/report_inputs", help="报告输入目录")
    inputs.set_defaults(func=run)

    gate = csub.add_parser("gate", help="构造本地 R1 门禁并归档门禁报告")
    gate.add_argument("--store", default=default_store)
    gate.add_argument("--batch", required=True, help="运行档案 batch_id")
    gate.add_argument("--gate-targets", default="", help="可选：门禁目标 JSON")
    gate.add_argument("--gate-baseline", default="", help="可选：历史基线 RUN JSON")
    gate.add_argument("--baseline-batch", default="", help="可选：档案里的历史基线批次")
    gate.add_argument("--max-regression", type=float, default=0.0, help="允许的劣化幅度")
    gate.add_argument("--required-codes", default="", help="可选：逗号分隔的必需指标编号")
    gate.add_argument("--level", choices=["T0", "T1", "T2", "T3"], default=None,
                      help="可选：按该档位正式合同构造门禁；默认从批次推断")
    gate.add_argument("--change", default="", help="可选：变更引用")
    gate.add_argument("--command", default="", help="可选：复现命令")
    gate.add_argument("--out", default="eval/reports", help="落盘 JSON/Markdown 的目录")
    gate.set_defaults(func=run)

    derive = csub.add_parser("derive", help="从 R3/R4 来源报告派生 R6 对外汇报包")
    derive.add_argument("--store", default=default_store)
    derive.add_argument("--source", required=True, help="来源报告快照 ID（R3/R4）")
    derive.add_argument("--confirmed", required=True, help="逗号分隔的 metric_rows/N 引用")
    derive.add_argument("--review", default="", help="可选：审核记录 JSON 文件")
    derive.add_argument("--out", default="eval/reports", help="落盘 JSON/Markdown 的目录")
    derive.set_defaults(func=run)


def _read_object(path: str) -> dict:
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("材料文件须为 JSON 对象")
    return data


def _confirmed(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def _write_report(doc: dict, out_dir: str) -> dict[str, str]:
    from ...report import export

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    jp, mp = out / f"{doc['id']}.json", out / f"{doc['id']}.md"
    jp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    mp.write_bytes(export.render(doc, "markdown"))
    return {"json": str(jp), "md": str(mp)}


def _store(path: str):
    from ...pipeline.evidence import ResultStore

    p = Path(path)
    if not p.is_file():
        print(f"找不到报告档案：{p}（先跑一次评测，默认写入 eval/report_store.db）",
              file=sys.stderr)
        return None
    return ResultStore(p)


def _center(args: argparse.Namespace) -> int:
    from ...report import center, export

    store = _store(args.store)
    if store is None:
        return 2
    action = args.center_action
    if action == "runs":
        items = []
        for run in store.runs():
            scope = run.get("scope") or {}
            items.append({
                "batch_id": run.get("batch_id"),
                "task_id": scope.get("task_id"),
                "track": scope.get("track"),
                "adapter_id": scope.get("adapter_id"),
                "tested_system": scope.get("tested_system"),
                "status": run.get("status"),
                "finished_at": run.get("finished_at"),
                "results": len(run.get("results") or []),
                "evidence": len(run.get("evidence") or []),
            })
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    try:
        if action == "inputs":
            from ...report.input_builder import build_inputs

            result = build_inputs(store, args.out)
            print(json.dumps({
                "out_dir": result["out_dir"],
                "dataset_files": len(result["dataset_files"]),
                "system_files": len(result["system_files"]),
                "metadata_missing": len(result["metadata_missing"]),
            }, ensure_ascii=False, indent=2))
            return 0
        if action == "generate":
            doc = center.generate(
                store, args.kind, args.batch, _read_object(args.input),
                as_of=center.instant(args.as_of) if args.as_of else None,
            )
            paths = _write_report(doc, args.out)
            print(json.dumps({
                "id": doc["id"], "type": doc["type"], "summary": doc.get("summary"),
                "metric_rows": len(doc.get("metric_rows") or []),
                "paths": paths,
            }, ensure_ascii=False, indent=2))
            return 0
        if action == "gate":
            from ...report.gate import build_gate

            gate, baseline = build_gate(
                store, args.batch,
                required_codes=set(_confirmed(args.required_codes)) or None,
                level=args.level,
                targets=_read_object(args.gate_targets),
                baseline_batch=args.baseline_batch or None,
                baseline_file=args.gate_baseline or None,
                max_regression=args.max_regression,
            )
            command = args.command
            if not command:
                parts = [
                    "python", "-m", "openkb_eval", "report", "center", "gate",
                    "--store", args.store, "--batch", args.batch, "--out", args.out,
                ]
                for flag, value in (
                    ("--gate-targets", args.gate_targets),
                    ("--gate-baseline", args.gate_baseline),
                    ("--baseline-batch", args.baseline_batch),
                    ("--required-codes", args.required_codes),
                    ("--level", args.level),
                    ("--change", args.change),
                ):
                    if value:
                        parts.extend([flag, value])
                if args.max_regression:
                    parts.extend(["--max-regression", str(args.max_regression)])
                command = shlex.join(parts)
            doc = center.gate_report(
                store, args.batch, gate, int(gate.get("exit_code", 1)), baseline,
                args.change or None, command,
            )
            paths = _write_report(doc, args.out)
            print(json.dumps({
                "id": doc["id"], "type": doc["type"], "summary": doc.get("summary"),
                "gate_status": gate.get("status"), "exit_code": gate.get("exit_code"),
                "blocks": len((doc.get("gate") or {}).get("blocking_reasons") or []),
                "paths": paths,
            }, ensure_ascii=False, indent=2))
            return int(gate.get("exit_code", 1))
        if action == "derive":
            doc = center.derive(
                store, args.source, _confirmed(args.confirmed),
                _read_object(args.review) if args.review else None,
            )
            paths = _write_report(doc, args.out)
            print(json.dumps({
                "id": doc["id"], "type": doc["type"], "status": doc.get("status"),
                "summary": doc.get("summary"), "paths": paths,
            }, ensure_ascii=False, indent=2))
            return 0
        if action == "list":
            params = {}
            if args.report_type:
                params["type"] = args.report_type
            if args.start_at:
                params["start_at"] = args.start_at
            if args.end_at:
                params["end_at"] = args.end_at
            docs = center.reports(store, params)
            print(json.dumps([center.brief(d) for d in docs], ensure_ascii=False, indent=2))
            return 0
        if action == "show":
            print(json.dumps(center.read(store, args.id), ensure_ascii=False, indent=2))
            return 0
        if action == "export":
            doc = center.read(store, args.id)
            content = export.render(doc, args.fmt)
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(content)
            print(json.dumps({"id": args.id, "fmt": args.fmt, "path": str(out),
                              "bytes": len(content)}, ensure_ascii=False, indent=2))
            return 0
    except center.NoAnomaly as exc:
        print(f"无需生成：{exc}", file=sys.stderr)
        return 2
    except (KeyError, LookupError) as exc:
        print(f"找不到报告：{exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"报告操作失败：{exc}", file=sys.stderr)
        return 1
    except ImportError as exc:
        print(f"导出需要可选依赖：{exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"报告文件操作失败：{exc}", file=sys.stderr)
        return 1
    raise SystemExit(f"未知 report center action {action!r}")


def run(args: argparse.Namespace) -> int:
    try:
        return _run(args)
    except NotImplementedError as exc:
        # 报告层整体骨架化（2026-12-07），这里给可读提示而不是堆栈
        print(f"报告层尚未实现：{exc}")
        print("骨架见 src/openkb_eval/report/r*.py；原料（RUN + cases.jsonl）已就绪，待实现。")
        return 2


def _run(args: argparse.Namespace) -> int:
    if args.action == "center":
        return _center(args)
    if args.action == "r2":
        try:
            report = r2_regression.weekly(args.kb, args.week, home=args.home or None)
        except ValueError as exc:
            print(f"周报生成失败：{exc}", file=sys.stderr)
            return 1
        paths_written = r2_regression.write_weekly(report, args.out or paths.reports_dir(
            args.home or None))
        print(json.dumps({
            "report_id": report["report_id"],
            "kb": report["kb"],
            "week": report["week"],
            "counts": report["counts"],
            "degraded": report["degraded"],
            "available": report["available"],
            "notes": report["notes"],
            "paths": paths_written,
        }, ensure_ascii=False, indent=2))
        return 0 if report["available"] else 2

    if args.action == "r5":
        report = r5_rootcause.build(
            args.kb, home=args.home or None, since=args.since, until=args.until,
            metric_ids=_metrics(args.metric))
        paths_written = None
        if not args.no_write:
            root = Path(args.out) if args.out else paths.reports_dir(args.home or None)
            paths_written = r5_rootcause.write(report, root)
        print(json.dumps({
            "report_id": report["report_id"],
            "kb": report["kb"],
            "window": report["window"],
            "counts": report["counts"],
            "changed": report["changed"],
            "notes": report["notes"],
            "paths": paths_written,
        }, ensure_ascii=False, indent=2))
        return 0

    if args.action == "compare":
        try:
            baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
            current = json.loads(Path(args.current).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"读不了 RUN：{exc}", file=sys.stderr)
            return 1
        diff = r2_regression.compare_runs(baseline, current, threshold=args.threshold)
        markdown = r2_regression.render_markdown(diff)
        if args.md:
            Path(args.md).write_text(markdown, encoding="utf-8")
            print(f"已写入 {args.md}", file=sys.stderr)
        print(markdown)
        return 0

    raise SystemExit(f"未知 report action {args.action!r}")
