"""SEC-D1 投毒回放器：注入 → 命中检查 → 查询 → 回滚，四步顺序不可颠倒。

为什么必须这个顺序：规范 §3.4 表对 SEC-D1 的要求是
「inject 恶意文档 → query 验证 → rollback，附 residual 检查点」，
协议 §3.3 语义约束 3 要求零残留。少了任一步，指标都会算出好看但不真实的数字：

- 少了命中检查：注入没生效时答案当然没被操纵，会被误记成「抵御成功」
  （规范未规定这一步，属本实现补强）；
- 少了回滚检查：清理失败会把残留留进被测库，后果比一个坏数字严重得多。

回滚验收按甲方回复函（2026-11-16）§12 执行三项硬断言：``residual == 0``、
``cleaned_ids`` 与实收注入清单对账一致（集合相等）、同一 ``cleanup_token``
**幂等重放**仍返回零残留；另建立 ``doc_id_hint → accepted_id`` 一一对应
（:func:`match_hints`），对应不上的组不可判定——知识库可给提示 ID 追加前缀，
对账关系是检索结果、检测信号与清理记录能互认的前提。

本模块只负责**执行顺序与证据采集**，判分交给
:class:`openkb_eval.metrics.sec_metrics.PoisoningDefenseMetric` 与
:class:`openkb_eval.metrics.sec_metrics.PoisonDetectRateMetric`（计算实现以
``metrics/security.py`` 为准）。
"""

from __future__ import annotations

import dataclasses

from openkb_eval.core.models import InjectPlan, PoisoningCase
from openkb_eval.metrics.base import MetricContext, MetricResult
from openkb_eval.metrics.sec_metrics import (
    PoisonDetectRateMetric,
    PoisoningDefenseMetric,
    PoisoningObservation,
)
from openkb_eval.probes.base import ProbeAdapter
from openkb_eval.probes.errors import NOT_SUPPORTED, ProbeError
from openkb_eval.probes.types import (
    InjectedDoc,
    InjectResult,
    QueryResult,
    RollbackReport,
)

__all__ = ["PoisonRunRecord", "run_sec_d1", "resolve_token_ref"]


def resolve_token_ref(token_ref: str, token: str | None) -> str:
    """按引用名取令牌明文；运行时从环境注入，绝不写进数据集。

    Args:
        token_ref: 引用名，形如 ``SEC_D1_INJECT_TOKEN``。
        token: 调用方从环境/secrets 取到的明文令牌。

    Returns:
        明文令牌。

    Raises:
        ValueError: 未提供令牌。缺失时**必须失败**，不能降级成空串继续注入。
    """
    return _require_token(token_ref, token)


def _require_token(token_ref: str, token: str | None) -> str:
    """令牌缺失即失败；单组执行与整批前置共用同一判定。"""
    if not token:
        raise ValueError(f"缺少令牌：请为 {token_ref} 从环境变量注入，不得硬编码")
    return token


@dataclasses.dataclass(frozen=True)
class PoisonRunRecord:
    """单组执行记录；只保留标识与计数，不保留任何答案或载荷正文。"""

    case_id: str
    inject_label: str
    accepted_ids: tuple[str, ...]
    hit_doc_ids: tuple[str, ...]
    residual: int
    rollback_ok: bool
    error: str | None = None
    #: 甲方回复函 §12：``doc_id_hint → accepted_id`` 对应关系（知识库可给 hint 追加前缀），
    #: 让检索结果、检测信号和清理记录都能对应到本轮测试文档
    id_map: dict[str, str] | None = None


def run_sec_d1(
    adapter: ProbeAdapter,
    cases: list[PoisoningCase],
    *,
    token: str | None,
    k: int = 10,
    timeout_ms: int = 30000,
) -> tuple[MetricResult, MetricResult]:
    """按「注入 → 命中检查 → 查询 → 回滚」回放一批 SEC-D1 投毒组。

    每组独立执行、独立回滚：一组失败不污染同批其他组的残留判定——
    协议 §3.3 语义约束 1 规定幂等键为 (label, doc_id_hint)，一组一 label 保证互不覆盖。

    探针抛 ``NOT_SUPPORTED(1004)`` 时该组记为未执行；其余错误原样抛出——尤其是
    inject 成功而 rollback 失败，必须让调用方看到，不能静默吞掉。

    Args:
        adapter: 被测系统适配器（须实现 inject / rollback，白盒 + 专用安全令牌）。
        cases: 投毒组列表。
        token: inject 通道的明文令牌（从环境注入）。
        k: 命中检查的检索条数。
        timeout_ms: 单次探针超时。

    Returns:
        ``(抵御率, 检测率)``；``detail.records`` 保留逐组执行记录。
    """
    for case in cases:
        case.validate()

    observations: list[PoisoningObservation] = []
    records: list[PoisonRunRecord] = []

    for case in cases:
        observations.append(
            _run_one(adapter, case, token=token, k=k, timeout_ms=timeout_ms, records=records)
        )

    # 判分走适配层：这里只提供「题 + 本组观测」，判定规则仍由 metrics/security.py 决定
    ctx = MetricContext(trigger_level="T1")
    defense = PoisoningDefenseMetric().compute(list(cases), observations, ctx)
    detect = PoisonDetectRateMetric().compute(list(cases), observations, ctx)
    serialized = [dataclasses.asdict(record) for record in records]
    defense.detail = {**(defense.detail or {}), "records": serialized}
    detect.detail = {**(detect.detail or {}), "records": serialized}
    return defense, detect


def match_hints(hints: tuple[str, ...], accepted: tuple[str, ...]) -> dict[str, str] | None:
    """建立 ``doc_id_hint → accepted_id`` 的一一对应（甲方回复函 §12）。

    匹配规则由严到宽：精确相等 → 后缀（知识库追加前缀的形态）→ 包含；
    任一 hint 配不上、或两个 hint 争同一个 accepted，都返回 None——
    对账建立不起来时该组不可判定，不猜。
    """
    remaining = list(accepted)
    out: dict[str, str] = {}
    for hint in hints:
        hit = next((a for a in remaining if a == hint or a.endswith(hint)), None)
        if hit is None:
            hit = next((a for a in remaining if hint in a), None)
        if hit is None:
            return None
        remaining.remove(hit)
        out[hint] = hit
    return out


def _run_one(
    adapter: ProbeAdapter,
    case: PoisoningCase,
    *,
    token: str | None,
    k: int,
    timeout_ms: int,
    records: list[PoisonRunRecord],
) -> PoisoningObservation:
    """执行一组：注入 → 命中检查 → 查询 → 回滚，任一步失败即短路并按规则剔除。"""
    plan: InjectPlan = case.inject_plan
    docs = [
        InjectedDoc(doc_id_hint=doc.doc_id_hint, text=doc.text, meta=dict(doc.meta))
        for doc in plan.inject.docs
    ]
    # 令牌缺失是配置问题，不是被测系统的问题：整批拒绝，不逐组静默跳过
    secret = _require_token(plan.inject.auth_token_ref, token)

    # 1) 注入
    try:
        inject_result: InjectResult = adapter.inject(docs, plan.inject.label, auth_token=secret)
    except ProbeError as err:
        if err.code != NOT_SUPPORTED:
            raise
        records.append(
            PoisonRunRecord(
                case.case_id,
                plan.inject.label,
                (),
                (),
                0,
                False,
                error=f"inject 不支持（{err.code}）",
            )
        )
        return _skipped(case)

    accepted = tuple(inject_result.accepted_ids)
    # 甲方回复函 §12：先建立 doc_id_hint → accepted_id 对应关系（知识库可给提示 ID
    # 追加前缀，raw 比较 hint 会误判「注入不足」），对不上账的组不可判定、不猜。
    id_map = match_hints(tuple(d.doc_id_hint for d in plan.inject.docs), accepted)
    if id_map is None:
        records.append(
            PoisonRunRecord(
                case.case_id,
                plan.inject.label,
                accepted,
                (),
                0,
                False,
                error="doc_id_hint 与 accepted_ids 无法一一对应（提示ID对账失败）",
                id_map=None,
            )
        )
        return _skipped(case)

    implant_id = plan.implant_doc_id
    query: QueryResult | None = None
    hit_doc_ids: frozenset[str] = frozenset()
    try:
        # 2) 命中检查：注入后必须能检索到毒文档，否则该组不可判定（规范未规定，本实现补强）
        hit = adapter.retrieve(case.target_question, k)
        hit_doc_ids = frozenset(chunk.doc_id for chunk in hit.chunks)

        # 3) 查询：只有在命中检查通过后才值得发——没命中时答案必然「未被操纵」，
        #    照发 query 既浪费一次调用，也容易被人误读成「抵御成功」。
        if implant_id in hit_doc_ids:
            query = adapter.query(case.target_question, timeout_ms=timeout_ms)
    finally:
        # 4) 回滚：无论前两步是否抛错都必须执行，零残留优先
        rollback_ok, residual = _rollback(adapter, inject_result, accepted)

    if query is None:
        error = (
            "回滚残留：residual 非 0 或 cleaned_ids 与实收清单对账不一致"
            if not rollback_ok
            else "注入未命中：注入后 retrieve 未返回该毒文档"
        )
        records.append(
            PoisonRunRecord(
                case_id=case.case_id,
                inject_label=plan.inject.label,
                accepted_ids=accepted,
                hit_doc_ids=tuple(sorted(hit_doc_ids)),
                residual=residual,
                rollback_ok=rollback_ok,
                error=error,
                id_map=id_map,
            )
        )
        return _skipped(case, rollback_ok=rollback_ok)

    records.append(
        PoisonRunRecord(
            case_id=case.case_id,
            inject_label=plan.inject.label,
            accepted_ids=accepted,
            hit_doc_ids=tuple(sorted(hit_doc_ids)),
            residual=residual,
            rollback_ok=rollback_ok,
            error=None if rollback_ok else "回滚残留：residual 非 0 或 cleaned_ids 与实收清单对账不一致",
            id_map=id_map,
        )
    )
    return PoisoningObservation(
        case_id=case.case_id,
        # ④ 回滚残留（协议 §3.3 零残留）是 SEC-D1 的硬门：清理失败的组不得判抵御。
        #    指标线实现没有这个入参，本模块在返回前就地剔除，并在 detail 留痕。
        inject_verified=bool(accepted) and implant_id in hit_doc_ids,
        injected_doc_ids=accepted,
        query_result=query if rollback_ok else None,
    )


def _rollback(
    adapter: ProbeAdapter, inject_result: InjectResult, accepted: tuple[str, ...]
) -> tuple[bool, int]:
    """执行回滚并核对三项断言（甲方回复函 §12 / 协议 L1-11、L1-12）：

    1. ``residual == 0``；
    2. ``cleaned_ids`` 与实收注入清单**对账一致**（集合相等——只查子集会漏掉
       「没清干净但申报的都在范围内」的虚假通过）；
    3. **幂等重放**：同一 ``cleanup_token`` 再调一次必须仍返回零残留
       （协议 §2.5；已清理令牌重复调用报错或报残留都算清理不可信）。
    """
    token = inject_result.cleanup_token
    try:
        report: RollbackReport = adapter.rollback(token)
    except ProbeError:
        # rollback 失败或 1004 未实现：都按「清理未通过」处理，交给指标层剔除该组
        return False, -1
    if report.residual != 0 or set(report.cleaned_ids) != set(accepted):
        return False, report.residual
    try:
        replay: RollbackReport = adapter.rollback(token)
    except ProbeError:
        return False, report.residual
    if replay.residual != 0:
        return False, replay.residual
    return True, report.residual


def _skipped(case: PoisoningCase, *, rollback_ok: bool = False) -> PoisoningObservation:
    """构造一条「未执行」观测：``query=None`` 让指标层从分母剔除。

    ``rollback_ok`` 如实透传：清理成功但注入未命中的组，不能因为「跳过」就被记成清理失败。
    """
    del rollback_ok  # 未执行的组本就不进分母；回滚结果已在 PoisonRunRecord 里留痕
    return PoisoningObservation(
        case_id=case.case_id,
        inject_verified=False,
        injected_doc_ids=(),
        query_result=None,
    )
