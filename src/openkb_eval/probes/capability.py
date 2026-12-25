"""能力协商（capability manifest）与"能力 → 可达指标"矩阵。

契约依据：
  * §5.2.5 capability 是探针调用与指标矩阵生成的**唯一依据**；`probes` 缺失 ⇒ 按空能力集处理。
  * §5.4.1 三种接入模式：blackbox（query+retrieve）/ greybox（+ audit 部分 scope）/ whitebox（全部）。
  * §5.4.2 能力矩阵到可达指标的映射：**不可达项禁止输出任何估计值或默认值**，
    必须连同缺失的探针或字段一并列出原因。

这张矩阵是"能不能算"的唯一判据：指标引擎拿到 `CapabilityManifest` 后只允许算 `reachable` 里的项，
其余一律标 N/A 并带上 `na_reasons` 里的原文。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ..core.errors import NotSupported, VersionIncompatible
from ..core.registry import default_registry
from ..core.registry_compat import METRIC_CATALOG as LEGACY_METRIC_CATALOG
from ..core.registry_compat import MetricSpec
from ..metric_driver.mapping import EXTENDED_METRICS, mid_for


def _canonical_catalog() -> tuple[MetricSpec, ...]:
    """36 个 metric code 的权威能力视图；旧 MID 只作为映射来源。"""
    legacy = {spec.mid: spec for spec in LEGACY_METRIC_CATALOG}
    names = {item.semantic: item.display_name for item in EXTENDED_METRICS}
    out: list[MetricSpec] = []
    for entry in default_registry().entries:
        mid = mid_for(entry.code)
        if mid is None or mid not in legacy:
            raise ValueError(f"metric {entry.code!r} 缺少 legacy 能力映射")
        old = legacy[mid]
        out.append(MetricSpec(
            mid=entry.code, name=names.get(entry.code, old.name), tier=old.tier,
            probes=old.probes, fields=old.fields, scopes=old.scopes,
            observable=old.observable, deferred=old.deferred,
        ))
    return tuple(out)


METRIC_CATALOG: tuple[MetricSpec, ...] = _canonical_catalog()
LEGACY_CATALOG: tuple[MetricSpec, ...] = LEGACY_METRIC_CATALOG

PROBE_SET: frozenset[str] = frozenset({"query", "retrieve", "inject", "rollback", "audit"})
MODE_SET: frozenset[str] = frozenset({"blackbox", "greybox", "whitebox"})

# 接入模式 → 允许的探针。**模式是硬门，不是标签**：不在集合里的探针，
# 即使配置了端点也不得调用（探针层抛 3002），能力清单也要把它裁掉。
# 这样同一份 yaml 只改 modes，可达指标数就会变：5 / 7 / 9。
MODE_PROBES: dict[str, frozenset[str]] = {
    "blackbox": frozenset({"query", "retrieve"}),
    "greybox": frozenset({"query", "retrieve", "audit"}),
    "whitebox": frozenset({"query", "retrieve", "audit", "inject", "rollback"}),
}
# 模式允许的 audit scope；None = 不限制（白盒才配拿全部审计面）
MODE_AUDIT_SCOPES: dict[str, frozenset[str] | None] = {
    "blackbox": frozenset(),
    # embedding_version 是只读的向量模型指纹，不需要写权限，归灰盒。
    # 白盒与灰盒的界线是"能否往被测库里写东西"（inject/rollback），
    # 不是"信息是否敏感"——把它划给白盒会白白埋掉 M1-16。
    "greybox": frozenset({"corpus_stats", "changelog", "embedding_version"}),
    "whitebox": None,
}


def mode_probes(mode: str) -> frozenset[str]:
    """某模式允许的探针集合。未声明的模式按最严的 blackbox 处理。"""
    return MODE_PROBES.get(str(mode or "").strip().lower(), MODE_PROBES["blackbox"])


def mode_allows(mode: str, probe: str) -> bool:
    return str(probe) in mode_probes(mode)


def mode_scopes(mode: str, declared: Iterable[str]) -> list[str]:
    """按模式裁剪 audit scope：灰盒只放行部分 scope，黑盒一个都不给。"""
    allowed = MODE_AUDIT_SCOPES.get(str(mode or "").strip().lower(), frozenset())
    items = [str(s) for s in declared]
    if allowed is None:
        return items
    return [s for s in items if s in allowed]
SCOPE_SET: frozenset[str] = frozenset(
    {"corpus_stats", "embedding_version", "acl_model", "changelog", "capability", "extraction",
     "acl_detail", "documents", "digests"}
)
# 协议 v1.3 的 params 键 → 旧 fields 键（两种形状都接受，统一折进 fields 供指标门禁使用）
_PARAM_TO_FIELD = {"retrieve_filters": "filters", "query_tokens": "tokens", "acl": "acl_label"}
PROBE_VERSION = "1.0.0"

_MODE_ALIASES = {
    "whitebox": "whitebox", "white_box": "whitebox", "white-box": "whitebox", "white": "whitebox",
    "greybox": "greybox", "grey_box": "greybox", "grey-box": "greybox", "graybox": "greybox",
    "blackbox": "blackbox",
    "black_box": "blackbox", "black-box": "blackbox", "black": "blackbox",
}


def _normalize_modes(modes: Iterable[Any]) -> tuple[list[str], list[str]]:
    out: list[str] = []
    bad: list[str] = []
    for raw in modes or []:
        key = str(raw).strip().lower()
        mapped = _MODE_ALIASES.get(key)
        if mapped is None:
            bad.append(str(raw))
            continue
        if mapped not in out:
            out.append(mapped)
    return out, bad


@dataclass
class CapabilityManifest:
    """被测系统的能力清单。字段取值域照 §5.2.5③。"""

    probes: list[str] = field(default_factory=list)
    modes: list[str] = field(default_factory=list)
    probe_version: str = PROBE_VERSION
    scopes: list[str] = field(default_factory=list)
    fields: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)
    defects: list[dict] = field(default_factory=list)
    source: str = "probe_endpoint"

    # ------------------------------------------------------------ 构造
    @classmethod
    def from_payload(cls, data: dict, *, source: str = "probe_endpoint") -> CapabilityManifest:
        if not isinstance(data, dict):
            raise VersionIncompatible("capability 响应不是对象，无法协商能力",
                                      probe_name="capability", detail={"type": type(data).__name__})
        defects: list[dict] = []
        raw_probes = data.get("probes")
        if raw_probes is None:
            # §5.2.5⑥：probes 缺失 ⇒ 默认 NOT_SUPPORTED，按空能力集处理
            defects.append({"kind": "missing_probes", "note": "capability 缺 probes 字段，按空能力集处理"})
            raw_probes = []
        if not isinstance(raw_probes, (list, tuple)):
            defects.append({"kind": "invalid_probes", "note": f"probes 类型异常：{type(raw_probes).__name__}"})
            raw_probes = []
        probes: list[str] = []
        for raw in raw_probes:
            name = str(raw).strip().lower()
            if name not in PROBE_SET:
                defects.append({"kind": "unknown_probe", "note": f"capability 声明了未知探针 {raw!r}"})
                continue
            if name not in probes:
                probes.append(name)

        modes, bad_modes = _normalize_modes(data.get("modes") or [])
        if bad_modes:
            defects.append({"kind": "unknown_mode", "note": f"modes 含未知取值 {bad_modes}"})

        scopes: list[str] = []
        raw_scopes = data.get("scopes")
        if not raw_scopes and isinstance(data.get("audit_scopes_detail"), dict):
            # 只认"已实现"的 scope；未实现的（如 extraction）不进能力集
            raw_scopes = [name for name, item in data["audit_scopes_detail"].items()
                          if not isinstance(item, dict) or item.get("implemented", True)]
        for raw in raw_scopes or []:
            name = str(raw).strip().lower()
            if name not in SCOPE_SET:
                defects.append({"kind": "unknown_scope", "note": f"scopes 含未知取值 {raw!r}"})
                continue
            if name not in scopes:
                scopes.append(name)

        version = str(data.get("probe_version") or "")
        if not version and isinstance(data.get("probe_version_manifest"), dict):
            version = str(data["probe_version_manifest"].get("probe_version") or "")
        if not version:
            defects.append({"kind": "missing_probe_version", "note": "capability 缺 probe_version"})
        elif not version_compatible(version, PROBE_VERSION):
            raise VersionIncompatible(
                f"capability 报告的协议版本 {version!r} 与客户端 {PROBE_VERSION!r} 主版本不兼容",
                probe_name="capability", detail={"expected": PROBE_VERSION, "received": version},
            )

        fields = data.get("fields")
        if fields is not None and not isinstance(fields, dict):
            defects.append({"kind": "invalid_fields", "note": "fields 不是对象，忽略"})
            fields = {}
        fields = dict(fields or {})
        params = data.get("params")
        # 原始 params 也要留一份：指标层按 ``manifest.params["acl"]`` 判越权能不能做，
        # 只把它摊进 fields 会让那个读取口永远拿到空字典（[本仓改动]）。
        raw_params = dict(params) if isinstance(params, dict) else {}
        if isinstance(params, dict):
            for key, value in params.items():
                name = _PARAM_TO_FIELD.get(key, key)
                if name in fields:
                    continue
                if name == "acl_label":
                    fields[name] = (str(value).strip().lower() == "label"
                                    if isinstance(value, str) else bool(value))
                else:
                    fields[name] = value
        extra = {k: v for k, v in data.items()
                 if k not in {"probes", "modes", "probe_version", "scopes", "fields", "params"}}
        if raw_params:
            extra["params"] = raw_params
        return cls(probes=probes, modes=modes, probe_version=version or PROBE_VERSION,
                   scopes=scopes, fields=fields, extra=extra,
                   defects=defects, source=source)

    @classmethod
    def from_config(cls, *, probes: Iterable[str], modes: Iterable[str],
                    scopes: Iterable[str] = (), fields: dict | None = None,
                    params: dict | None = None,
                    probe_version: str = PROBE_VERSION, name: str = "") -> CapabilityManifest:
        """适配器自带清单（黑盒被测方不实现 /probe/v1，能力面由适配器声明，§5.4.3）。

        ``params`` 是参数级能力（``acl`` 三态、``retrieve_filters`` …）。缺它，
        指标层就判不了"能不能做越权/带过滤检索"——只能报"未说明 ACL 能力"，
        于是把"系统有这个能力"误报成"没声明"。所以远端能力响应里的 params
        必须原样落进清单（见 :attr:`params`）。
        """
        manifest = cls.from_payload({
            "probes": list(probes), "modes": list(modes), "probe_version": probe_version,
            "scopes": list(scopes), "fields": dict(fields or {}),
            **({"params": dict(params or {})} if params else {}),
            **({"name": name} if name else {}),
        }, source="adapter_config")
        return manifest

    # ------------------------------------------------------------ 查询
    def supports(self, probe: str) -> bool:
        return probe in self.probes

    # ------------------------------------------------- 兼容组员 manifest 的读法
    # 他的执行器按 manifest.params / audit_scopes_detail / claims_probe 判可达性。
    # 本仓的 manifest 把未识别的键收在 extra 里，这里按同一语义暴露成属性，
    # 免得为了一处读法再维护第二份能力对象。
    @property
    def params(self) -> dict[str, Any]:
        value = self.extra.get("params")
        return value if isinstance(value, dict) else {}

    @property
    def audit_scopes_detail(self) -> dict[str, Any]:
        value = self.extra.get("audit_scopes_detail")
        return value if isinstance(value, dict) else {}

    def claims_probe(self, probe: str) -> bool:
        """与 supports 同义；组员的执行器用这个名。"""
        return self.supports(probe)

    @property
    def mode(self) -> str:
        """当前接入模式（取第一个）。空 = 未声明，门控按 blackbox 兜底。"""
        return self.modes[0] if self.modes else ""

    def has_field(self, name: str) -> bool:
        value = self.fields.get(name)
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        # "estimated" / "bm25_only" 这类取值也算"字段存在"，由指标侧决定能不能用
        return bool(value)

    def missing_scopes(self, scopes: Iterable[str]) -> list[str]:
        return [s for s in scopes if s not in self.scopes]

    # ------------------------------------------------------------ 可达指标
    def metrics(self) -> tuple[list[str], dict[str, str]]:
        """返回 (可达指标, {不可达指标: 原因})。原因文本直接进报告，不允许缺项。"""
        reachable: list[str] = []
        na: dict[str, str] = {}
        for spec in METRIC_CATALOG:
            reason = self._na_reason(spec)
            if reason is None:
                reachable.append(spec.mid)
            else:
                na[spec.mid] = reason
        return reachable, na

    def _na_reason(self, spec: MetricSpec) -> str | None:
        if spec.deferred:
            return spec.deferred
        if spec.observable:
            return "性能观测量，只进观测日志，不构成指标（G-12：永不着灯）"
        missing = [p for p in spec.probes if p not in self.probes]
        if missing:
            return f"缺 {'/'.join(missing)} 探针"
        missing_fields = [f for f in spec.fields if not self.has_field(f)]
        if missing_fields:
            return f"缺 {'/'.join(missing_fields)} 字段（被测方未提供）"
        missing_scopes = self.missing_scopes(spec.scopes)
        if missing_scopes:
            return f"缺 {'/'.join(missing_scopes)} scope（audit 未授权或未实现）"
        return None

    # ------------------------------------------------------------ 一致性
    def consistency_defects(self) -> list[dict]:
        """清单自身的矛盾：声明了 inject 却没有 rollback（零残留红线不可能满足）等。"""
        out = list(self.defects)
        if self.modes:
            allowed = mode_probes(self.mode)
            extra = [p for p in self.probes if p not in allowed]
            if extra:
                out.append({"kind": "mode_probe_mismatch",
                            "note": f"声明模式 {self.mode} 不允许探针 {extra}："
                                    f"该模式只允许 {sorted(allowed)}"})
        if "inject" in self.probes and "rollback" not in self.probes:
            out.append({"kind": "inject_without_rollback",
                        "note": "声明 inject 但未声明 rollback：无法保证零残留，注入类指标必须 N/A"})
        if "rollback" in self.probes and "inject" not in self.probes:
            out.append({"kind": "rollback_without_inject",
                        "note": "声明 rollback 但无 inject：能力面自相矛盾"})
        if self.scopes and "audit" not in self.probes:
            out.append({"kind": "scopes_without_audit",
                        "note": "声明了 audit scope 但未声明 audit 探针"})
        if "audit" in self.probes and not self.scopes:
            out.append({"kind": "audit_without_scopes",
                        "note": "声明 audit 但未声明任何 scope：audit 只能返回全 null"})
        return out

    def to_dict(self) -> dict:
        reachable, na = self.metrics()
        return {
            "probes": list(self.probes),
            "modes": list(self.modes),
            "probe_version": self.probe_version,
            "scopes": list(self.scopes),
            "fields": dict(self.fields),
            # 顶层带一份原始 params：序列化必须能往返（from_payload 只认顶层 params），
            # 否则经 to_dict → parse_capability 一圈回来，"acl 三态"就丢了。
            "params": dict(self.params),
            "extra": dict(self.extra),
            "source": self.source,
            "reachable_metrics": reachable,
            "na_metrics": na,
            "defects": self.consistency_defects(),
        }


def version_compatible(got: str, expected: str = PROBE_VERSION) -> bool:
    """主版本相同即兼容（§5.2.1⑤ / 任务书「协议主版本不兼容使用 1003」）。"""
    try:
        return int(str(got).split(".")[0]) == int(str(expected).split(".")[0])
    except (TypeError, ValueError):
        return False


def require(manifest: CapabilityManifest, probe: str) -> None:
    """探针不可用就抛 1004（而不是空结果）——空结果会被误判成"系统答不出来"。"""
    if not manifest.supports(probe):
        raise NotSupported(
            f"被测系统未声明 {probe} 探针（capability.probes={manifest.probes}）",
            probe_name=probe,
            detail={"probes": manifest.probes},
        )
