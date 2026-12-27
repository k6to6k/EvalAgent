"""EvalAgent 运行配置的加载与解析（单文件 YAML）。

优先级（高 → 低）：显式传参 > ``config/agent.yaml`` > 环境变量 > 内置默认。

设计约束：
- 本模块只负责「读文件 + 校验 + 给出冻结配置对象」，不装配阶段、不发请求。
- 密钥只存环境变量名（``llm.api_key_env``），文件里不出现真实 Key。
- 调用上限三态：``None`` = 按触发级别默认，``0`` = 明确不限，``>0`` = 硬上限。
- 配置缺失时回落内置默认并允许运行；配置非法时抛 ``ConfigError``，不静默放行。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

import yaml

from openkb_eval.agent_core.errors import ConfigError

#: 环境变量层（仅在配置文件未显式给出该键时生效）。
ENV_LLM_CALL_LIMIT = "OPENKB_EVALAGENT_LLM_CALL_LIMIT"
ENV_TOKEN_BUDGET = "OPENKB_EVALAGENT_LLM_TOKEN_BUDGET"
ENV_WARN_RATIO = "OPENKB_EVALAGENT_LLM_WARN_RATIO"
ENV_PLAN_VALIDATION_LIMIT = "OPENKB_EVALAGENT_LLM_PLAN_VALIDATION_LIMIT"
#: 以下三项沿用 ``core/config.py`` 已声明的变量名，避免同一配置两套环境变量。
ENV_BASE_URL = "OPENKB_EVALAGENT_LLM_BASE_URL"
ENV_MODEL = "OPENKB_EVALAGENT_LLM_MODEL"
ENV_TIMEOUT_S = "OPENKB_EVALAGENT_LLM_TIMEOUT_S"
ENV_MAX_RETRIES = "OPENKB_EVALAGENT_LLM_MAX_RETRIES"
#: 服务地址（probe/metric/dataset）可由环境变量注入，不写死 yaml（换评测环境只改 .env）。
ENV_PROBE_BASE_URL = "OPENKB_EVALAGENT_PROBE_BASE_URL"
ENV_METRIC_BASE_URL = "OPENKB_EVALAGENT_METRIC_BASE_URL"
ENV_DATASET_BASE_URL = "OPENKB_EVALAGENT_DATASET_BASE_URL"

#: 环境变量名规则（POSIX 风格）。用于拒绝把真实密钥误写进配置文件。
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: 各触发级别的默认调用上限（按次数）。
#:
#: 只有 T2 的 40 次在需求/设计方案中有明确出处；T1/T3 未给出数值，若填 0 会被
#: 解释为「明确不限」，等于让未定义级别失去预算保护，因此也沿用 40 作为临时默认
#: （实施建议，可配置）。T0 是零评测侧 LLM 级别，没有可用次数，固定为 0；调用方
#: 必须把它解释为「禁止调用」，不能用三态里的「0 = 不限」。
DEFAULT_CALL_LIMIT_BY_LEVEL: dict[str, int] = {"T0": 0, "T1": 40, "T2": 40, "T3": 40}

#: 未在级别表中出现的触发级别所用默认值。
DEFAULT_CALL_LIMIT = 40

#: 根因四类为需求固定分类，配置只能填写，不得新增或改名（REQ-F-07）。
FIXED_ROOT_CAUSE_CLASSES: tuple[str, ...] = ("DATA", "RETRIEVAL", "EXTRACTION", "CONFIG_PROMPT")

#: 内置默认值：全部可被配置文件覆盖，代码里不写死业务阈值。
DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG_PATH = DEFAULT_PROJECT_ROOT / "config" / "agent.yaml"


@dataclass(frozen=True)
class LLMSettings:
    base_url: str = ""
    model: str = ""
    api_key_env: str = "OPENKB_EVALAGENT_LLM_API_KEY"
    timeout_s: float = 60.0
    max_retries: int = 0
    max_output_tokens: int = 0
    output_token_field: str = "max_tokens"
    #: None = 按级别默认；0 = 不限；>0 = 硬上限
    call_limit: int | None = None


@dataclass(frozen=True)
class BudgetSettings:
    token_budget: int = 0
    warn_ratio: float = 0.9
    plan_validation_limit: int = 2


@dataclass(frozen=True)
class PerceptionSettings:
    changelog_mode: str = "context_only"
    rules_path: str = "config/rules/example_rules.yaml"
    default_window: int = 2
    t0_solve_enabled: bool = True
    #: 指标注册表快照（JSON）。空 = 接口未就绪，本组不做求解校验。
    registry_path: str = ""
    escalation_rules: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class PlanningSettings:
    max_probe_steps: int | None = None
    #: 与 ``evolve/validator.py`` / ``stages/planning_prompt.py`` 既有常量一致。
    #: ``dataset.sample`` 属于「不注册的能力」（见 mock_tools 的禁用清单），
    #: 不是「注册了但禁止调用」，因此不放进本项，避免两类语义混在一起。
    forbidden_tool_prefixes: tuple[str, ...] = (
        "metric.write", "dataset.write", "report.override",
    )


@dataclass(frozen=True)
class ActionSettings:
    max_attempts: int = 1
    retry_delay_ms: int = 0
    #: 重试等待上限；``max_attempts > 1`` 时必填（与 ``ActionExecutionPolicy`` 的约束一致）。
    max_retry_delay_ms: int | None = None
    inject_enabled: bool = False


@dataclass(frozen=True)
class AttributionSettings:
    model: str = ""
    root_cause_classes: tuple[str, ...] = ("DATA", "RETRIEVAL", "EXTRACTION", "CONFIG_PROMPT")
    prompt_version: str = "v1"


@dataclass(frozen=True)
class Approver:
    name: str
    role: str


@dataclass(frozen=True)
class EvolutionSettings:
    approvers: tuple[Approver, ...] = ()
    observation_periods: int = 2
    on_gain_missed: str = "mark_ineffective"
    auto_rollback: bool = False


@dataclass(frozen=True)
class ProbeServiceSettings:
    base_url: str = ""
    token_env: str = "OPENKB_EVALAGENT_PROBE_TOKEN"
    timeout_s: float = 30.0
    #: 注入专用令牌的环境变量名（与普通探针令牌分离；为空或不设值 = 未提供 → 禁止 inject）。
    inject_token_env: str = "OPENKB_EVAL_INJECT_AUTH_TOKEN"
    #: Optional knowledge-base routing name.  Empty means "no explicit kb";
    #: the target system is verified separately (FastGPT needs no kb binding).
    kb: str = ""


@dataclass(frozen=True)
class DatasetServiceSettings:
    base_url: str = ""
    token_env: str = ""
    timeout_s: float = 5.0


@dataclass(frozen=True)
class MetricServiceSettings:
    base_url: str = ""
    token_env: str = "OPENKB_EVALAGENT_METRIC_TOKEN"
    timeout_s: float = 10.0
    poll_start_s: float = 2.0
    poll_max_s: float = 10.0
    total_timeout_s: float = 900.0
    judge_timeout_s: float = 60.0
    max_retries: int = 3
    #: 指标注册表快照 JSON；空 = 未配置（真实联调会明确拒绝）。
    registry_path: str = ""
    #: 指标口径文件 JSON（公式/来源/依赖探针）；空 = 不登记 metric_definition。
    definitions_path: str = ""


@dataclass(frozen=True)
class ServiceSettings:
    """真实联调服务配置（URL/标识在配置文件，密钥只写环境变量名）。"""

    target: str = ""
    adapter_id: str = ""
    workspace_id: str = ""
    track: str = "PRIVATE"
    adapter_mode: str = "blackbox"
    #: 与指标计算共用的主项目适配器配置（如 adapters/fg-whitebox/adapter.yaml）。
    #: 为空时兼容旧的 Agent Probe HTTP 服务路径。
    adapter_config: str = ""
    probe: ProbeServiceSettings = field(default_factory=ProbeServiceSettings)
    dataset: DatasetServiceSettings = field(default_factory=DatasetServiceSettings)
    metric: MetricServiceSettings = field(default_factory=MetricServiceSettings)
    sampling: dict[str, Any] = field(default_factory=dict)
    history_db: str = ""
    history_run_code: str = ""
    probe_evidence_dir: str = ""
    #: 允许的提案目标 (proposal_type, target_component)，由配置显式授权。
    authorized_targets: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class PathSettings:
    incident_db: str = ""
    run_db: str = ""
    results_dir: str = "./results"


@dataclass(frozen=True)
class AgentSettings:
    version: int = 1
    llm: LLMSettings = field(default_factory=LLMSettings)
    budget: BudgetSettings = field(default_factory=BudgetSettings)
    perception: PerceptionSettings = field(default_factory=PerceptionSettings)
    planning: PlanningSettings = field(default_factory=PlanningSettings)
    action: ActionSettings = field(default_factory=ActionSettings)
    attribution: AttributionSettings = field(default_factory=AttributionSettings)
    evolution: EvolutionSettings = field(default_factory=EvolutionSettings)
    paths: PathSettings = field(default_factory=PathSettings)
    services: ServiceSettings = field(default_factory=ServiceSettings)

    def resolve_call_limit(self, level: str, explicit: int | None = None) -> int:
        """按「显式传参 > 配置 > 级别默认」求本循环的调用次数上限。

        ``0`` 始终表示「明确不限」，不会被级别默认值覆盖。
        T0 例外：它不启动诊断闭环、不允许任何评测侧 LLM，任何来源的限额都归零
        （调用方据此切换到「禁止调用」闸门，而不是解释成「不限」）。
        """
        if level == "T0":
            return 0
        if explicit is not None:
            _ensure_non_negative(explicit, "llm_call_limit")
            return explicit
        if self.llm.call_limit is not None:
            _ensure_non_negative(self.llm.call_limit, "llm.call_limit")
            return self.llm.call_limit
        return DEFAULT_CALL_LIMIT_BY_LEVEL.get(level, DEFAULT_CALL_LIMIT)


def _ensure_non_negative(value: int, name: str) -> None:
    if value < 0:
        raise ConfigError(f"{name} 不得为负", error_code="CONFIG_INVALID")


def _get(section: Mapping[str, Any], key: str, default: Any, where: str) -> Any:
    value = section.get(key, default)
    return value


def _as_mapping(raw: Any, name: str) -> Mapping[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{name} 必须是对象", error_code="CONFIG_INVALID")
    return raw


def _as_int(raw: Any, name: str, *, allow_none: bool = False) -> int | None:
    if raw is None:
        if allow_none:
            return None
        raise ConfigError(f"{name} 不能为空", error_code="CONFIG_INVALID")
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(f"{name} 必须是整数", error_code="CONFIG_INVALID")
    if raw < 0:
        raise ConfigError(f"{name} 不得为负", error_code="CONFIG_INVALID")
    return raw


def _as_float(raw: Any, name: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(f"{name} 必须是数字", error_code="CONFIG_INVALID")
    if raw <= 0:
        raise ConfigError(f"{name} 必须大于 0", error_code="CONFIG_INVALID")
    return float(raw)


def _as_bool(raw: Any, name: str) -> bool:
    """只接受真正的布尔值。

    不用 ``bool(raw)``：YAML 里写成字符串 ``"false"`` 时 ``bool()`` 会得到 ``True``，
    让「关闭注入」这类安全开关被静默反转。
    """
    if not isinstance(raw, bool):
        raise ConfigError(f"{name} 必须是布尔值", error_code="CONFIG_INVALID")
    return raw


def _as_str(raw: Any, name: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ConfigError(f"{name} 必须是字符串", error_code="CONFIG_INVALID")
    return raw.strip()


def _as_str_tuple(raw: Any, name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ConfigError(f"{name} 必须是数组", error_code="CONFIG_INVALID")
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ConfigError(f"{name} 的元素必须是字符串", error_code="CONFIG_INVALID")
        result.append(item)
    return tuple(result)


def _parse_approvers(raw: Any) -> tuple[Approver, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ConfigError("evolution.approval.approvers 必须是数组", error_code="CONFIG_INVALID")
    result: list[Approver] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ConfigError(
                f"evolution.approval.approvers[{index}] 必须是对象", error_code="CONFIG_INVALID"
            )
        name = _as_str(item.get("name"), f"approvers[{index}].name")
        role = _as_str(item.get("role"), f"approvers[{index}].role")
        if not name or not role:
            raise ConfigError(
                f"evolution.approval.approvers[{index}] 必须同时提供 name 与 role",
                error_code="CONFIG_INVALID",
            )
        result.append(Approver(name=name, role=role))
    return tuple(result)


def _as_env_name(raw: Any, name: str, default: str = "") -> str:
    if raw is None:
        return default
    value = _as_str(raw, name)
    if not value:
        return ""
    if not _ENV_NAME_RE.fullmatch(value):
        raise ConfigError(
            f"{name} 必须是环境变量名（只允许字母/数字/下划线，且不以数字开头）；"
            "真实密钥请写入环境变量，不要写进配置文件",
            error_code="CONFIG_SECRET_INLINE",
        )
    return value


def _parse_sampling(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigError("services.metric.sampling 必须是对象", error_code="CONFIG_INVALID")
    unknown = set(raw) - {"strategy", "count", "seed"}
    if unknown:
        raise ConfigError(
            f"services.metric.sampling 含未支持字段: {sorted(unknown)}",
            error_code="CONFIG_INVALID",
        )
    strategy = _as_str(raw.get("strategy"), "services.metric.sampling.strategy")
    if strategy not in {"all", "first", "random"}:
        raise ConfigError(
            "services.metric.sampling.strategy 只能是 all / first / random",
            error_code="CONFIG_INVALID",
        )
    result: dict[str, Any] = {"strategy": strategy}
    if strategy == "all":
        if "count" in raw or "seed" in raw:
            raise ConfigError(
                "services.metric.sampling.strategy=all 时不能配置 count/seed",
                error_code="CONFIG_INVALID",
            )
        return result
    count = raw.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ConfigError(
            "services.metric.sampling.count 必须是正整数", error_code="CONFIG_INVALID"
        )
    result["count"] = count
    if "seed" in raw:
        seed = raw.get("seed")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ConfigError("services.metric.sampling.seed 必须是整数", error_code="CONFIG_INVALID")
        result["seed"] = seed
    return result


def _parse_services(raw: Any) -> ServiceSettings:
    services_raw = _as_mapping(raw, "services")
    probe_raw = _as_mapping(services_raw.get("probe"), "services.probe")
    dataset_raw = _as_mapping(services_raw.get("dataset"), "services.dataset")
    metric_raw = _as_mapping(services_raw.get("metric"), "services.metric")
    history_raw = _as_mapping(services_raw.get("history"), "services.history")

    target = _as_str(services_raw.get("target"), "services.target")
    adapter_id = _as_str(services_raw.get("adapter_id"), "services.adapter_id")
    workspace_id = _as_str(services_raw.get("workspace_id"), "services.workspace_id")
    track = _as_str(services_raw.get("track"), "services.track") or "PRIVATE"
    if track not in {"PUBLIC", "PRIVATE"}:
        raise ConfigError("services.track 只能是 PUBLIC / PRIVATE", error_code="CONFIG_INVALID")
    adapter_mode = _as_str(services_raw.get("adapter_mode"), "services.adapter_mode") or "blackbox"
    adapter_config = _as_str(services_raw.get("adapter_config"), "services.adapter_config")
    if adapter_mode not in {"blackbox", "greybox", "whitebox"}:
        raise ConfigError(
            "services.adapter_mode 只能是 blackbox / greybox / whitebox",
            error_code="CONFIG_INVALID",
        )

    probe = ProbeServiceSettings(
        base_url=_as_str(probe_raw.get("base_url"), "services.probe.base_url"),
        token_env=_as_env_name(
            probe_raw.get("token_env"), "services.probe.token_env",
            "OPENKB_EVALAGENT_PROBE_TOKEN",
        ),
        inject_token_env=_as_env_name(
            probe_raw.get("inject_token_env"), "services.probe.inject_token_env",
            "OPENKB_EVAL_INJECT_AUTH_TOKEN",
        ),
        timeout_s=_as_float(
            _get(probe_raw, "timeout_s", 30.0, "services.probe.timeout_s"),
            "services.probe.timeout_s",
        ),
        kb=_as_str(probe_raw.get("kb"), "services.probe.kb"),
    )
    dataset = DatasetServiceSettings(
        base_url=_as_str(dataset_raw.get("base_url"), "services.dataset.base_url"),
        token_env=_as_env_name(dataset_raw.get("token_env"), "services.dataset.token_env", ""),
        timeout_s=_as_float(
            _get(dataset_raw, "timeout_s", 5.0, "services.dataset.timeout_s"),
            "services.dataset.timeout_s",
        ),
    )
    poll_start = _as_float(
        _get(metric_raw, "poll_start_s", 2.0, "services.metric.poll_start_s"),
        "services.metric.poll_start_s",
    )
    poll_max = _as_float(
        _get(metric_raw, "poll_max_s", 10.0, "services.metric.poll_max_s"),
        "services.metric.poll_max_s",
    )
    if poll_max < poll_start:
        raise ConfigError(
            "services.metric.poll_max_s 不得小于 poll_start_s", error_code="CONFIG_INVALID"
        )
    max_retries = _as_int(
        _get(metric_raw, "max_retries", 3, "services.metric.max_retries"),
        "services.metric.max_retries",
    )
    if not 0 <= max_retries <= 3:
        raise ConfigError(
            "services.metric.max_retries 必须在 0 至 3 之间", error_code="CONFIG_INVALID"
        )
    metric = MetricServiceSettings(
        base_url=_as_str(metric_raw.get("base_url"), "services.metric.base_url"),
        registry_path=_as_str(
            metric_raw.get("registry_path"), "services.metric.registry_path"
        ),
        definitions_path=_as_str(
            metric_raw.get("definitions_path"), "services.metric.definitions_path"
        ),
        token_env=_as_env_name(
            metric_raw.get("token_env"), "services.metric.token_env",
            "OPENKB_EVALAGENT_METRIC_TOKEN",
        ),
        timeout_s=_as_float(
            _get(metric_raw, "timeout_s", 10.0, "services.metric.timeout_s"),
            "services.metric.timeout_s",
        ),
        poll_start_s=poll_start,
        poll_max_s=poll_max,
        total_timeout_s=_as_float(
            _get(metric_raw, "total_timeout_s", 900.0, "services.metric.total_timeout_s"),
            "services.metric.total_timeout_s",
        ),
        judge_timeout_s=_as_float(
            _get(metric_raw, "judge_timeout_s", 60.0, "services.metric.judge_timeout_s"),
            "services.metric.judge_timeout_s",
        ),
        max_retries=max_retries,
    )
    authorized_targets = services_raw.get("authorized_targets") or []
    if not isinstance(authorized_targets, (list, tuple)):
        raise ConfigError(
            "services.authorized_targets 必须是数组", error_code="CONFIG_INVALID"
        )
    authorized: list[dict[str, str]] = []
    for index, item in enumerate(authorized_targets):
        if not isinstance(item, Mapping):
            raise ConfigError(
                f"services.authorized_targets[{index}] 必须是对象", error_code="CONFIG_INVALID"
            )
        proposal_type = _as_str(
            item.get("proposal_type"), f"services.authorized_targets[{index}].proposal_type"
        )
        target_component = _as_str(
            item.get("target_component"),
            f"services.authorized_targets[{index}].target_component",
        )
        if not proposal_type or not target_component:
            raise ConfigError(
                f"services.authorized_targets[{index}] 需要 proposal_type 与 target_component",
                error_code="CONFIG_INVALID",
            )
        authorized.append({
            "proposal_type": proposal_type,
            "target_component": target_component,
        })
    return ServiceSettings(
        target=target,
        adapter_id=adapter_id,
        workspace_id=workspace_id,
        track=track,
        adapter_mode=adapter_mode,
        adapter_config=adapter_config,
        probe=probe,
        dataset=dataset,
        metric=metric,
        sampling=_parse_sampling(services_raw.get("sampling")),
        history_db=_as_str(history_raw.get("database_path"), "services.history.database_path"),
        history_run_code=_as_str(history_raw.get("run_code"), "services.history.run_code"),
        probe_evidence_dir=_as_str(
            services_raw.get("probe_evidence_dir"), "services.probe_evidence_dir"
        ),
        authorized_targets=tuple(authorized),
    )


def load_agent_settings(path: str | Path | None = None) -> AgentSettings:
    """读取配置文件并返回冻结配置；文件不存在时返回内置默认。

    :param path: 配置文件路径；``None`` 时用 ``config/agent.yaml``。
    :raises ConfigError: 文件存在但内容非法。
    """
    config_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not config_path.is_file():
        # 无配置文件时环境变量层仍然有效（部署侧可能只配环境变量）。
        return _apply_env_overrides(AgentSettings(), {})

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise ConfigError(
            f"无法读取配置文件 {config_path}", error_code="CONFIG_UNREADABLE"
        ) from exc
    except yaml.YAMLError as exc:
        raise ConfigError(
            f"配置文件 {config_path} 不是合法 YAML", error_code="CONFIG_INVALID"
        ) from exc

    if not isinstance(raw, Mapping):
        raise ConfigError("配置文件根节点必须是对象", error_code="CONFIG_INVALID")

    llm_raw = _as_mapping(raw.get("llm"), "llm")
    budget_raw = _as_mapping(raw.get("budget"), "budget")
    perception_raw = _as_mapping(raw.get("perception"), "perception")
    planning_raw = _as_mapping(raw.get("planning"), "planning")
    action_raw = _as_mapping(raw.get("action"), "action")
    attribution_raw = _as_mapping(raw.get("attribution"), "attribution")
    evolution_raw = _as_mapping(raw.get("evolution"), "evolution")
    paths_raw = _as_mapping(raw.get("paths"), "paths")

    call_limit_raw = llm_raw.get("call_limit", None)
    call_limit = None if call_limit_raw is None else _as_int(call_limit_raw, "llm.call_limit")

    api_key_env = _as_str(llm_raw.get("api_key_env"), "llm.api_key_env") or (
        "OPENKB_EVALAGENT_LLM_API_KEY"
    )
    # 这里只接受「环境变量名」，不允许把真实 Key 写进配置文件：
    # 常见的 sk-xxx 形式含连字符、长度远超变量名，用变量名规则即可拦住误贴。
    if not _ENV_NAME_RE.fullmatch(api_key_env):
        raise ConfigError(
            "llm.api_key_env 必须是环境变量名（只允许字母/数字/下划线，且不以数字开头）；"
            "真实 Key 请写入环境变量，不要写进配置文件",
            error_code="CONFIG_SECRET_INLINE",
        )

    llm = LLMSettings(
        base_url=_as_str(llm_raw.get("base_url"), "llm.base_url"),
        model=_as_str(llm_raw.get("model"), "llm.model"),
        api_key_env=api_key_env,
        timeout_s=_as_float(_get(llm_raw, "timeout_s", 60.0, "llm.timeout_s"), "llm.timeout_s"),
        max_retries=_as_int(_get(llm_raw, "max_retries", 0, "llm.max_retries"), "llm.max_retries"),
        max_output_tokens=_as_int(
            _get(llm_raw, "max_output_tokens", 0, "llm.max_output_tokens"), "llm.max_output_tokens"
        ),
        output_token_field=_as_str(
            _get(llm_raw, "output_token_field", "max_tokens", "llm.output_token_field"),
            "llm.output_token_field",
        )
        or "max_tokens",
        call_limit=call_limit,
    )

    warn_ratio = _as_float(
        _get(budget_raw, "warn_ratio", 0.9, "budget.warn_ratio"), "budget.warn_ratio"
    )
    if warn_ratio > 1:
        raise ConfigError("budget.warn_ratio 不得超过 1", error_code="CONFIG_INVALID")
    budget = BudgetSettings(
        token_budget=_as_int(
            _get(budget_raw, "token_budget", 0, "budget.token_budget"), "budget.token_budget"
        ),
        warn_ratio=warn_ratio,
        plan_validation_limit=_as_int(
            _get(budget_raw, "plan_validation_limit", 2, "budget.plan_validation_limit"),
            "budget.plan_validation_limit",
        ),
    )

    changelog_mode = _as_str(
        _get(perception_raw, "changelog_mode", "context_only", "perception.changelog_mode"),
        "perception.changelog_mode",
    )
    if changelog_mode not in {"off", "context_only", "alerting"}:
        raise ConfigError(
            "perception.changelog_mode 只能是 off / context_only / alerting",
            error_code="CONFIG_INVALID",
        )
    escalation_raw = perception_raw.get("escalation_rules") or []
    if not isinstance(escalation_raw, (list, tuple)):
        raise ConfigError("perception.escalation_rules 必须是数组", error_code="CONFIG_INVALID")
    escalation_rules: list[dict[str, Any]] = []
    for index, item in enumerate(escalation_raw):
        if not isinstance(item, Mapping):
            raise ConfigError(
                f"perception.escalation_rules[{index}] 必须是对象", error_code="CONFIG_INVALID"
            )
        escalation_rules.append(dict(item))
    # 升级判断在 CI 侧（T0 结果命中升级规则 → 建 T2 事件），本组尚未接入该链路。
    # 按「不静默降级」口径：配了内容就报错，避免以为升级规则已生效而实际一条都不判。
    if escalation_rules:
        raise ConfigError(
            "perception.escalation_rules 的升级判断链路尚未接入（当前由 CI 侧负责）；"
            "请先留空，接入后再配置",
            error_code="ESCALATION_RULES_UNSUPPORTED",
        )
    default_window = _as_int(
        _get(perception_raw, "default_window", 2, "perception.default_window"),
        "perception.default_window",
    )
    # 窗口是「观察期数」，0 期无法求值；必须在配置加载期就拦住，
    # 否则要等到感知阶段加载规则才报错，定位成本更高。
    if default_window < 1:
        raise ConfigError(
            "perception.default_window 至少为 1", error_code="CONFIG_INVALID"
        )
    perception = PerceptionSettings(
        changelog_mode=changelog_mode,
        rules_path=_as_str(
            _get(perception_raw, "rules_path", "config/rules/example_rules.yaml", "perception.rules_path"),
            "perception.rules_path",
        )
        or "config/rules/example_rules.yaml",
        default_window=default_window,
        t0_solve_enabled=_as_bool(
            _get(perception_raw, "t0_solve_enabled", True, "perception.t0_solve_enabled"),
            "perception.t0_solve_enabled",
        ),
        registry_path=_as_str(
            _get(perception_raw, "registry_path", "", "perception.registry_path"),
            "perception.registry_path",
        ),
        escalation_rules=tuple(escalation_rules),
    )

    max_probe_raw = planning_raw.get("max_probe_steps", None)
    # 三项是需求硬约束（不得修改正式指标 / 金标 / 报告口径），配置只能追加、不能删除。
    # 写 `forbidden_tool_prefixes: []` 必须报错，而不是当成「未配置」悄悄用默认——
    # 否则运维会以为已放开，实际仍被默认拦截。
    if "forbidden_tool_prefixes" in planning_raw:
        configured_forbidden = _as_str_tuple(
            planning_raw.get("forbidden_tool_prefixes"), "planning.forbidden_tool_prefixes"
        )
        mandatory = PlanningSettings().forbidden_tool_prefixes
        missing = [prefix for prefix in mandatory if prefix not in configured_forbidden]
        if missing:
            raise ConfigError(
                "planning.forbidden_tool_prefixes 必须保留需求硬约束项: "
                f"{missing}（只允许追加，不允许删除）",
                error_code="CONFIG_INVALID",
            )
    else:
        configured_forbidden = PlanningSettings().forbidden_tool_prefixes
    planning = PlanningSettings(
        max_probe_steps=(
            None
            if max_probe_raw is None
            else _as_int(max_probe_raw, "planning.max_probe_steps")
        ),
        forbidden_tool_prefixes=configured_forbidden,
    )

    action_max_attempts = _as_int(
        _get(action_raw, "max_attempts", 1, "action.max_attempts"), "action.max_attempts"
    )
    action_retry_delay = _as_int(
        _get(action_raw, "retry_delay_ms", 0, "action.retry_delay_ms"), "action.retry_delay_ms"
    )
    max_retry_raw = action_raw.get("max_retry_delay_ms", None)
    action_max_retry_delay = (
        None if max_retry_raw is None else _as_int(max_retry_raw, "action.max_retry_delay_ms")
    )
    # 与 ActionExecutionPolicy 的启动校验保持一致：启用重试却未配等待上限，
    # 会在装配阶段才炸；配置加载期就应拦住。
    if action_max_attempts > 1:
        if action_retry_delay == 0 or action_max_retry_delay is None:
            raise ConfigError(
                "action.max_attempts > 1 时必须同时配置正的 retry_delay_ms 与 max_retry_delay_ms",
                error_code="CONFIG_INVALID",
            )
        if action_max_retry_delay < action_retry_delay:
            raise ConfigError(
                "action.max_retry_delay_ms 不得小于 retry_delay_ms", error_code="CONFIG_INVALID"
            )
    action = ActionSettings(
        max_attempts=action_max_attempts,
        retry_delay_ms=action_retry_delay,
        max_retry_delay_ms=action_max_retry_delay,
        inject_enabled=_as_bool(
            _get(action_raw, "inject_enabled", False, "action.inject_enabled"),
            "action.inject_enabled",
        ),
    )

    root_causes = _as_str_tuple(
        attribution_raw.get("root_cause_classes"), "attribution.root_cause_classes"
    ) or FIXED_ROOT_CAUSE_CLASSES
    # 四类根因是需求固定分类（REQ-F-07）：只允许少选，不允许新增或改名，
    # 否则下游按四类分支的归因/提案逻辑会悄然失效。
    unknown_causes = [c for c in root_causes if c not in FIXED_ROOT_CAUSE_CLASSES]
    if unknown_causes:
        raise ConfigError(
            f"attribution.root_cause_classes 含未定义类别: {unknown_causes}"
            f"（仅允许 {list(FIXED_ROOT_CAUSE_CLASSES)}）",
            error_code="CONFIG_INVALID",
        )
    attribution = AttributionSettings(
        model=_as_str(attribution_raw.get("model"), "attribution.model"),
        root_cause_classes=root_causes,
        prompt_version=_as_str(
            _get(attribution_raw, "prompt_version", "v1", "attribution.prompt_version"),
            "attribution.prompt_version",
        )
        or "v1",
    )

    approval_raw = _as_mapping(evolution_raw.get("approval"), "evolution.approval")
    evolution = EvolutionSettings(
        approvers=_parse_approvers(approval_raw.get("approvers")),
        observation_periods=_as_int(
            _get(evolution_raw, "observation_periods", 2, "evolution.observation_periods"),
            "evolution.observation_periods",
        ),
        on_gain_missed=_as_str(
            _get(evolution_raw, "on_gain_missed", "mark_ineffective", "evolution.on_gain_missed"),
            "evolution.on_gain_missed",
        )
        or "mark_ineffective",
        auto_rollback=_as_bool(
            _get(evolution_raw, "auto_rollback", False, "evolution.auto_rollback"),
            "evolution.auto_rollback",
        ),
    )

    paths = PathSettings(
        incident_db=_as_str(paths_raw.get("incident_db"), "paths.incident_db"),
        run_db=_as_str(paths_raw.get("run_db"), "paths.run_db"),
        results_dir=_as_str(paths_raw.get("results_dir"), "paths.results_dir") or "./results",
    )
    services = _parse_services(raw.get("services"))

    version_raw = raw.get("version", 1)
    version = _as_int(version_raw, "version") or 1

    settings = AgentSettings(
        version=version,
        llm=llm,
        budget=budget,
        perception=perception,
        planning=planning,
        action=action,
        attribution=attribution,
        evolution=evolution,
        paths=paths,
        services=services,
    )
    # 配置文件已显式给出的键优先；未给出的才允许环境变量补位。
    return _apply_env_overrides(settings, raw)


def _env_int(name: str, field: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(
            f"环境变量 {name} 必须是整数，当前值无法解析", error_code="CONFIG_INVALID"
        ) from None
    _ensure_non_negative(value, f"环境变量 {name}（{field}）")
    return value


def _env_positive_float(name: str, field: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(
            f"环境变量 {name} 必须是数字，当前值无法解析", error_code="CONFIG_INVALID"
        ) from None
    if value <= 0:
        raise ConfigError(
            f"环境变量 {name}（{field}）必须大于 0", error_code="CONFIG_INVALID"
        )
    return value


def _env_float(name: str, field: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(
            f"环境变量 {name} 必须是数字，当前值无法解析", error_code="CONFIG_INVALID"
        ) from None
    if not 0 < value <= 1:
        raise ConfigError(
            f"环境变量 {name}（{field}）必须在 (0, 1] 之间", error_code="CONFIG_INVALID"
        )
    return value


def _apply_env_overrides(settings: AgentSettings, raw: Mapping[str, Any]) -> AgentSettings:
    """把环境变量层叠加到配置对象上（优先级：配置文件 > 环境变量 > 内置默认）。

    只有配置文件**没有显式给出**该键时才采用环境变量；这样同一项不会出现
    「文件写了 40、环境变量写了 5，最终跑 5」的隐性覆盖。
    """
    llm_raw = _as_mapping(raw.get("llm"), "llm")
    budget_raw = _as_mapping(raw.get("budget"), "budget")
    services_raw = _as_mapping(raw.get("services"), "services")

    llm = settings.llm
    # 连接项同理：文件没写**或写了空值**就允许环境变量补位（.env 是现有部署方式）。
    # P0-1：空字符串的 base_url/model 不得占位阻止 .env 覆盖（此前按「键存在」判断，
    # 导致 company_fresh.yaml 的 base_url:"" 把 .env 的模型切换挡掉）。
    if not str(llm_raw.get("base_url") or "").strip():
        env_base = os.environ.get(ENV_BASE_URL, "").strip()
        if env_base:
            llm = replace(llm, base_url=env_base)
    if not str(llm_raw.get("model") or "").strip():
        env_model = os.environ.get(ENV_MODEL, "").strip()
        if env_model:
            llm = replace(llm, model=env_model)
    if "timeout_s" not in llm_raw:
        env_timeout = _env_positive_float(ENV_TIMEOUT_S, "llm.timeout_s")
        if env_timeout is not None:
            llm = replace(llm, timeout_s=env_timeout)
    if "max_retries" not in llm_raw:
        env_retries = _env_int(ENV_MAX_RETRIES, "llm.max_retries")
        if env_retries is not None:
            llm = replace(llm, max_retries=env_retries)
    if "call_limit" not in llm_raw:
        env_limit = _env_int(ENV_LLM_CALL_LIMIT, "llm.call_limit")
        if env_limit is not None:
            llm = replace(llm, call_limit=env_limit)

    budget = settings.budget
    if "token_budget" not in budget_raw:
        env_budget = _env_int(ENV_TOKEN_BUDGET, "budget.token_budget")
        if env_budget is not None:
            budget = replace(budget, token_budget=env_budget)
    if "warn_ratio" not in budget_raw:
        env_ratio = _env_float(ENV_WARN_RATIO, "budget.warn_ratio")
        if env_ratio is not None:
            budget = replace(budget, warn_ratio=env_ratio)
    if "plan_validation_limit" not in budget_raw:
        env_plan = _env_int(ENV_PLAN_VALIDATION_LIMIT, "budget.plan_validation_limit")
        if env_plan is not None:
            budget = replace(budget, plan_validation_limit=env_plan)

    # 服务地址：文件没写就允许环境变量补位（与 LLM 连接项同口径）。
    # 换评测环境（地址变化）只改 .env，不改 yaml、不重打包（REQ-SEC-02 / 合同第一条）。
    probe_raw = _as_mapping(services_raw.get("probe"), "services.probe")
    metric_raw2 = _as_mapping(services_raw.get("metric"), "services.metric")
    dataset_raw2 = _as_mapping(services_raw.get("dataset"), "services.dataset")
    services = settings.services
    if "base_url" not in probe_raw:
        env_probe = os.environ.get(ENV_PROBE_BASE_URL, "").strip()
        if env_probe:
            services = replace(services, probe=replace(services.probe, base_url=env_probe))
    if "base_url" not in metric_raw2:
        env_metric = os.environ.get(ENV_METRIC_BASE_URL, "").strip()
        if env_metric:
            services = replace(services, metric=replace(services.metric, base_url=env_metric))
    if "base_url" not in dataset_raw2:
        env_dataset = os.environ.get(ENV_DATASET_BASE_URL, "").strip()
        if env_dataset:
            services = replace(services, dataset=replace(services.dataset, base_url=env_dataset))

    return replace(settings, llm=llm, budget=budget, services=services)


def validate_approvers(settings: AgentSettings) -> None:
    """双人会签前置校验：审批人不足 2 人或角色完全相同即拒绝启动。

    之所以在启动阶段校验而不是留到提案环节：审批人不足时所有提案都会永久卡在待审批，
    这个问题越早暴露越好，不能等到业务跑了一段时间才发现。
    """
    approvers = settings.evolution.approvers
    if len(approvers) < 2:
        raise ConfigError(
            "evolution.approval.approvers 至少需要 2 人（双人会签）", error_code="CONFIG_INVALID"
        )
    roles = {item.role for item in approvers}
    if len(roles) < 2:
        raise ConfigError(
            "evolution.approval.approvers 的角色必须互异（双人会签要求两人角色不同）",
            error_code="CONFIG_INVALID",
        )


__all__ = [
    "AgentSettings",
    "ActionSettings",
    "Approver",
    "AttributionSettings",
    "BudgetSettings",
    "DEFAULT_CALL_LIMIT",
    "DEFAULT_CALL_LIMIT_BY_LEVEL",
    "DEFAULT_CONFIG_PATH",
    "ENV_LLM_CALL_LIMIT",
    "ENV_PLAN_VALIDATION_LIMIT",
    "ENV_TOKEN_BUDGET",
    "ENV_WARN_RATIO",
    "FIXED_ROOT_CAUSE_CLASSES",
    "EvolutionSettings",
    "DatasetServiceSettings",
    "LLMSettings",
    "MetricServiceSettings",
    "PathSettings",
    "PerceptionSettings",
    "PlanningSettings",
    "ProbeServiceSettings",
    "ServiceSettings",
    "load_agent_settings",
    "validate_approvers",
]
