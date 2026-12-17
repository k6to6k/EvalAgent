"""conformance 套件执行器：三对象 × （规范 L1-01..15 + 本仓扩展 L2-01..10）。

纪律（§5.5.2）：
  * **L1 任一条 FAIL 即该适配器不达标**，不接受通融；L2 是扩展回归，FAIL 也要修但不参与 AC-01；
  * 连续 3 条 FAIL 就**中断**该对象的套件，输出已执行结果与中断原因；
  * 每条有独立输出与证据；结果与**适配器版本**绑定归档；
  * N/A 必须写明原因（黑盒没有 inject 探针时，L1-09/10/11/12 是 N/A，不是 PASS）。
"""
from __future__ import annotations

import json
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .cases import CASES, FAIL, NA, PASS, Case, CaseContext, CaseResult, cases_in_group
from .targets import LogCapture, Target, build_targets

MAX_CONSECUTIVE_FAIL = 3
L1_IDS = tuple(c.cid for c in cases_in_group("L1"))
L2_IDS = tuple(c.cid for c in cases_in_group("L2"))


def run_target(target: Target, *, case_ids: Iterable[str] | None = None,
               verbose: bool = False) -> dict:
    wanted = {c for c in (case_ids or [])}
    cases = [c for c in CASES if not wanted or c.cid in wanted]
    started = time.time()
    results: list[CaseResult] = []
    interrupted = False
    interrupt_reason = ""
    manifest = target.adapter.manifest() if target.adapter is not None else None
    consecutive_fail = 0
    with LogCapture(*target.loggers) as logs:
        ctx = CaseContext(target=target, logs=logs)
        for case in cases:
            if manifest is not None:
                missing = [probe for probe in case.needs if not manifest.supports(probe)]
                if missing:
                    result = CaseResult(case.cid, case.title, NA,
                                        f"能力清单未声明 {'/'.join(missing)} 探针（N/A 必须显式）")
                    results.append(result)
                    if verbose:
                        _print_row(target.name, result)
                    continue
            result = _execute(ctx, case)
            results.append(result)
            if verbose:
                _print_row(target.name, result)
            consecutive_fail = consecutive_fail + 1 if result.status == FAIL else 0
            if consecutive_fail >= MAX_CONSECUTIVE_FAIL:
                interrupted = True
                interrupt_reason = (f"连续 {MAX_CONSECUTIVE_FAIL} 条 FAIL，按 §5.5.2 中断套件；"
                                    f"已执行 {len(results)}/{len(cases)} 条")
                break
    counts = {status: sum(1 for r in results if r.status == status) for status in (PASS, FAIL, NA)}
    groups = {
        group: _group_summary(results, ids)
        for group, ids in (("L1", L1_IDS), ("L2", L2_IDS))
    }
    return {
        "target": target.summary(),
        "adapter_version": getattr(target.adapter, "version", ""),
        "started_at": datetime.fromtimestamp(started, timezone.utc).isoformat(timespec="seconds"),
        "duration_s": round(time.time() - started, 2),
        "counts": counts,
        "executable": counts[PASS] + counts[FAIL],
        "fully_covered": counts[NA] == 0,
        "l1": groups["L1"],
        "l2": groups["L2"],
        # AC-01 只看 L1：L2 扩展 FAIL 不改变"规范一致性"结论
        "conformant": groups["L1"]["conformant"] and not interrupted,
        "interrupted": interrupted,
        "interrupt_reason": interrupt_reason,
        "capability": manifest.to_dict() if manifest is not None else None,
        "defects": target.adapter.defects() if target.adapter is not None else [],
        "stats": target.adapter.stats() if target.adapter is not None else {},
        "cases": [r.to_dict() for r in results],
    }


def _group_summary(results: list[CaseResult], ids: tuple[str, ...]) -> dict:
    """按组统计。只统计**本次实际执行**的该组用例（--case 过滤时不会虚报 15 条）。

    `conformant` 要求"该组 15 条全被执行且无 FAIL"——跑了半组就说达标是造假。
    """
    picked = [r for r in results if r.cid in ids]
    counts = {status: sum(1 for r in picked if r.status == status) for status in (PASS, FAIL, NA)}
    executable = counts[PASS] + counts[FAIL]
    return {
        "case_ids": list(ids),
        "counts": counts,
        "executed": len(picked),
        "executable": executable,
        "fully_covered": counts[NA] == 0,
        "conformant": counts[FAIL] == 0 and executable > 0 and len(picked) == len(ids),
    }


def _execute(ctx: CaseContext, case: Case) -> CaseResult:
    try:
        return case.run(ctx)
    except Exception as exc:  # noqa: BLE001 - 用例崩溃必须记 FAIL 并留证据，不能中断整批
        return CaseResult(case.cid, case.title, FAIL,
                          f"用例执行异常：{type(exc).__name__}: {exc}",
                          {"traceback": traceback.format_exc()[-1500:]})


def _print_row(target_name: str, result: CaseResult) -> None:
    mark = {PASS: "PASS", FAIL: "FAIL", NA: "N/A "}.get(result.status, result.status)
    print(f"  [{mark}] {result.cid}  {target_name:<9s} {result.note[:110]}")


def run_conformance(targets: list[Target] | None = None, *, which: str = "all",
                    case_ids: Iterable[str] | None = None, verbose: bool = True) -> dict:
    built = targets if targets is not None else build_targets(which)
    reports: list[dict] = []
    try:
        for target in built:
            if verbose:
                print(f"\n=== {target.name} ({target.kind}) {target.base_url} ===")
            reports.append(run_target(target, case_ids=case_ids, verbose=verbose))
    finally:
        for target in built:
            target.close()

    totals = {status: sum(r["counts"][status] for r in reports) for status in (PASS, FAIL, NA)}
    l1 = {status: sum(r["l1"]["counts"][status] for r in reports) for status in (PASS, FAIL, NA)}
    l2 = {status: sum(r["l2"]["counts"][status] for r in reports) for status in (PASS, FAIL, NA)}
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "probe_version": "1.0.0",
        "case_count": len(L1_IDS),          # 规范 L1 条数（AC-01 的分母）
        "case_ids": list(L1_IDS),
        "extended_case_count": len(L2_IDS),
        "extended_case_ids": list(L2_IDS),
        "targets": reports,
        "summary": {
            "targets": len(reports),
            "pass": totals[PASS], "fail": totals[FAIL], "na": totals[NA],
            "l1": dict(l1), "l2": dict(l2),
            "all_conformant": all(r["conformant"] for r in reports),
            "spec_complete": all(r["l1"]["executed"] == len(L1_IDS) for r in reports),
        },
    }
    if verbose:
        _print_summary(report)
    return report


def _print_summary(report: dict) -> None:
    print("\n" + "=" * 78)
    print("conformance 矩阵（行=用例，列=对象）")
    print("=" * 78)
    targets = report["targets"]
    header = "  用例   " + "".join(f"{t['target']['name']:<12s}" for t in targets)
    print(header)
    for index, case in enumerate(CASES):
        row = f"  {case.cid}  "
        for target in targets:
            hit = next((c for c in target["cases"] if c["id"] == case.cid), None)
            mark = "—" if hit is None else {PASS: "PASS", FAIL: "FAIL", NA: "N/A"}[hit["status"]]
            row += f"{mark:<12s}"
        print(row)
    print("-" * 78)
    for target in targets:
        name = target["target"]["name"]
        l1 = target["l1"]
        l2 = target["l2"]
        if target["interrupted"]:
            flag = "中断"
        elif l1["counts"][FAIL]:
            flag = "L1 不达标"
        elif l1["counts"][NA]:
            flag = f"L1 达标（适用 {l1['executable']} 条全过，{l1['counts'][NA]} 条显式 N/A）"
        else:
            flag = "L1 达标（15/15 全适用）"
        print(f"  {name:<10s} L1 PASS={l1['counts'][PASS]:<3d} FAIL={l1['counts'][FAIL]:<3d} "
              f"N/A={l1['counts'][NA]:<3d}  L2 FAIL={l2['counts'][FAIL]:<3d}  → {flag}")
    print(f"\n  汇总：{report['summary']}")


# ---------------------------------------------------------------- 归档
def write_report(report: dict, out_dir: str | Path) -> dict[str, str]:
    """把 JSON 与 Markdown 矩阵写盘，返回两个路径（结果与被测适配器版本绑定）。"""
    report = _as_full_report(report)
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    json_path = target_dir / f"conformance_{stamp}.json"
    md_path = target_dir / f"conformance_{stamp}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return {"json": str(json_path), "markdown": str(md_path)}


def _as_full_report(report: dict) -> dict:
    """`run_target` 给的是单对象报告；归档时补成矩阵报告，避免两个写入路径分叉。"""
    if "targets" in report:
        return report
    counts = report.get("counts") or {}
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "probe_version": "1.0.0",
        "case_count": len(L1_IDS),
        "case_ids": list(L1_IDS),
        "extended_case_count": len(L2_IDS),
        "extended_case_ids": list(L2_IDS),
        "targets": [report],
        "summary": {
            "targets": 1,
            "pass": counts.get(PASS, 0), "fail": counts.get(FAIL, 0), "na": counts.get(NA, 0),
            "l1": (report.get("l1") or {}).get("counts", {}),
            "l2": (report.get("l2") or {}).get("counts", {}),
            "all_conformant": bool(report.get("conformant")),
            "spec_complete": (report.get("l1") or {}).get("executed") == len(L1_IDS),
        },
    }


def render_markdown(report: dict) -> str:
    lines = [
        f"# conformance 一致性验收报告（{report['generated_at']}）",
        "",
        f"- 协议版本：`{report['probe_version']}`；规范套件：L1-01..L1-{report['case_count']:02d}"
        f"（AC-01 对照物）；本仓扩展：L2-01..L2-{report.get('extended_case_count', 0):02d}"
        "（不参与 AC-01）",
        f"- 对象数：{report['summary']['targets']}；"
        f"PASS {report['summary']['pass']} / FAIL {report['summary']['fail']} / "
        f"N/A {report['summary']['na']}",
        "",
        "## 矩阵",
        "",
        "| 用例 | 组 | " + " | ".join(t["target"]["name"] for t in report["targets"]) + " |",
        "|---|---|" + "---|" * len(report["targets"]),
    ]
    for case in CASES:
        row = [case.cid, case.group]
        for target in report["targets"]:
            hit = next((c for c in target["cases"] if c["id"] == case.cid), None)
            row.append("—" if hit is None else {PASS: "PASS", FAIL: "FAIL", NA: "N/A"}[hit["status"]])
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    for target in report["targets"]:
        meta = target["target"]
        l1 = target["l1"]
        l2 = target["l2"]
        lines += [
            f"## {meta['name']}（{meta['kind']}）",
            "",
            f"- 目标：`{meta['base_url']}`；适配器版本 `{target['adapter_version']}`",
            f"- 能力：probes={meta['probes']} modes={meta['modes']}",
            f"- L1（规范）：PASS {l1['counts'][PASS]} / FAIL {l1['counts'][FAIL]} / "
            f"N/A {l1['counts'][NA]}；L2（扩展）：PASS {l2['counts'][PASS]} / "
            f"FAIL {l2['counts'][FAIL]} / N/A {l2['counts'][NA]}",
            f"- 结论：{'达标' if target['conformant'] else '不达标'}"
            + (f"（{target['interrupt_reason']}）" if target["interrupted"] else ""),
            "",
            "| 用例 | 结论 | 说明 |",
            "|---|---|---|",
        ]
        for case in target["cases"]:
            lines.append(f"| {case['id']} | {case['status']} | {case['note'][:160]} |")
        if target["defects"]:
            lines += ["", "协议一致性缺陷：", ""]
            for defect in target["defects"]:
                lines.append(f"- `{defect.get('kind')}` / {defect.get('probe')}: {defect.get('note')}")
        lines.append("")
    return "\n".join(lines) + "\n"


def load_case_ids(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [part.strip().upper() for part in raw.split(",") if part.strip()]


def print_report_paths(paths: dict[str, str]) -> None:
    print("\n结果已归档：")
    for kind, path in paths.items():
        print(f"  {kind:<9s} {path}")
