"""计划校验用的「外部目录」抽象（可注入 provider）。

## 为什么需要这一层

设计方案 v3.2 §3.5.1 的 9 项计划校验中，第 3/4/5 项需要知道「外部有什么」：

    ③ Probe 能力   —— 被测系统支持哪些探针      → 对应 probe.capability
    ④ Dataset 引用 —— 有哪些数据集和版本          → 对应 dataset.list
    ⑤ Metric 契约  —— 有哪些可用指标、支持哪些档位 → 对应 metric.list_available

这三个信息目前**还没有真实接口**（见《数据对接清单》§六）。若校验逻辑直接依赖
具体 HTTP 客户端，那么在接口就绪前这项校验就无法实现、也无法测试。

因此这里定义三个 `Protocol`：

- 校验逻辑只依赖协议，不依赖实现；
- 现阶段用 ``StaticCatalog``（测试）与 ``UnavailableCatalog``（保守默认）；
- B 的真实接口就绪后，只需新增一个实现类（如 ``HttpProbeCatalog``），
  ``validator.py`` 一行不改。

## 与设计方案的关系

这里**不新造业务语义**：三个协议的方法签名与返回值，均按《数据对接清单》§3.5 / §3.8 / §3.9
中 A 侧已写定的「期望入参 / 期望返回」设计。真实接口如与本协议有出入，改实现类适配即可。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

# ---------------------------------------------------------------------------
# 协议定义（结构化子类型：实现方无需继承，只要方法签名一致即可替换）
# ---------------------------------------------------------------------------


@runtime_checkable
class ProbeCatalog(Protocol):
    """被测系统支持哪些探针（语义对应 ``probe.capability`` 的 capability_manifest）。"""

    def supported_probes(self) -> frozenset[str]:
        """返回支持的探针类型集合，元素为 ``query`` / ``retrieve`` / ``audit`` 等短名。"""
        ...

    def probe_version(self) -> str:
        """协议版本，如 ``"1.0.0"``；未知时返回空字符串。"""
        ...


@runtime_checkable
class DatasetCatalog(Protocol):
    """可用数据集目录（语义对应 ``dataset.list``）。"""

    def exists(self, dataset_id: str, version: str) -> bool:
        """该数据集版本是否存在。"""
        ...

    def versions_of(self, dataset_id: str) -> frozenset[str]:
        """该数据集有哪些版本；用于校验失败时给出「可修正」的候选。"""
        ...


@runtime_checkable
class MetricCatalog(Protocol):
    """可用指标目录（语义对应 ``metric.list_available``）。"""

    def is_available(self, metric_id: str) -> bool:
        """该指标本轮是否可测。"""
        ...

    def trigger_levels_of(self, metric_id: str) -> frozenset[str]:
        """该指标适用的触发级别集合（``T0``/``T1``/``T2``/``T3``）。"""
        ...


# ---------------------------------------------------------------------------
# 实现一：保守默认（一律「不支持」）
# ---------------------------------------------------------------------------


class UnavailableCatalog:
    """保守默认实现：所有查询一律返回「不支持 / 不存在」。

    适用场景：真实能力清单尚未获取时。注意——把它注入校验器会让**所有**探针/数据集/
    指标引用被判为不支持，因此校验器默认**不注入**（见 ``PlanValidator`` 的 catalog
    参数默认 ``None``），只有调用方明确选择时才启用。

    为什么保留它：当 ``probe.capability`` 明确失败时，协议要求「不得把协商失败当作
    全能力不支持」（§4.4），所以本类**不应**被用作协商失败后的自动降级——由调用方
    显式决定是否采用。
    """

    def supported_probes(self) -> frozenset[str]:
        return frozenset()

    def probe_version(self) -> str:
        return ""

    def exists(self, dataset_id: str, version: str) -> bool:
        return False

    def versions_of(self, dataset_id: str) -> frozenset[str]:
        return frozenset()

    def is_available(self, metric_id: str) -> bool:
        return False

    def trigger_levels_of(self, metric_id: str) -> frozenset[str]:
        return frozenset()


# ---------------------------------------------------------------------------
# 实现二：静态目录（测试与 demo 用）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StaticCatalog:
    """把已知的目录内容直接写死，供测试与 demo 使用。

    一个类同时实现三个协议，避免测试里构造三个对象。

    用法::

        catalog = StaticCatalog(
            probes={"query", "retrieve", "audit"},
            datasets={"QA-D2": {"v2.4.0"}},
            metrics={"recall_cross_domain": {"T2", "T3"}},
        )
    """

    #: 支持的探针短名
    probes: frozenset[str] = field(default_factory=frozenset)
    #: 数据集 ID → 版本集合
    datasets: Mapping[str, frozenset[str]] = field(default_factory=dict)
    #: 指标 ID → 支持的触发级别
    metrics: Mapping[str, frozenset[str]] = field(default_factory=dict)
    #: 协议版本
    version: str = "static-1.0.0"

    # -- ProbeCatalog -----------------------------------------------------

    def supported_probes(self) -> frozenset[str]:
        return self.probes

    def probe_version(self) -> str:
        return self.version

    # -- DatasetCatalog ---------------------------------------------------

    def exists(self, dataset_id: str, version: str) -> bool:
        return version in self.datasets.get(dataset_id, frozenset())

    def versions_of(self, dataset_id: str) -> frozenset[str]:
        return self.datasets.get(dataset_id, frozenset())

    # -- MetricCatalog ----------------------------------------------------

    def is_available(self, metric_id: str) -> bool:
        return metric_id in self.metrics

    def trigger_levels_of(self, metric_id: str) -> frozenset[str]:
        return self.metrics.get(metric_id, frozenset())


# ---------------------------------------------------------------------------
# 便捷构造器
# ---------------------------------------------------------------------------


def static_catalog(
    *,
    probes: Sequence[str] = (),
    datasets: Mapping[str, Sequence[str]] | None = None,
    metrics: Mapping[str, Sequence[str]] | None = None,
    version: str = "static-1.0.0",
) -> StaticCatalog:
    """用普通序列构造 ``StaticCatalog``，省去手写 frozenset。"""
    return StaticCatalog(
        probes=frozenset(probes),
        datasets={k: frozenset(v) for k, v in (datasets or {}).items()},
        metrics={k: frozenset(v) for k, v in (metrics or {}).items()},
        version=version,
    )


__all__ = [
    "DatasetCatalog",
    "MetricCatalog",
    "ProbeCatalog",
    "StaticCatalog",
    "UnavailableCatalog",
    "static_catalog",
]
