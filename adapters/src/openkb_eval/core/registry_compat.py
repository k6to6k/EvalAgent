"""旧接口兼容层：把 `METRIC_CATALOG` 从映射表重新派生出来。

**为什么需要它**：指标实现已换成 `maiya_latest` 的引擎（`core/registry.py` 的
`MetricRegistry` + `metrics/service.compute_metric`），但本仓下游（能力矩阵、
控制台、报告、脚本）仍按旧接口 `METRIC_CATALOG`（`MetricSpec` 列表）读指标清单。

**不改他的文件**：他的 `core/registry.py` 只提供 `MetricRegistry`，没有
`METRIC_CATALOG`。所以这里用 `metrics/mapping.py`（语义名 ↔ 本仓编号的翻译层）
派生一份同构的清单，下游 import 改指向本模块即可。

**编号口径**：延续本仓编号（`M1-13` = 越权返回率），与其引擎的语义名
（`acl_violation_rate`）通过 `mapping.py` 双向可达。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..metric_driver.mapping import EXTENDED_METRICS

__all__ = ["METRIC_CATALOG", "MetricSpec", "spec_for_mid"]


@dataclass(frozen=True)
class MetricSpec:
    """与旧接口同构：一条指标的可达前置条件。"""

    mid: str
    name: str
    tier: str
    probes: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ()
    observable: bool = False
    deferred: str = ""

    def requirement_text(self) -> str:
        parts = []
        if self.probes:
            parts.append("探针 " + "/".join(self.probes))
        if self.fields:
            parts.append("字段 " + "/".join(self.fields))
        if self.scopes:
            parts.append("scope " + "/".join(self.scopes))
        return "、".join(parts) or "—"


# 业务层两项：一期不实现，保留编号以便报告对齐
_DEFERRED = {"M3-01", "M3-02"}

# 性能观测量：不在 mapping 里（它们不是计分指标），单独补上
_PERF = (
    MetricSpec("P-01", "query P95 延迟", "P", ("query",), observable=True),
    MetricSpec("P-02", "retrieve P95 延迟", "P", ("retrieve",), observable=True),
    MetricSpec("P-03", "token 成本", "P", ("query",), ("tokens",), observable=True),
)


def _spec_of(item) -> MetricSpec:
    """把 mapping 的一条 `MetricMapping` 转成 `MetricSpec`。"""
    return MetricSpec(
        mid=item.mid,
        name=item.name,
        tier=item.tier,
        probes=tuple(item.probes),
        fields=tuple(getattr(item, "fields", ()) or ()),
        scopes=tuple(getattr(item, "scopes", ()) or ()),
        deferred="一期不实现业务层指标" if item.mid in _DEFERRED else "",
    )


#: 按 mid 去重（一个编号可挂多个语义名，如 M1-06 的实体/关系）
_catalog: dict[str, MetricSpec] = {}
for _item in EXTENDED_METRICS:
    _spec = _spec_of(_item)
    # 同一编号多次出现时，保留首个（名称与探针依赖一致），只补充缺失的 fields
    if _spec.mid in _catalog:
        prev = _catalog[_spec.mid]
        if not prev.fields and _spec.fields:
            _catalog[_spec.mid] = MetricSpec(
                prev.mid, prev.name, prev.tier, prev.probes, _spec.fields,
                prev.scopes, prev.observable, prev.deferred,
            )
        continue
    _catalog[_spec.mid] = _spec

METRIC_CATALOG: tuple[MetricSpec, ...] = tuple(_catalog.values()) + _PERF

# mid 快速索引
_BY_MID = {s.mid: s for s in METRIC_CATALOG}


def spec_for_mid(mid: str) -> MetricSpec:
    """按编号取 spec。

    Raises:
        KeyError: 编号不在清单内。
    """
    return _BY_MID[mid]
