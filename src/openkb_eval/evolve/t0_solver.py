"""按指标注册表求解各级触发清单，并校验 T0 的零 LLM 依赖（REQ-F-16）。

依据：
- REQUIREMENTS v1.9 REQ-F-16：「T0 快测范围即 ``trigger_levels`` 含 T0 且不依赖
  评测侧 LLM 的指标集合」，配置不出现手工清单；
- 同条纪律红线：「任何引入 LLM 计算路径的指标不得被授予 T0 归属，配置加载时校验并拒绝」；
- 同条边界：「级别清单求解为空 → 报错中断，不静默放行空跑」。

边界：注册表由指标组维护，本模块**只读求解**，不写入、不新增表。求解结果以
带版本与内容指纹的 :class:`T0Resolution` 返回，调用方可落盘或入库，保证「配置的」
与「实际跑的」可核对。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from openkb_eval.agent_core.agent_settings import DEFAULT_PROJECT_ROOT
from openkb_eval.agent_core.errors import ConfigError

#: 合法触发级别（与 ``TriggerLevel`` 一致，避免循环导入故在此重列）。
KNOWN_LEVELS: tuple[str, ...] = ("T0", "T1", "T2", "T3")

#: 指标后端类型：确定性代码 / 评测侧 LLM 裁判。T0 只允许前者。
BACKEND_DETERMINISTIC = "deterministic"
BACKEND_LLM_JUDGE = "llm_judge"
KNOWN_BACKENDS: tuple[str, ...] = (BACKEND_DETERMINISTIC, BACKEND_LLM_JUDGE)


@dataclass(frozen=True)
class MetricCapability:
    """注册表中与触发求解相关的最小字段集。"""

    metric_id: str
    trigger_levels: frozenset[str]
    backend_type: str

    def __post_init__(self) -> None:
        if not self.metric_id or not self.metric_id.strip():
            raise ConfigError("指标注册表含空 metric_id", error_code="METRIC_REGISTRY_INVALID")
        unknown = set(self.trigger_levels) - set(KNOWN_LEVELS)
        if unknown:
            raise ConfigError(
                f"指标 {self.metric_id} 的 trigger_levels 含未知级别: {sorted(unknown)}",
                error_code="METRIC_REGISTRY_INVALID",
            )
        if self.backend_type not in KNOWN_BACKENDS:
            raise ConfigError(
                f"指标 {self.metric_id} 的 backend_type 非法: {self.backend_type!r}",
                error_code="METRIC_REGISTRY_INVALID",
            )


@dataclass(frozen=True)
class MetricRegistrySnapshot:
    """一次注册表读取结果；只读，不随注册表后续变更而变化。"""

    version: str
    metrics: tuple[MetricCapability, ...] = ()

    def __post_init__(self) -> None:
        ids = [item.metric_id for item in self.metrics]
        if len(ids) != len(set(ids)):
            raise ConfigError("指标注册表含重复 metric_id", error_code="METRIC_REGISTRY_INVALID")

    def find(self, metric_id: str) -> MetricCapability | None:
        return next((item for item in self.metrics if item.metric_id == metric_id), None)

    def levels_of(self, level: str) -> tuple[MetricCapability, ...]:
        return tuple(item for item in self.metrics if level in item.trigger_levels)

    def digest(self) -> str:
        """内容指纹：注册表版本 + 每条指标的分级与后端，用于核对求解批次。"""
        parts = sorted(
            f"{item.metric_id}|{','.join(sorted(item.trigger_levels))}|{item.backend_type}"
            for item in self.metrics
        )
        payload = f"v={self.version}\n" + "\n".join(parts)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class T0Resolution:
    """一次求解结果：各触发级别清单 + 注册表版本与指纹。"""

    registry_version: str
    registry_digest: str
    resolved_at: datetime
    levels: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def t0_metrics(self) -> tuple[str, ...]:
        return tuple(self.levels.get("T0", ()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "registry_version": self.registry_version,
            "registry_digest": self.registry_digest,
            "resolved_at": self.resolved_at.isoformat(),
            "levels": {level: list(ids) for level, ids in self.levels.items()},
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)

    def write_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(), encoding="utf-8")
        return target


def load_registry_from_json(path: str | Path) -> MetricRegistrySnapshot:
    """读取指标注册表 JSON。

    接受两种形态：``{"version": "...", "metrics": [...]}`` 或直接数组。字段名兼容
    ``metric_id`` / ``metric_code`` / ``code`` 与 ``trigger_levels`` / ``backend_type``。
    """
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(
            f"无法读取指标注册表 {source}", error_code="METRIC_REGISTRY_UNREADABLE"
        ) from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"指标注册表 {source} 不是合法 JSON", error_code="METRIC_REGISTRY_INVALID"
        ) from exc

    if isinstance(raw, Mapping):
        version = str(raw.get("version", "unknown"))
        items = raw.get("metrics") or raw.get("items") or []
    else:
        version = "unknown"
        items = raw
    if not isinstance(items, list):
        raise ConfigError("指标注册表的 metrics 必须是数组", error_code="METRIC_REGISTRY_INVALID")

    capabilities: list[MetricCapability] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ConfigError(
                f"指标注册表第 {index} 项必须是对象", error_code="METRIC_REGISTRY_INVALID"
            )
        metric_id = item.get("metric_id") or item.get("metric_code") or item.get("code")
        levels = item.get("trigger_levels")
        backend = item.get("backend_type")
        if not isinstance(metric_id, str) or not metric_id:
            raise ConfigError(
                f"指标注册表第 {index} 项缺少 metric_id", error_code="METRIC_REGISTRY_INVALID"
            )
        if not isinstance(levels, (list, tuple)) or not all(isinstance(x, str) for x in levels):
            raise ConfigError(
                f"指标 {metric_id} 的 trigger_levels 必须是字符串数组",
                error_code="METRIC_REGISTRY_INVALID",
            )
        if not isinstance(backend, str):
            raise ConfigError(
                f"指标 {metric_id} 缺少 backend_type", error_code="METRIC_REGISTRY_INVALID"
            )
        capabilities.append(
            MetricCapability(
                metric_id=metric_id,
                trigger_levels=frozenset(levels),
                backend_type=backend,
            )
        )
    return MetricRegistrySnapshot(version=version, metrics=tuple(capabilities))


def solve_all_levels(
    registry: MetricRegistrySnapshot, *, require_non_empty: bool = True
) -> T0Resolution:
    """求解 T0–T3 四级清单，并在返回前完成两条硬校验。

    1. T0 清单中不得出现 ``llm_judge`` 后端（REQ-F-16 纪律红线）；
    2. 任一启用级别的清单为空即报错（同条「不静默放行空跑」）。
    """
    levels: dict[str, tuple[str, ...]] = {}
    for level in KNOWN_LEVELS:
        levels[level] = tuple(sorted(item.metric_id for item in registry.levels_of(level)))

    # T0 零 LLM 依赖是纪律红线，先于「清单为空」判定：即使别的级别为空，
    # 也要优先报出「谁把 LLM 指标塞进了 T0」这个更具体、更严重的问题。
    llm_in_t0 = [
        item.metric_id
        for item in registry.levels_of("T0")
        if item.backend_type != BACKEND_DETERMINISTIC
    ]
    if llm_in_t0:
        raise ConfigError(
            "T0 清单含评测侧 LLM 依赖指标，拒绝加载: " + ", ".join(sorted(llm_in_t0)),
            error_code="T0_LLM_DEPENDENCY",
        )

    if require_non_empty:
        empty = [level for level in KNOWN_LEVELS if not levels[level]]
        if empty:
            raise ConfigError(
                "触发级别指标清单求解为空，拒绝空跑: " + ", ".join(empty),
                error_code="LEVEL_RESOLUTION_EMPTY",
            )

    return T0Resolution(
        registry_version=registry.version,
        registry_digest=registry.digest(),
        resolved_at=datetime.now(timezone.utc),
        levels=levels,
    )


def solve_level(registry: MetricRegistrySnapshot, level: str) -> tuple[str, ...]:
    """只求解单个级别（不做 LLM 依赖校验；T0 请用 ``solve_all_levels``）。"""
    if level not in KNOWN_LEVELS:
        raise ConfigError(f"未知触发级别: {level}", error_code="LEVEL_UNKNOWN")
    return tuple(sorted(item.metric_id for item in registry.levels_of(level)))


class StaticMetricRegistry:
    """测试/演示用的注册表实现；实现 ``MetricCatalog`` 所需方法。"""

    def __init__(self, snapshot: MetricRegistrySnapshot) -> None:
        self.snapshot = snapshot

    def is_available(self, metric_id: str) -> bool:
        return self.snapshot.find(metric_id) is not None

    def trigger_levels_of(self, metric_id: str) -> frozenset[str]:
        item = self.snapshot.find(metric_id)
        return frozenset(item.trigger_levels) if item is not None else frozenset()


def build_snapshot(items: Iterable[MetricCapability], *, version: str = "static") -> MetricRegistrySnapshot:
    return MetricRegistrySnapshot(version=version, metrics=tuple(items))


def resolve_for_settings(settings: Any) -> T0Resolution | None:
    """按配置在启动阶段求解并校验各级清单。

    - 未配置 ``perception.registry_path`` → 返回 None（注册表接口未就绪时允许启动，
      但此时不得声称已校验）；
    - 配了路径但 ``t0_solve_enabled = false`` → 报错，不允许用开关绕过 T0 校验；
    - 配置了路径且开关开启 → 读表、求解、校验；``llm_judge`` 混入 T0 或清单为空即抛
      ``ConfigError``，由入口转成「配置错误」退出码。
    """
    perception = getattr(settings, "perception", None)
    if perception is None:
        return None
    registry_path = getattr(perception, "registry_path", "") or ""
    if not registry_path:
        return None
    if not getattr(perception, "t0_solve_enabled", True):
        # 配了注册表却关掉求解，等于把「T0 不得含 LLM 依赖」静默关掉。
        # 真不需要 T0 时应当不配 registry_path，而不是留一个能绕过检查的开关。
        raise ConfigError(
            "perception.registry_path 已配置但 t0_solve_enabled=false，会跳过 T0 零 LLM"
            " 依赖校验；若不需要 T0，请清空 registry_path",
            error_code="CONFIG_INVALID",
        )
    # 相对路径按工程根解析：配置里写 config/metrics/... 时，不应依赖启动时的 cwd
    # （从别的目录调 CLI 会读不到表，却把它误报成「注册表不存在」）。
    path = Path(registry_path)
    if not path.is_absolute():
        path = DEFAULT_PROJECT_ROOT / path
    snapshot = load_registry_from_json(path)
    return solve_all_levels(snapshot)


__all__ = [
    "BACKEND_DETERMINISTIC",
    "BACKEND_LLM_JUDGE",
    "KNOWN_BACKENDS",
    "KNOWN_LEVELS",
    "MetricCapability",
    "MetricRegistrySnapshot",
    "StaticMetricRegistry",
    "T0Resolution",
    "build_snapshot",
    "load_registry_from_json",
    "solve_all_levels",
    "solve_level",
]
