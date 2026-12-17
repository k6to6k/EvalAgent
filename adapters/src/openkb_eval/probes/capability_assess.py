"""组员执行器的可达性判定：在本仓的能力对象上实现同一套语义。

他的 ``engine/`` 按 ``parse_capability`` / ``assess_metrics`` / ``MetricRequirement``
判"这项能不能算"，且那些函数绑在他自己的 CapabilityManifest 上（字段 params /
audit_scopes_detail / claims_probe）。本仓 manifest 是另一套（scopes / fields / extra）。

与其把两条能力体系合成一条（会动到探针层与 20 多个调用方），不如把**判定规则**
搬过来、跑在本仓的 manifest 上：规则一样，对象不同。这样他的执行器能用，
本仓的能力协商也不用改。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .capability import CapabilityManifest
from .errors import NOT_SUPPORTED, INVALID_ARGUMENT, ProbeError

__all__ = ["MetricRequirement", "Measurability", "assess_metrics", "parse_capability"]


@dataclass(frozen=True)
class MetricRequirement:
    """指标对被测系统的依赖声明。"""

    metric_code: str
    required_probes: frozenset[str]
    required_params: dict[str, Any] = field(default_factory=dict)
    required_audit_blocks: tuple[str, ...] = ()  # 形如 corpus_stats.document_meta
    requires_acl: bool = False
    allowed_modes: frozenset[str] = frozenset({"blackbox", "greybox", "whitebox"})


@dataclass(frozen=True)
class Measurability:
    """单条指标的可达性结论：supported / unsupported / unknown。"""

    metric_code: str
    status: str
    reasons: tuple[str, ...]
    required_params: dict[str, Any]


def parse_capability(payload: Mapping[str, Any]) -> CapabilityManifest:
    """把原始 capability 响应解析成本仓的 CapabilityManifest。

    符号名沿用组员那份，便于执行器直接调用；解析规则用本仓的（含缺陷记录与
    版本兼容校验），不另立一套。
    """
    if not isinstance(payload, Mapping):
        raise ProbeError(NOT_SUPPORTED, "能力声明不是对象，无法协商")
    return CapabilityManifest.from_payload(dict(payload))


def assess_metrics(
    manifest: CapabilityManifest,
    requirements: Sequence[MetricRequirement],
    *,
    mode: str,
) -> list[Measurability]:
    """求指标依赖与能力的交集。

    ``unknown`` 与 ``unsupported`` 严格区分：前者是"对方没说明"，后者是"对方明确
    不具备"。混为一谈会把能力资料缺项当成能力缺失，报告里就成了误判。

    Args:
        manifest: 本仓解析出的能力清单。
        requirements: 待判定的指标依赖。
        mode: 当前接入模式（blackbox / greybox / whitebox）。

    Returns:
        与 ``requirements`` 同序的可达性结论。

    Raises:
        ProbeError: 模式不在声明范围内（3002），或依赖条目重复（1002）。
    """
    if mode not in {"blackbox", "greybox", "whitebox"} or mode not in manifest.modes:
        raise ProbeError(3002, "当前接入模式未在适配器能力中声明")
    if len({r.metric_code for r in requirements}) != len(requirements):
        raise ProbeError(INVALID_ARGUMENT, "指标依赖条目重复")

    result: list[Measurability] = []
    for requirement in requirements:
        missing: list[str] = []
        unknown: list[str] = []
        if mode not in requirement.allowed_modes:
            missing.append("当前模式不适用于该指标")
        for probe in sorted(requirement.required_probes):
            if not manifest.claims_probe(probe):
                missing.append(f"未声明 {probe} 探针")
        for name, expected in requirement.required_params.items():
            if name not in manifest.params:
                unknown.append(f"未说明参数能力 {name}")
            elif (type(manifest.params[name]) is not type(expected)
                  or manifest.params[name] != expected):
                missing.append(f"不满足参数能力 {name}")
        if requirement.requires_acl:
            acl = manifest.params.get("acl")
            if acl is None:
                unknown.append("未说明 ACL 能力")
            elif acl == "none":
                missing.append("系统声明无 ACL 能力")
        for path in requirement.required_audit_blocks:
            scope, _, block = path.partition(".")
            if not manifest.claims_probe("audit"):
                missing.append("未声明 audit 探针")
            elif scope not in manifest.audit_scopes_detail:
                unknown.append(f"未说明 audit 分块 {path}")
            elif block and block not in manifest.audit_scopes_detail[scope]:
                missing.append(f"未开放 audit 分块 {path}")
        result.append(
            Measurability(
                requirement.metric_code,
                "unsupported" if missing else "unknown" if unknown else "supported",
                tuple(missing + unknown),
                dict(requirement.required_params),
            )
        )
    return result
