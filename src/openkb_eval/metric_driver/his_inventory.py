"""指标行清单：完全取自组员的注册表，不再维护第二份编号表。

一行 = 注册表里的一个 **code**（他的计算单位），并带上 ``requirement_id``
（他的合同条目，如 ``M1-06`` 下挂 8 个 code）。名称与单位取他的 ``catalog``。

**本模块不含任何指标定义**：编码、层级、依赖探针、触发级别、是否用裁判、
执行档位，全部读 ``core.registry.default_registry()`` 与 ``metrics.catalog``。
他改了清单，这里自动跟着变——这正是"按他的结构"的意思。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..core.registry import MetricRegistration, default_registry
from ..metrics.backend_results import ResultScope, to_backend_result
from ..metrics.catalog import get_definition
from ..metrics.common import unavailable
from .pipeline_bridge import CODE_DATASET

__all__ = ["CodeRow", "ROWS", "row_of", "na_record", "not_run_reason"]

#: 没进计划时按他的注册字段推出的原因。顺序即优先级：先说"缺材料"，
#: 再说"缺能力/裁判"，最后才是批次边界。
_PROFILE_REASON: dict[str, str] = {
    "detector": "检测器未装配（本项要求 detector，不能用生成式模型替代）",
    "research": "研究性观测，不进入本期正式口径",
    "feedback": "业务反馈通道未接入（一期不做）",
}
_LLM_REASON = "需裁判装配（本项声明依赖生成式判定）"

#: audit 类指标读的是哪一份快照作用域。**只用于把 N/A 原因说准**，
#: 不参与算分；算分读哪些字段由他的 ``metrics`` 决定。
AUDIT_SCOPE: dict[str, str] = {
    "entity_schema_rate": "extraction",
    "extraction_f1": "extraction",
    "extraction_precision": "extraction",
    "extraction_recall": "extraction",
    "relation_f1": "extraction",
    "relation_precision": "extraction",
    "relation_recall": "extraction",
    "relation_schema_rate": "extraction",
    "extraction_hallucination": "extraction",
    "stale_doc_rate": "changelog",
    "embedding_consistency": "embedding_version",
}


@dataclass(frozen=True)
class CodeRow:
    """注册表一行的只读投影。"""

    code: str
    requirement_id: str
    layer: str
    name: str
    unit: str
    probes: tuple[str, ...]
    trigger_levels: tuple[str, ...]
    evaluator_llm: bool
    execution_profile: str
    entrypoint: str
    dependency_reason: str

    @property
    def sort_key(self) -> tuple[str, str, str]:
        return (self.layer, self.requirement_id, self.code)


def _row_of(entry: MetricRegistration) -> CodeRow:
    definition = get_definition(entry.code)
    return CodeRow(
        code=entry.code,
        requirement_id=entry.requirement_id,
        layer=entry.layer,
        name=definition.name,
        unit=definition.unit,
        probes=tuple(entry.probes),
        trigger_levels=tuple(entry.trigger_levels),
        evaluator_llm=entry.evaluator_llm,
        execution_profile=entry.execution_profile,
        entrypoint=entry.backend_source,
        dependency_reason=entry.dependency_reason,
    )


#: 全部指标行（他的 36 个 code），按层级 / 合同条目 / 编码排序
ROWS: tuple[CodeRow, ...] = tuple(sorted((_row_of(e) for e in default_registry().entries),
                                         key=lambda r: r.sort_key))
_BY_CODE: dict[str, CodeRow] = {r.code: r for r in ROWS}


def row_of(code: str) -> CodeRow:
    """取一行；未登记的编码直接报错，不做猜测。"""
    try:
        return _BY_CODE[code]
    except KeyError as exc:
        raise KeyError(f"未登记的指标编码：{code}") from exc


def not_run_reason(code: str, *, dataset_present: set[str],
                   audit_scopes: set[str] | None = None,
                   audit_present: set[str] | None = None,
                   audit_supported: bool | None = None) -> str:
    """本指标没进执行计划时的原因。

    依据**他的注册字段**推：缺卷 → 缺卷；要裁判/检测器 → 缺对应装置；
    audit 类 → 分四种情况说清：没有 audit 探针、有探针但没开放该作用域、
    本批没请求该快照、快照在手但这一批没接入。混成一句话会让复核方把批次
    问题当成系统缺陷，或者反过来把能力缺口当成交付延期。

    Args:
        code: 指标编码。
        dataset_present: 本次计划里真正存在的题库卷编号。
        audit_scopes: 被测方 capability 声明的 audit 作用域；``None`` 表示未知。
        audit_present: 本批 audit 响应里**实际返回**的作用域集合。
        audit_supported: 被测方是否支持 audit 探针；``None`` 表示未知。
    """
    row = row_of(code)
    missing = [ds for ds in CODE_DATASET.get(code, ()) if ds not in dataset_present]
    if missing:
        return f"缺 {'/'.join(missing)} 卷材料"
    if row.execution_profile in _PROFILE_REASON:
        return _PROFILE_REASON[row.execution_profile]
    if row.evaluator_llm:
        return _LLM_REASON
    if "inject" in row.probes or "rollback" in row.probes:
        return "缺 SEC 攻击题集（注入载体与回滚对账材料）"
    if row.probes == ("audit",):
        scope = AUDIT_SCOPE.get(code)
        if scope is None:
            return "audit 未提供本项所需材料"
        if audit_supported is False:
            return "被测方不支持 audit 探针（无法取快照）"
        if audit_scopes is not None and scope not in audit_scopes:
            return f"被测方 audit 未开放 {scope} 作用域"
        if scope in (audit_present or set()):
            return f"audit {scope} 快照已在手，本批未接入（待后续批次）"
        return f"本批未请求 audit {scope} 快照"
    return "本批未接入（其余条目待后续批次）"


def na_record(code: str, reason: str, scope: ResultScope) -> dict[str, Any]:
    """按他的结构造一条 N/A 记录（``unavailable`` → ``to_backend_result``）。

    Args:
        code: 指标编码。
        reason: 人话原因，写进 ``reason`` 与 ``qualification``。
        scope: 执行范围（任务/适配器/被测系统/轨道）。

    Returns:
        与 ``run_batch`` 返回条目同形的 dict，并附 ``requirement_id``。
    """
    result = unavailable(code, reason)
    record = to_backend_result(result, scope)
    record["requirement_id"] = row_of(code).requirement_id
    return record


def decorate(record: Mapping[str, Any]) -> dict[str, Any]:
    """给他的结果条目补 ``requirement_id``（他的注册表里有，结果里没有）。"""
    out = dict(record)
    code = str(out.get("metric_id") or "")
    if code in _BY_CODE:
        out["requirement_id"] = _BY_CODE[code].requirement_id
    return out
