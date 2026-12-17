"""能力协商：capability_manifest → 本次可测指标矩阵，含每项 N/A 的人话原因。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from openkb_eval.probes.errors import DATA_UNAVAILABLE, ProbeError
from openkb_eval.probes.validation import unwrap_envelope, validate_version


@dataclass(frozen=True)
class CapabilityManifest:
    """已校验的声明快照。声明不证明实际行为，也不代表已经获得操作授权。"""

    probes: frozenset[str]
    modes: frozenset[str]
    probe_version: str
    params: dict[str, Any] = field(default_factory=dict)
    audit_scopes_detail: dict[str, frozenset[str]] = field(default_factory=dict)
    stale_sensitive_rule: str | None = None

    def claims_probe(self, probe: str) -> bool:
        # 协议以四探针列清单；声明 inject 同时承诺配套 rollback，仍须运行期验证。
        """判断能力清单是否声明指定探针。

        Args: probe
        Returns: bool。
        Raises: 无额外业务异常。
        Example: manifest.claims_probe("retrieve")
        """
        return probe in self.probes or (probe == "rollback" and "inject" in self.probes)


@dataclass(frozen=True)
class MetricRequirement:
    """由指标目录提供的依赖；这里不维护另一份手工指标执行清单。"""

    metric_code: str
    required_probes: frozenset[str]
    required_params: dict[str, Any] = field(default_factory=dict)
    required_audit_blocks: tuple[str, ...] = ()  # 例如 corpus_stats.document_meta
    requires_acl: bool = False
    allowed_modes: frozenset[str] = frozenset({"blackbox", "greybox", "whitebox"})


@dataclass(frozen=True)
class Measurability:
    metric_code: str
    status: str  # supported / unsupported / unknown，仅判断已声明能力
    reasons: tuple[str, ...]
    required_params: dict[str, Any]


def parse_capability(payload: Mapping[str, Any]) -> CapabilityManifest:
    """兼容旧示例 probe_version_manifest；两种版本字段冲突时拒收。

    audit_scopes_detail 本地约定为 {scope: [block, ...]}，未声明分块时保持 unknown。

    Args: payload
    Returns: CapabilityManifest。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: parse_capability(payload)
    """

    def require(condition: bool, name: str) -> None:
        if not condition:
            raise ProbeError(DATA_UNAVAILABLE, f"能力声明字段不符合约定：{name}")

    require(isinstance(payload, Mapping), "manifest")
    probes, modes = payload.get("probes"), payload.get("modes")
    require(isinstance(probes, list) and all(isinstance(p, str) for p in probes), "probes")
    require(
        isinstance(modes, list) and bool(modes) and all(isinstance(m, str) for m in modes), "modes"
    )
    assert isinstance(probes, list) and isinstance(modes, list)
    require(
        len(set(probes)) == len(probes)
        and set(probes) <= {"query", "retrieve", "inject", "rollback", "audit"},
        "probes",
    )
    require(
        len(set(modes)) == len(modes) and set(modes) <= {"blackbox", "greybox", "whitebox"}, "modes"
    )
    versions = [
        validate_version(payload[key])
        for key in ("probe_version", "probe_version_manifest")
        if key in payload
    ]
    require(bool(versions), "probe_version")
    require(len({tuple((v.split(".") + ["0"])[:3]) for v in versions}) == 1, "conflicting_versions")
    params = payload.get("params", {})
    require(isinstance(params, dict), "params")
    require(
        "retrieve_filters" not in params or type(params["retrieve_filters"]) is bool,
        "params.retrieve_filters",
    )
    require(
        "acl" not in params or isinstance(params["acl"], str) and bool(params["acl"]), "params.acl"
    )
    detail = payload.get("audit_scopes_detail", {})
    require(isinstance(detail, dict), "audit_scopes_detail")
    normalized: dict[str, frozenset[str]] = {}
    for scope, blocks in detail.items():
        require(
            scope
            in {
                "corpus_stats",
                "embedding_version",
                "extraction",
                "capability",
                "acl_model",
                "changelog",
            },
            "audit_scope",
        )
        require(
            isinstance(blocks, list) and all(isinstance(b, str) and bool(b) for b in blocks),
            "audit_blocks",
        )
        normalized[scope] = frozenset(blocks)
    require(not normalized or "audit" in probes, "audit_blocks_without_audit")
    rule = payload.get("stale_sensitive_rule")
    require(rule is None or isinstance(rule, str) and bool(rule), "stale_sensitive_rule")
    return CapabilityManifest(
        frozenset(probes), frozenset(modes), versions[0], dict(params), normalized, rule
    )


def assess_metrics(
    manifest: CapabilityManifest,
    requirements: Sequence[MetricRequirement],
    *,
    mode: str,
) -> list[Measurability]:
    """求依赖与能力交集；unknown 需补能力信息，不能直接认定系统不支持。

    Args: manifest, requirements, mode
    Returns: list[Measurability]。
    Raises: 能力或接入模式无效时抛出 ProbeError。
    Example: assess_metrics(manifest, requirements, mode=mode)
    """
    if mode not in {"blackbox", "greybox", "whitebox"} or mode not in manifest.modes:
        raise ProbeError(3002, "当前接入模式未在适配器能力中声明")
    if len({r.metric_code for r in requirements}) != len(requirements):
        raise ProbeError(1002, "指标依赖条目重复")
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
            elif (
                type(manifest.params[name]) is not type(expected)
                or manifest.params[name] != expected
            ):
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


def parse_capability_envelope(envelope: Mapping[str, Any]) -> CapabilityManifest:
    """校验握手响应包络并提取能力清单。

    Args: envelope
    Returns: CapabilityManifest。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: parse_capability_envelope(envelope)
    """
    data, version = unwrap_envelope("capability", envelope)
    manifest = parse_capability(data)

    def canonical(v: str) -> tuple[str, ...]:
        return tuple((v.split(".") + ["0"])[:3])

    if canonical(version) != canonical(manifest.probe_version):
        raise ProbeError(DATA_UNAVAILABLE, "包络版本与能力声明版本不一致")
    return manifest
