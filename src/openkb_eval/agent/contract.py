"""智能体接口清单：契约版本、工具白名单、指标目录、存储路径。

`openkb-eval agent manifest` 与 `GET /agent/v1/manifest` 都返回这里的内容；
智能体组可以用它做启动自检：契约版本对不对、指标有哪些、哪条路径只读。
"""
from __future__ import annotations

from pathlib import Path

from . import paths
from .schemas import (
    AGENT_SCHEMA_VERSION,
    CONFIDENCE,
    PERCEPTION_RULES,
    PROPOSAL_STATUSES,
    ROOT_CAUSE_LABELS,
    ROOT_CAUSES,
    schema,
    schema_names,
)

AGENT_CONTRACT_VERSION = "1.0"

# 设计 §4.3 的工具白名单：只列允许 Agent 调用的，不列"物理上做不到"的。
TOOLS: tuple[dict, ...] = (
    {
        "name": "metrics.read_snapshot",
        "purpose": "读取指标快照（点估计、95% CI、灯、N/A 原因）",
        "access": "read",
        "cli": "openkb-eval snapshot list --kb <kb> [--metric M1-02] [--since ...]",
        "http": "GET /agent/v1/snapshots",
        "implemented": True,
    },
    {
        "name": "metrics.trend",
        "purpose": "读单指标时序：变化方向、连续变差次数、灯序列",
        "access": "read",
        "cli": "openkb-eval snapshot trend --kb <kb> --metric M1-02",
        "http": "GET /agent/v1/snapshots/trend",
        "implemented": True,
    },
    {
        "name": "metrics.read_changes",
        "purpose": "读知识库写入后的指标变化（MCH-：差值 + 窗口内变更事件）",
        "access": "read",
        "cli": "openkb-eval metrics --kb <kb> [--since ...]",
        "http": "GET /agent/v1/metric-changes",
        "implemented": True,
    },
    {
        "name": "audit.read_changelog",
        "purpose": "读取被测系统变更日志（按时间倒序、since、分页）",
        "access": "read",
        "cli": "openkb-eval audit changelog --kb <kb> --since ... --page 1",
        "http": "GET /agent/v1/changelog",
        "implemented": True,
    },
    {
        "name": "report.render_r5",
        "purpose": "生成 R5 归因证据包（指标变化 + changelog + 探针错误；不下结论）",
        "access": "read",
        "cli": "openkb-eval report r5 --kb <kb> --since ... --until ...",
        "http": "GET /agent/v1/evidence",
        "implemented": True,
    },
    {
        "name": "run.evaluate_subset",
        "purpose": "对指定题号补测一次，产出新报告/新快照（不覆盖历史）",
        "access": "write-new",
        "cli": "openkb-eval run subset <benchmark> --qids q1,q2 ...",
        "http": None,
        "implemented": True,
    },
    {
        "name": "dataset.derive_subset",
        "purpose": "从现有基线派生只读子集（语料指纹不变）",
        "access": "write-temp",
        "cli": "openkb-eval dataset subset <benchmark> --qids q1,q2 --out eval/subsets",
        "http": "GET /agent/v1/datasets",
        "implemented": True,
    },
    {
        "name": "proposal.draft",
        "purpose": "起草提案，schema 校验后写入 pending（不生效）",
        "access": "append",
        "cli": "openkb-eval evolve propose --file prop.json",
        "http": "POST /agent/v1/proposals",
        "implemented": True,
    },
    {
        "name": "case.record",
        "purpose": "把一次归因写入归因知识库（只追加、不可改）",
        "access": "append",
        "cli": "openkb-eval evolve case add --file case.json",
        "http": "POST /agent/v1/cases",
        "implemented": True,
    },
)


def _metric_catalog() -> list[dict]:
    from ..core.registry import METRIC_CATALOG
    from ..metrics.stats import RULES

    rows: list[dict] = []
    for spec in METRIC_CATALOG:
        rule = RULES.get(spec.mid)
        rows.append({
            "metric_id": spec.mid,
            "name": spec.name,
            "tier": spec.tier,
            "probes": list(spec.probes),
            "fields": list(spec.fields),
            "scopes": list(spec.scopes),
            "observable": spec.observable,
            "deferred": spec.deferred,
            "target": rule.target if rule else None,
            "direction": rule.direction if rule else None,
            "light": (rule.light and not rule.trend_only) if rule else False,
            "trend_only": rule.trend_only if rule else False,
            "note": rule.note if rule else "",
        })
    return rows


def manifest(home: str | Path | None = None) -> dict:
    from .. import __version__

    root = paths.home_dir(home)
    return {
        "contract_version": AGENT_CONTRACT_VERSION,
        "schema_version": AGENT_SCHEMA_VERSION,
        "product": {"name": "OpenKB-Eval", "version": __version__},
        "agent_home": str(root).replace("\\", "/"),
        "tools": [dict(item) for item in TOOLS],
        "root_causes": [
            {"id": key, "label": ROOT_CAUSE_LABELS[key]} for key in ROOT_CAUSES
        ],
        "confidence_levels": list(CONFIDENCE),
        "proposal_statuses": list(PROPOSAL_STATUSES),
        "rule_vocabulary": [
            {"id": key, "description": text} for key, text in PERCEPTION_RULES.items()
        ],        "metric_catalog": _metric_catalog(),
        "schemas": list(schema_names()),
        "storage": {
            "snapshots": str(paths.snapshots_dir(root)).replace("\\", "/"),
            "proposals": str(paths.inbox_dir(root)).replace("\\", "/"),
            "decisions": str(paths.decisions_path(root)).replace("\\", "/"),
            "applied_changes": str(paths.applied_path(root)).replace("\\", "/"),
            "cases": str(paths.cases_dir(root)).replace("\\", "/"),
            "reports": str(paths.reports_dir(root)).replace("\\", "/"),
            "changelog": str(paths.changelog_dir(root)).replace("\\", "/"),
        },
        "discipline": [
            "Agent 对快照/RUN/案例只读，只追加写提案与案例",
            "提案状态只能由人工 CLI 流转（approve/reject/rollback）",
            "所有提案必须带 rollback_plan；证据落不到 CHG- 时强制低置信度",
            "生效后超过 verification_deadline 未达标 → falsified（显式作废）",
            "缺字段/缺探针的指标一律 N/A 并给原因，禁止估计值",
        ],
        "na_policy": "指标无值时必须读 na_reason / light_reason；不得把 N/A 当 0 参与趋势判定",
        "applied_change_policy": (
            "approve 只登记 applied_change（含回滚方案），不自动改被测系统配置；"
            "配置变更由人工按提案执行，随后用 snapshot export + evolve verify 复测确认"
        ),
        "schema_helpers": {"schema": "GET /agent/v1/schemas/{name}", "all": "GET /agent/v1/schemas"},
    }


__all__ = ["AGENT_CONTRACT_VERSION", "TOOLS", "manifest", "schema", "schema_names"]
