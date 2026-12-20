"""Render a batch summary from metric outputs without raw evidence."""

from __future__ import annotations

from typing import Any

SUMMARY_HEADERS = ["指标分项", "状态", "值", "有效样本", "95% 置信区间", "记录类型", "原因"]


def summary_tables(results: list[dict[str, Any]]) -> list[tuple[str, list[list[Any]]]]:
    standard: list[list[Any]] = []
    separate: list[list[Any]] = []
    for row in results:
        interval = row["confidence_interval"]
        bounds = f"{interval['lower']:.6g} – {interval['upper']:.6g}" if interval else None
        provenance = row.get("provenance") or {}
        share = provenance.get("judge_entity_share", provenance.get("judge_case_share"))
        reason = row["reason"]
        calibration = provenance.get("calibration")
        if calibration:
            reason = "；".join(
                filter(
                    None,
                    (
                        reason,
                        f"锚定集 {calibration['version']}，κ={calibration['kappa']}，漂移={calibration['drift']}",
                    ),
                )
            )
        if provenance.get("judge_participation") and share is not None:
            prompts = ", ".join(provenance.get("prompt_versions") or [])
            models = ", ".join(
                sorted(
                    {
                        item if isinstance(item, str) else item[1]
                        for item in provenance.get("judge_versions", [])
                        if item and (isinstance(item, str) or item[1])
                    }
                )
            )
            disclosure = f"裁判参与 {share:.1%}（模型 {models}，提示词 {prompts}）"
            reason = "；".join(filter(None, (reason, disclosure)))
        table = (
            separate
            if provenance.get("comparable_to_deterministic") is False and share
            else standard
        )
        table.append(
            [
                row["metric_run_id"],
                row["status"],
                row["value"],
                row["sample"]["valid_count"],
                bounds,
                row["record_kind"],
                reason,
            ]
        )
    tables = [("指标结果", standard)] if standard or not separate else []
    if separate:
        tables.append(("裁判判定占比超过 50% 的指标", separate))
    return tables


def render_markdown(payload: dict[str, Any]) -> str:
    def cell(value: Any) -> str:
        return str(value if value is not None else "—").replace("|", r"\|").replace("\n", " ")

    lines = [f"# 评测批次 {payload['batch_id']}", "", f"状态 {payload['status']}"]
    for label, rows in summary_tables(payload["results"]):
        lines.extend(
            [
                "",
                f"## {label}",
                "",
                "| " + " | ".join(SUMMARY_HEADERS) + " |",
                "| " + " | ".join(["---"] * len(SUMMARY_HEADERS)) + " |",
            ]
        )
        lines.extend("| " + " | ".join(map(cell, row)) + " |" for row in rows)
    gate = payload.get("ci_gate")
    if gate:
        lines.extend(["", f"指标门禁 {gate['status']}（{gate['reason'] or '通过'}）"])
        for label, key in (
            ("缺失指标", "missing_metric_ids"),
            ("额外指标", "unexpected_metric_ids"),
        ):
            if gate.get(key):
                lines.append(f"- {label} {'、'.join(map(cell, gate[key]))}")
        if gate.get("metric_checks"):
            lines.extend(["", "| 门禁分项 | 判定 | 原因 |", "| --- | --- | --- |"])
            for check in gate["metric_checks"]:
                values = (
                    check.get("metric_run_id") or check["metric_id"],
                    check["status"],
                    check.get("reason"),
                )
                lines.append("| " + " | ".join(map(cell, values)) + " |")
    return "\n".join(lines) + "\n"
