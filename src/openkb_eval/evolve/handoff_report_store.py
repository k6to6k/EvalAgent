"""阶段三/五：诊断运行的报告、执行流水与探针健康度落库。

三样都属于「运行结束后由确定性数据推出」的投影，不额外调用模型：

- ``report`` / ``report_evidence``：每次诊断运行生成一份 **R5 异常归因**元数据，
  结论与退出码由终态和指标值决定，证据按本轮实际归档顺序绑定。
- ``run_log``：阶段级执行流水（阶段、状态、轮次、LLM/探针调用数），供管理端按
  ``run_id`` 续读，写入口与管理端 ``_append_log`` 同一张表。
- ``adapter_probe_health``：本批次内 ``probe_call`` 的聚合快照（成功率、重试、超时、p95）。
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass
from typing import Any

from openkb_eval.agent_core.models import AgentRunLog
from openkb_eval.evolve.context import utcnow

#: 终态 → R5 结论/退出码。只有「确已定性」的终态才给 pass/red，其余如实标 generating。
_R5_OUTCOME = {
    "COMPLETED": ("red_1", 1, "命中的指标异常已定位到根因并进入审批"),
    "NO_INCIDENT": ("pass", 0, "未命中劣化规则"),
    "INSUFFICIENT_EVIDENCE": ("generating", None, "证据不足，未形成可发布结论"),
    "EXEC_FAILED": ("generating", None, "行动阶段执行失败，未形成结论"),
    "PLAN_FAILED": ("generating", None, "计划校验未通过，未形成结论"),
    "BUDGET_EXCEEDED": ("generating", None, "LLM 预算耗尽，未形成结论"),
    "NOT_SUPPORTED": ("generating", None, "所需探针能力不可用，未形成结论"),
    "INPUT_INVALID": ("generating", None, "输入或规则不可用，未形成结论"),
    "RULE_CONFIG_ERROR": ("generating", None, "规则配置待评审，未形成结论"),
    "ABORTED": ("generating", None, "运行中止，未形成结论"),
}

_STAGE_LOG_LEVEL = {"OK": "info", "PARTIAL": "warn", "PERSISTENCE_FAILED": "error"}


@dataclass(frozen=True)
class ReportProjection:
    """一条 ``report`` 行及其证据顺序。"""

    report_code: str
    report_type: str
    title: str
    verdict: str
    summary: str
    exit_code: int | None
    evidence_codes: tuple[str, ...]


def report_for_run(log: AgentRunLog, *, run_code: str, loop_code: str) -> ReportProjection:
    """按终态与阶段结果生成 R5 报告元数据；不做任何模型判断。"""
    state = log.terminal_state.value
    verdict, exit_code, summary = _R5_OUTCOME.get(
        state, ("generating", None, "运行终态未定义，未形成结论"),
    )
    if verdict == "red_1" and log.perception is not None and log.perception.incident is not None:
        incident = log.perception.incident
        summary = f"{summary}：{incident.summary}" if incident.summary else summary
    return ReportProjection(
        report_code=f"R5-{run_code}",
        report_type="R5",
        title=f"异常归因：{run_code}",
        verdict=verdict,
        summary=summary[:500],
        exit_code=exit_code,
        evidence_codes=(),  # 证据顺序在写入时按实际归档顺序补全
    )


def run_log_entries(log: AgentRunLog) -> list[dict[str, Any]]:
    """把阶段记录投影成 ``run_log`` 行；同表与管理端流水共存，seq 由调用方续接。"""
    entries: list[dict[str, Any]] = []
    fallback = (
        log.stages[-1].ended_at if log.stages
        else getattr(log, "trigger", None) and log.trigger.timestamp
    )
    for record in log.stages:
        phase = record.phase_status
        entries.append({
            "ts": record.ended_at.isoformat(),
            "probe": None,
            "level": _STAGE_LOG_LEVEL.get(phase, "info" if phase == "OK" else "warn"),
            "message": (
                f"{record.stage.value} r{record.round} {record.status}"
                f"（llm={record.llm_calls}, probe={record.probe_calls}）"
            )[:500],
        })
    for note in log.notes:
        # ``message`` 只保留白名单短语；缺失时退到错误码，再退到「已省略」。
        message = note.message or note.error_code or "说明已省略"
        entries.append({
            "ts": ((note.at or fallback) if note.at is not None or fallback is not None
                   else utcnow()).isoformat(),
            "probe": None,
            "level": "warn" if note.error_code or note.stopped else "info",
            "message": f"{note.stage.value} {message}"[:500],
        })
    return entries


def probe_health_rows(connection: Any, run_ids: tuple[int, ...]) -> list[dict[str, Any]]:
    """按探针聚合本批次（基线 + 各轮动作批次）的 ``probe_call``。

    无调用返回空列表——不写「0% 成功率」，那会被读成探针不可用。
    """
    if not run_ids:
        return []
    placeholders = ",".join("?" for _ in run_ids)
    rows = connection.execute(
        f"SELECT probe, status, latency_ms FROM probe_call WHERE run_id IN ({placeholders})",
        run_ids,
    ).fetchall()
    if not rows:
        return []
    by_probe: dict[str, list[tuple[str, int]]] = {}
    for probe, status, latency in rows:
        by_probe.setdefault(str(probe), []).append((str(status), int(latency)))
    result = []
    for probe, items in sorted(by_probe.items()):
        total = len(items)
        ok = sum(1 for status, _ in items if status == "ok")
        retry = sum(1 for status, _ in items if status == "retry")
        timeout = sum(1 for status, _ in items if status == "timeout")
        latencies = sorted(latency for _, latency in items)
        p95 = latencies[min(len(latencies) - 1, max(0, round(len(latencies) * 0.95) - 1))]
        result.append({
            "probe": probe,
            "call_total": total,
            "call_ok": ok,
            "call_retry": retry,
            "success_rate": round(ok / total, 4),
            "p50_ms": int(statistics.median(latencies)),
            "p95_ms": p95,
            "timeout_rate": round(timeout / total, 4),
            "degraded": int(ok / total < 0.8 or timeout / total > 0.1),
        })
    return result


def caliber_snapshot(caliber_json: str) -> dict[str, Any]:
    """读回口径声明，用于报告摘要中的「按什么口径算的」。"""
    try:
        data = json.loads(caliber_json)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


__all__ = [
    "ReportProjection",
    "caliber_snapshot",
    "probe_health_rows",
    "report_for_run",
    "run_log_entries",
]
