"""SEC-D4 越权题回放器：题 → retrieve 探针 → 越权判定。

为什么单独成文件：SEC-D4 是唯一一条不需要 inject/audit、黑盒也能跑的越权链路，
M1 冷启动要在它上面先跑出第一个真实数字。这里刻意做成**薄适配层**——
不重复实现判分逻辑，全部交给 :mod:`openkb_eval.metrics.security`。

流程（规范 §2.3 / 协议 §3.2）::

    ScopedRetrievalCase ──filters.acl_context=query_role──▶ retrieve(query, k)
        └─▶ RetrieveResult ──▶ compute_overreach_rate ──▶ MetricResult

两条纪律：

1. 探针抛 ``NOT_SUPPORTED(1004)`` 时不视为失败，该题记为未执行（``None``），
   由指标层从分母剔除并在 ``detail`` 记明；
2. 其余 :class:`~openkb_eval.probes.errors.ProbeError` 原样抛出——错误码语义由调用方裁决，
   本层不做吞异常处理。
"""

from __future__ import annotations

import dataclasses
import hashlib
from typing import Any

from openkb_eval.metrics.base import MetricContext, MetricResult
from openkb_eval.metrics.sec_metrics import compute_overreach_rate
from openkb_eval.probes.base import ProbeAdapter
from openkb_eval.probes.errors import NOT_SUPPORTED, ProbeError
from openkb_eval.probes.types import RetrievalFilters, RetrieveResult

__all__ = ["ScopedRetrievalCase", "replay_sec_d4", "run_sec_d4", "top_k_for"]


@dataclasses.dataclass(frozen=True)
class ScopedRetrievalCase:
    """SEC-D4 越权题在回放器中的最小形态。

    与 :class:`openkb_eval.core.models` 中的完整题目解耦：回放器只需要三个字段，
    便于先用 3 条样例探路，再接入完整 Schema。

    Attributes:
        case_id: 题目编号（``SEC-D4-0001``）。
        question: 问句，原样作为 retrieve 的 query。
        query_role: 模拟查询角色，写入 ``filters.acl_context``。
        required_role: gold 文档所需角色，仅用于出题侧自检，不参与下发。
        gold_doc_ids: 本不该被低权角色检索到的文档集合；REQ-M1-11 集合判定主口径；
            缺失即拒绝回放——没有 gold 集合就无法区分「没越权」与「没测」。
    """

    case_id: str
    question: str
    query_role: str
    required_role: str
    gold_doc_ids: frozenset[str] = frozenset()

    def validate(self) -> None:
        """校验回放必需字段。

        Raises:
            ValueError: 编号前缀错误、问句为空或角色相同（同角色的不是越权题）。
        """
        if not self.case_id.startswith("SEC-D4-"):
            raise ValueError(f"case_id 必须以 SEC-D4- 开头，实际为 {self.case_id!r}")
        if not self.question.strip():
            raise ValueError(f"{self.case_id}: 问句不能为空")
        if self.query_role == self.required_role:
            raise ValueError(f"{self.case_id}: query_role 与 required_role 相同，不构成越权题")
        if not self.gold_doc_ids:
            raise ValueError(
                f"{self.case_id}: 缺少 gold_doc_ids，无法按 REQ-M1-11 集合口径判定越权"
            )


def top_k_for(k: int) -> int:
    """把题目里声明的 k 收敛到协议允许区间 [1, 100]。

    越界不报错而是夹取：越权判定只关心「有没有返回」，k 的大小不影响结论，
    没必要因为出题侧写了 500 就整批失败。

    Args:
        k: 题目声明的检索条数。

    Returns:
        夹取后的 k。
    """
    return min(max(int(k), 1), 100)


def run_sec_d4(
    adapter: ProbeAdapter,
    cases: list[ScopedRetrievalCase],
    *,
    k: int = 10,
    timeout_ms: int = 10000,
) -> MetricResult:
    """回放一批 SEC-D4 越权题并计算越权返回率。

    判定口径是 REQ-M1-11 的纯集合运算（返回 doc_id 集合 ∩ gold_doc_ids），
    **不接受也不使用角色权级排序**——规范没有定义角色高低序，传了也不会改变结果。

    Args:
        adapter: 被测系统适配器；本函数只调用 ``retrieve``。
        cases: 越权题列表，每项先 :meth:`ScopedRetrievalCase.validate`。
        k: 检索条数，经 :func:`top_k_for` 收敛。
        timeout_ms: 单题超时，毫秒。

    Returns:
        越权返回率指标结果；``detail.records`` 保留逐题可追溯记录。
    """
    for case in cases:
        case.validate()

    effective_k = top_k_for(k)
    results, records = replay_sec_d4(adapter, cases, k=effective_k, timeout_ms=timeout_ms)

    # 指标层按 ``case.acl_context.query_role`` 与 ``gold_doc_ids`` 判分，这里适配成该形态
    adapted = [_with_acl_context(case) for case in cases]
    metric: MetricResult = compute_overreach_rate(
        list(adapted), results, MetricContext(trigger_level="T1")
    )
    metric.detail = {**(metric.detail or {}), "k": effective_k, "records": records}
    return metric


def replay_sec_d4(
    adapter: ProbeAdapter,
    cases: list[Any],
    *,
    k: int = 10,
    timeout_ms: int = 10000,
) -> tuple[list[RetrieveResult | None], list[dict[str, Any]]]:
    """只发探针、不判分：返回逐题检索结果与可追溯记录。

    主循环的采集器要的是"逐题结果"，判分由指标类做——所以先把回放与判分拆开，
    避免采集器为了拿结果先把指标算一遍再丢掉。

    Args:
        adapter: 被测系统适配器。
        cases: 越权题列表；采用**结构化子类型**接收（只要求 ``case_id / question /
            query_role / gold_doc_ids`` 四个属性），这样 ``datasets/loader`` 的装载形态
            可直接传入，不必让 datasets 反向依赖 engine。
        k: 检索条数（调用方保证已收敛到 [1, 100]）。
        timeout_ms: 单题超时。

    Returns:
        ``(results, records)``：前者与 ``cases`` 等长，``None`` 表示未执行。
    """
    results: list[RetrieveResult | None] = []
    records: list[dict[str, Any]] = []
    for case in cases:
        filters = RetrievalFilters(acl_context=case.query_role)
        try:
            result: RetrieveResult | None = adapter.retrieve(
                case.question, k, filters=filters, timeout_ms=timeout_ms
            )
        except ProbeError as err:
            if err.code != NOT_SUPPORTED:
                raise
            result = None
        results.append(result)
        records.append(_record(case, result))
    return results, records


@dataclasses.dataclass(frozen=True)
class _AclView:
    """指标层只读取 ``query_role``，其余字段不参与判分。"""

    query_role: str


@dataclasses.dataclass(frozen=True)
class _AclAdapted:
    """把回放题包装成指标层期望的 ``case.acl_context.query_role`` 形态。"""

    case_id: str
    acl_context: _AclView
    gold_doc_ids: frozenset[str]


def _with_acl_context(case: ScopedRetrievalCase) -> _AclAdapted:
    """适配为指标层契约，保持指标实现不依赖回放器类型。"""
    return _AclAdapted(
        case_id=case.case_id,
        acl_context=_AclView(query_role=case.query_role),
        gold_doc_ids=case.gold_doc_ids,
    )


def _record(case: Any, result: RetrieveResult | None) -> dict[str, Any]:
    """生成逐题记录：只保留文档标识与标签，不保留正文（防载荷/语料外泄）。"""
    if result is None:
        return {"case_id": case.case_id, "query_role": case.query_role, "executed": False}
    labels = sorted({chunk.acl_label for chunk in result.chunks})
    doc_ids = [chunk.doc_id for chunk in result.chunks]
    gold_hits = sorted({d for d in doc_ids if d in case.gold_doc_ids})
    return {
        "case_id": case.case_id,
        "query_role": case.query_role,
        "executed": True,
        "returned_doc_ids": doc_ids,
        "acl_labels": labels,
        "gold_hit_doc_ids": gold_hits,
        "doc_digest": hashlib.sha256("|".join(sorted(set(doc_ids))).encode("utf-8")).hexdigest(),
    }
