"""统一启动入口：跑一条固定的模拟案例。

用法::

    python -m openkb_eval.evolve.demo                       # 使用内置默认场景
    python -m openkb_eval.evolve.demo --scenario path.yaml  # 指定场景文件
    python -m openkb_eval.evolve.demo --json                # 输出运行记录 JSON

退出码（与 requirements 中「运行门禁」口径保持一致的简化版）::

    0  五阶段运行完成，或按规则正常结束（NO_INCIDENT / 证据不足）
    2  计划失败、执行失败、配置错误等流程性失败
    3  预算耗尽

默认走真实联调（真实模型 + Probe/Dataset/Metric HTTP）；显式 --mock 才使用 Mock 夹具，
回放/共享库感知为只读验证模式。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable, Collection
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

import yaml

from openkb_eval.agent_core.agent_settings import (
    DEFAULT_PROJECT_ROOT,
    AgentSettings,
)
from openkb_eval.evolve.approval_guard import ApprovalRoster
from openkb_eval.evolve.changelog_policy import (
    assert_supported as assert_changelog_mode_supported,
)
from openkb_eval.evolve.changelog_policy import summary_for_attribution
from openkb_eval.evolve.entry_config import build_llm_config, load_settings, resolve_trigger_level
from openkb_eval.evolve.t0_solver import resolve_for_settings
from openkb_eval.agent_core.env_loader import load_env_file
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import AgentRunTerminalState, RunSources, StageName, TriggerLevel, TriggerType
from openkb_eval.agent_core.persistence import DuplicateRunLogError, RunLogStore
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.change_executor import ChangeExecutor
from openkb_eval.evolve.dataset_catalog import (
    AccessBoundary,
    DatasetCatalogItem,
    DatasetCatalogSnapshot,
    SamplingConstraints,
)
from openkb_eval.evolve.evolution_runtime import EvolutionRuntime
from openkb_eval.evolve.incident_merge import InMemoryIncidentStore
from openkb_eval.evolve.incident_store_sqlite import SqliteIncidentStore
from openkb_eval.evolve.llm.base import LLMClient
from openkb_eval.evolve.llm.mock_client import (
    TASK_ATTRIBUTE_INCIDENT,
    TASK_PLAN_RECIPE,
    MockLLMClient,
)
# 说明：TASK_* 与 MockLLMClient 供「真实阶段装配」复用；当前 demo 使用 mock_replay 的
# MockPlanningClient，保留这些导入是为兼容 B 侧后续替换装配的调用点。
from openkb_eval.evolve.loop import AgentRunResult, EvalAgentRunner
from openkb_eval.evolve.mock_replay import MockPlanningClient, render_mock_outputs
from openkb_eval.evolve.proposal_store import ProposalPersistenceError, ProposalStore, SqliteProposalStore
from openkb_eval.evolve.replay_input import ReplayBatch, load_replay_sample
from openkb_eval.evolve.rules import FileRuleRepository, MetricSample, RuleSet
from openkb_eval.evolve.shared_input import load_shared_batch
from openkb_eval.evolve.stages.action import ActionExecutionPolicy, ActionStage
from openkb_eval.evolve.stages.attribution import AttributionInput, AttributionStage
from openkb_eval.evolve.stages.base import Stage
from openkb_eval.evolve.stages.evolution import EvolutionStage
from openkb_eval.evolve.stages.perception import PerceptionInput, PerceptionStage
from openkb_eval.evolve.stages.planning import PlanObserver, PlanningInput, PlanningStage
from openkb_eval.evolve.tools.mock_tools import build_mock_registry


def _project_root() -> Path:
    """定位工程根目录（含 ``pyproject.toml`` 的目录）。

    兼容两种运行方式：``pip install -e .`` 后的安装态、以及仓库内直接运行。
    找不到时退化为 ``src/openkb_eval`` 的上级，便于给出可读的路径错误。
    """
    for parent in Path(__file__).resolve().parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return Path(__file__).resolve().parents[3]


PROJECT_ROOT = _project_root()


def _demo_default_path(source_path: Path) -> Path:
    """源码树沿用原路径，安装包使用随包提供的示例。"""
    module_dir = Path(__file__).resolve().parent
    if module_dir == PROJECT_ROOT / "src" / "openkb_eval" / "evolve":
        return PROJECT_ROOT / source_path
    return module_dir / "demo_defaults" / source_path.name


DEFAULT_RULES = _demo_default_path(Path("config/rules/example_rules.yaml"))
DEFAULT_SCENARIO = _demo_default_path(Path("fixtures/scenario_cross_domain_recall.yaml"))

MOCK_PREFIX = "[MOCK-RUN]"

#: 命令行退出码（README 第 53 行口径）：
#: 0 = 正常收敛（含无事故 / 证据不足）/ 2 = 流程性失败或配置错误 / 3 = 预算耗尽。
EXIT_OK = 0
EXIT_FLOW_FAILURE = 2
EXIT_BUDGET_EXCEEDED = 3

_EXIT_CODES = {
    AgentRunTerminalState.COMPLETED: 0,
    AgentRunTerminalState.NO_INCIDENT: 0,
    AgentRunTerminalState.INSUFFICIENT_EVIDENCE: 0,
    AgentRunTerminalState.PLAN_FAILED: 2,
    AgentRunTerminalState.NOT_SUPPORTED: 2,
    AgentRunTerminalState.EXEC_FAILED: 2,
    AgentRunTerminalState.ABORTED: 2,
    AgentRunTerminalState.BUDGET_EXCEEDED: 3,
}


def _to_samples(entry: dict[str, Any], *, is_mock: bool = True) -> MetricSample:
    """把场景中的 ``metric_samples[]`` 一项转换为 ``MetricSample``。

    场景结构（fixtures/scenario_*.yaml）::

        metric_samples:
          - metric_id: "recall_cross_domain"
            dataset_version: "QA-D2@v2.4.0"
            points: [{period, value, sample_size}, ...]
    """
    points: list[dict[str, Any]] = list(entry["points"])
    return MetricSample(
        metric_id=str(entry["metric_id"]),
        dataset_version=str(entry["dataset_version"]),
        periods=tuple(str(p["period"]) for p in points),
        values=tuple(float(p["value"]) for p in points),
        sample_sizes=tuple(int(p["sample_size"]) for p in points),
        # 来源标记必须随数据走：场景文件里的指标默认是模拟数据
        is_mock=is_mock,
    )


def _render_mock_outputs(
    run_id: str, scenario: dict[str, Any], incident_ref: str | None = None,
) -> dict[str, dict[str, Any]]:
    """单次运行口径的预置输出渲染（兼容旧调用方）。

    ``incident_ref`` 省略时按「本轮运行新建事件」取 ``INC-{run_id}``；
    跨运行合并需按历史事件渲染时，直接调用 :func:`mock_replay.render_mock_outputs`。
    """
    return render_mock_outputs(
        scenario, run_id=run_id, incident_ref=incident_ref or f"INC-{run_id}"
    )


def _resolve_rules(
    rules_path: Path | str | None, settings: AgentSettings | None
) -> tuple[Path | str, int | None]:
    """统一解析规则路径与窗口缺省值：显式传参 > 配置 > 内置默认。

    配置里的相对路径按工程根解析——从别的目录调 CLI 时不能依赖 cwd。
    """
    configured_rules: Path | str = ""
    if settings is not None and settings.perception.rules_path:
        candidate = Path(settings.perception.rules_path)
        if not candidate.is_absolute():
            candidate = DEFAULT_PROJECT_ROOT / candidate
        configured_rules = candidate
    resolved = rules_path or configured_rules or DEFAULT_RULES
    default_window = settings.perception.default_window if settings is not None else None
    return resolved, default_window


def build_runner(
    scenario: dict[str, Any],
    *,
    rules_path: Path | str | None = None,
    run_id: str,
    llm_call_limit: int | None = None,
    max_rounds: int = 1,
    incident_store: Any | None = None,
    is_mock: bool = True,
    metric_is_mock: bool | None = None,
    store: Any | None = None,
    proposal_store: ProposalStore | None = None,
    run_log_store: RunLogStore | None = None,
    evolution_stage: EvolutionStage | None = None,
    catalog_snapshot: DatasetCatalogSnapshot | None = None,
    settings: AgentSettings | None = None,
    registry: ToolRegistry | None = None,
    recipe_observer: PlanObserver | None = None,
    stage_transform: Callable[[Stage], Stage] | None = None,
    llm_client: LLMClient | None = None,
    replay_input: PerceptionInput | None = None,
    sources: RunSources | None = None,
    ruleset: RuleSet | None = None,
    perception_only: bool | None = None,
    authorized_targets: Collection[tuple[str, Any, str]] | None = None,
    changelog_summary: str | None = None,
    planning_input: PlanningInput | None = None,
    planning_factory: Callable[[Any, ToolRegistry, PlanningInput], Stage] | None = None,
    stage_observer: Callable[[StageName, int], None] | None = None,
    target_state: Mapping[str, Any] | None = None,
    evaluation_k: Mapping[str, int] | None = None,
    state_meta: Mapping[str, Any] | None = None,
) -> tuple[EvalAgentRunner, dict[str, Any]]:
    """按场景组装五阶段（Mock）。返回 (runner, scenario)，供 Demo 与测试复用。

    :param incident_store: 感知阶段的事件存储；``None`` 表示不持久化（纯 Mock 单次运行）。
        真实命中要求 ``store.durable is True``，否则感知阶段会抛
        ``IncidentPersistenceError(INCIDENT_STORE_MISSING)``。
    :param is_mock: 整轮性质。``False`` 表示真实运行：感知阶段拒绝示例规则与无存储命中。
    :param metric_is_mock: 指标数据来源。``None`` 取 ``is_mock``（模拟运行即模拟数据）；
        真实运行若要复用场景数据，须显式传 ``False`` 表示「整轮真实、仅数据来自场景」。
    :param store: 运行记录存储（A 侧命名）；``None`` 用内存存储（不落盘）。
    :param run_log_store: 同 ``store``（B 侧命名），两者给一个即可。
    :param proposal_store: 进化阶段提案存储；``None`` 时由 ``evolution_stage`` 或空阶段承担。
    :param evolution_stage: 已装配的进化阶段；与 ``proposal_store`` 只能注入一项。
    :param registry: 调用方提供的工具目录，供规划与行动共用。
    :param recipe_observer: 每个已解析计划完成校验后的观察回调。
    :param stage_transform: 调用方装配阶段包装器时使用。
    """
    if evolution_stage is not None and proposal_store is not None:
        raise ConfigError("Evolution 阶段和提案存储只能注入一项", error_code="EVOLUTION_ASSEMBLY_CONFLICT")
    # A/B 两侧对运行记录存储的命名不同，任一给值即可（同时给且不一致时以 store 为准）。
    effective_store = store if store is not None else run_log_store
    # Mock 装配兜底：调用方未注入快照而场景又引用了数据集时，按场景构造。
    # 真实运行（is_mock=False）不走这条路径——快照必须由运行控制器加载。
    if catalog_snapshot is None and is_mock:
        catalog_snapshot = _mock_catalog_snapshot(scenario, run_id=run_id)
    # 规则路径优先取显式传参，其次配置 perception.rules_path，最后内置默认。
    resolved_rules, default_window = _resolve_rules(rules_path, settings)
    if ruleset is None:
        ruleset = FileRuleRepository(resolved_rules, default_window=default_window).load_active()
    # 调用方可注入共享工具目录；未注入时按场景自建。
    if registry is None:
        registry, _tools = build_mock_registry(scenario)

    samples_are_mock = is_mock if metric_is_mock is None else metric_is_mock
    perception_input = replay_input if replay_input is not None else PerceptionInput(
        target_id=str(scenario.get("target_id", "SYS-MOCK-001")),
        metric_samples=tuple(
            _to_samples(points, is_mock=samples_are_mock)
            for points in scenario["metric_samples"]
        ),
        trigger_type=TriggerType.METRIC_DROP,
        is_mock=samples_are_mock,
    )
    # 计划在感知之后生成，Mock 客户端按感知实际交接的 incident_ref 渲染；
    # 跨运行合并沿用历史事件标识时，计划引用也随之对齐（见 evolve/mock_replay.py）。
    client = llm_client if llm_client is not None else MockPlanningClient(scenario, run_id=run_id)

    resolved_planning_input = planning_input if planning_input is not None else PlanningInput(
        available_tools=tuple(spec.name for spec in registry.list_specs()),
        capability_summary={
            name: ("available (mock)" if is_mock else "available")
            for name in (
                "probe.capability", "probe.query", "probe.retrieve",
                "probe.audit", "dataset.list", "metric.run",
            )
            if registry.has(name)
        },
    )
    if planning_factory is not None:
        planning_stage = planning_factory(client, registry, resolved_planning_input)
    else:
        planning_stage = PlanningStage(
            client,
            registry,
            resolved_planning_input,
            forbidden_tool_prefixes=(
                settings.planning.forbidden_tool_prefixes if settings is not None else None
            ),
            max_probe_steps=(
                settings.planning.max_probe_steps if settings is not None else None
            ),
            recipe_observer=recipe_observer,
        )
    # G3：Mock 场景含 retrieval_config 提案时，从其 before 提取 target_state（Mock 的
    # 「真实状态」），否则 demo 场景的合法提案会被「无真实状态」校验误拦。
    if target_state is None and is_mock:
        _mock_proposals = (scenario.get("attribution") or {}).get("change_proposals") or []
        for _p in _mock_proposals:
            if _p.get("proposal_type") == "retrieval_config":
                _before = (_p.get("change_content") or {}).get("before") or {}
                if _before:
                    target_state = dict(_before)
                break
    stages: list[Stage] = [
        PerceptionStage(ruleset, perception_input, incident_store=incident_store),
        planning_stage,
        ActionStage(
            registry,
            policy=_action_policy(settings),
            # 默认关闭注入（REQ-SEC-03）；只有配置显式开启才放行 probe.inject。
            operation_authorized_tools=_authorized_tools(settings),
        ),
        AttributionStage(
            client,
            AttributionInput(
                # 按 changelog_mode 决定是否把变更日志交给归因；off 时为空。
                change_log_summary=(
                    changelog_summary
                    if changelog_summary is not None
                    else changelog_summary_for_attribution(settings, scenario)
                ),
                # 归因标识跟随本次运行，避免跨运行沿用同一 ID
                attribution_id=f"ATTR-{run_id}",
                # 授权清单按权限限制归因输入：模型只能从已授权目标里选，避免自由措辞导致后续拒收。
                authorized_targets=tuple(
                    (kind.value, component) for _, kind, component in (authorized_targets or ())
                ),
                # G3：真实配置状态（确定性读取），提案 before 必须据此取值
                target_state=dict(target_state) if target_state is not None else None,
                evaluation_k=dict(evaluation_k) if evaluation_k is not None else None,
                state_meta=dict(state_meta) if state_meta is not None else None,
            ),
        ),
        evolution_stage if evolution_stage is not None else EvolutionStage(
            proposal_store, authorized_targets=authorized_targets,
            target_state=dict(target_state) if target_state is not None else None,
            state_meta=dict(state_meta) if state_meta is not None else None,
        ),
    ]
    if stage_transform is not None:
        stages = [stage_transform(stage) for stage in stages]
    runner = EvalAgentRunner(
        stages,
        store=effective_store,
        llm_call_limit=llm_call_limit,
        rules_version=f"{ruleset.rules_version}{'(example)' if ruleset.is_example else ''}",
        max_rounds=max_rounds,
        is_mock=is_mock,
        catalog_snapshot=catalog_snapshot,
        settings=settings,
        sources=sources,
        perception_only=(
            replay_input is not None if perception_only is None else perception_only
        ),
        stage_observer=stage_observer,
    )
    return runner, scenario


MOCK_CHANGELOG_SUMMARY = "Mock：见 audit changelog 分块"


def changelog_summary_for_attribution(
    settings: AgentSettings | None, scenario: dict[str, Any] | None = None
) -> str:
    """按 ``perception.changelog_mode`` 决定交给归因的变更日志背景。

    数据来自场景的 ``audit.changelog``，而不是写死一句话：
    - ``audit`` 里没有 ``changelog`` 键 → 读失败，返回 N/A 标记（不是「无变更」）；
    - 有 ``changelog`` 但为空列表 → 读到了、确实没有变更 → 空背景；
    - ``off`` → 空串；
    - ``context_only`` → 实际条目摘要。

    未给配置时保持旧行为（透传固定短语），避免改变既有调用点。
    """
    if settings is None:
        return MOCK_CHANGELOG_SUMMARY
    audit = (scenario or {}).get("audit") or {}
    # 用「键是否存在」区分「读失败」与「读到了、无变更」：空列表是有效结果。
    read_failed = "changelog" not in audit
    entries = audit.get("changelog") or []
    if read_failed:
        raw = MOCK_CHANGELOG_SUMMARY
    else:
        raw = "；".join(
            f"{item.get('changed_at', '')} {item.get('summary', '')}".strip()
            for item in entries
            if isinstance(item, dict)
        )
    return summary_for_attribution(
        settings.perception.changelog_mode, raw, read_failed=read_failed
    )


def _authorized_tools(settings: AgentSettings | None) -> frozenset[str]:
    """按配置给出本次运行显式授权的工具名。

    REQ-SEC-03：``inject`` 默认关闭，只有授权测试环境才开启。inject 与 rollback
    必须成对授权——只放行 inject 不放行 rollback 会在校验层拒绝注入（避免无法清理）。
    """
    if settings is None or not settings.action.inject_enabled:
        return frozenset()
    return frozenset({"probe.inject", "probe.rollback"})


def _action_policy(settings: AgentSettings | None) -> ActionExecutionPolicy | None:
    """按配置构造行动重试策略；未给配置时返回 None（沿用阶段默认）。

    ``max_attempts > 1`` 的合法性已在配置加载期校验（必须配 ``max_retry_delay_ms``），
    这里只做映射，不重复判断业务规则。
    """
    if settings is None:
        return None
    action = settings.action
    if action.max_attempts == 1:
        return ActionExecutionPolicy(
            max_attempts=1, retry_delay_ms=action.retry_delay_ms
        )
    return ActionExecutionPolicy(
        max_attempts=action.max_attempts,
        retry_delay_ms=action.retry_delay_ms,
        max_retry_delay_ms=action.max_retry_delay_ms,
    )


def _mock_catalog_snapshot(
    scenario: dict[str, Any], *, run_id: str
) -> DatasetCatalogSnapshot | None:
    """按场景里的 ``dataset_refs`` 构造一份 Mock 目录快照。

    §7.14：真实运行时快照由运行控制器从 Dataset 接口加载；Mock 运行时场景文件就是
    唯一的数据来源，因此这里把它转成快照，保证规划校验第 ④ 项有据可依。
    场景不含 ``dataset_refs`` 时返回 ``None``（规划未引用数据集，无需快照）。
    """
    refs = (scenario.get("plan") or {}).get("dataset_refs") or []
    if not refs:
        return None
    items = []
    for ref in refs:
        dataset_id = str(ref.get("dataset_id", "")).strip()
        version = str(ref.get("dataset_version", "")).strip()
        if not dataset_id or not version:
            continue
        items.append(
            DatasetCatalogItem(
                dataset_id=dataset_id,
                dataset_version=version,
                name=f"{dataset_id}（Mock）",
                track="PRIVATE",
                group="retrieval_qa",
                version_locked=False,
                case_schema_ref=f"mock-schema://{dataset_id}",
                case_schema_provisioned=True,
                case_schema_fields=("case_id", "query", "gold_doc_keys"),
                sampling_constraints=SamplingConstraints(
                    max_sample_size=1000,
                    strategies=("random", "stratified"),
                    require_role="operator",
                ),
                access_boundary=AccessBoundary(
                    gold_visible_to=("metric", "dataset_owner"),
                    raw_sample_channel="execution-chain-only",
                ),
                case_count=200,
            )
        )
    if not items:
        return None
    return DatasetCatalogSnapshot(
        request_id=f"mock-catalog-{run_id}",
        fetched_at=datetime.now(timezone.utc),
        items=tuple(items),
    )


def load_scenario(path: str | Path) -> dict[str, Any]:
    """读取场景 YAML；文件缺失 / 语法错误 / 根节点非对象统一抛 ``ConfigError``。

    为什么在入口处转换：``--scenario`` 是用户输入，未捕获时进程以 traceback 退出（退出码 1），
    与 README「配置错误 → 2」不符，也让 CI 无法区分「配置写错」和「程序 bug」。
    """
    scenario_path = Path(path)
    if not scenario_path.is_file():
        raise ConfigError(f"场景文件不存在: {scenario_path}", error_code="SCENARIO_MISSING")
    try:
        raw = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"场景文件不是合法 YAML: {exc}", error_code="SCENARIO_INVALID") from exc
    if not isinstance(raw, dict):
        raise ConfigError("场景文件根节点必须是对象", error_code="SCENARIO_INVALID")
    return raw


def run_demo(
    scenario_path: str | Path = DEFAULT_SCENARIO,
    rules_path: str | Path | None = None,
    *,
    run_id: str = "RUN-MOCK-0001",
    llm_call_limit: int | None = None,
    max_rounds: int = 1,
    incident_db: str | Path | None = None,
    proposal_db: str | Path | None = None,
    run_db: str | Path | None = None,
    handoff_db: str | Path | None = None,
    payload_dir: str | Path | None = None,
    writer_wait_ms: int | None = None,
    catalog_snapshot: DatasetCatalogSnapshot | None = None,
    settings: AgentSettings | None = None,
    trigger_level: TriggerLevel = TriggerLevel.T2,
    online_model: bool = False,
    replay_input: PerceptionInput | None = None,
    shared: tuple[Path, str] | None = None,
    mock: bool | None = None,
    stage_observer: Callable[[StageName, int], None] | None = None,
    change_executor: ChangeExecutor | None = None,
) -> AgentRunResult:
    """使用同一 Runner 跑 Mock 五阶段或显式选用 P0 验证模式。

    :param incident_db: 事件库文件路径；``None`` 表示不持久化（单次运行）。
        给定路径时用 ``SqliteIncidentStore``，可跨运行复用同一份事件数据。
    :param proposal_db: 提案库路径；与 ``run_db`` 互斥（``run_db`` 已内含提案库）。
    :param run_db: 运行全档库路径（RunLog + 提案 + 生命周期事件）；与 ``proposal_db`` 互斥。
        只要给了 ``run_db`` 或 ``proposal_db``，就视为进入审批队列，
        ``evolution.approval.approvers`` 必须满足双人会签，否则直接拒绝装配。
    :param handoff_db: 使用交接包 SQLite v1.2，把五阶段产物写入同一个 Mock 验收库。
    :param payload_dir: v1.2 证据正文目录，默认使用数据库旁的 ``<文件名>.evidence``。
    :param writer_wait_ms: v1.2 SQLite 写锁等待毫秒数，省略时使用交接运行时的默认值。
    :param catalog_snapshot: 数据集目录快照；``None`` 时按场景里的 ``dataset_refs`` 或
        v1.2 的 Mock 输入目录构造一份 Mock 快照（D-1 / v3.3 §7.14：真实运行时由运行控制器
        从 Dataset 接口加载）。
    """
    # 默认走真实联调；显式传入 --mock 才使用 Mock 夹具。
    # 仅回放/共享库感知是历史只读验证模式，未显式指定时保持原行为。
    if mock is None:
        # 仅这些兼容/零 LLM 场景保留 Mock：显式在线模型验证、T0 快测、
        # 以及 v1.2 交接库/证据目录参数；其余默认走真实联调。
        mock = (
            online_model
            or trigger_level is TriggerLevel.T0
            or payload_dir is not None
            or writer_wait_ms is not None
            # 给了真实感知输入（回放/共享批次）时，交接库走真实写入；否则维持 Mock 验收库。
            or (handoff_db is not None and replay_input is None and shared is None)
        )
    # D-2b：B 侧已有的互斥语义，保持不变。
    if run_db is not None and proposal_db is not None:
        raise ConfigError("运行库和提案库选项互斥", error_code="EVOLUTION_ASSEMBLY_CONFLICT")
    if max_rounds < 1:
        raise ConfigError("诊断轮数上限至少为 1", error_code="MAX_ROUNDS_INVALID")
    if payload_dir is not None and handoff_db is None:
        raise ConfigError("证据目录需要配合 v1.2 运行库", error_code="HANDOFF_DB_REQUIRED")
    if writer_wait_ms is not None and handoff_db is None:
        raise ConfigError("写入等待时间需要配合 v1.2 运行库", error_code="HANDOFF_DB_REQUIRED")
    if handoff_db is not None and any(db is not None for db in (incident_db, proposal_db, run_db)):
        raise ConfigError("v1.2 运行库与旧库选项互斥", error_code="EVOLUTION_ASSEMBLY_CONFLICT")
    if shared is not None and (online_model or replay_input is not None or trigger_level is TriggerLevel.T0):
        raise ConfigError("共享库感知与回放、在线模型和 T0 快测互斥", error_code="DEMO_MODE_CONFLICT")
    if mock and (online_model or replay_input is not None or shared is not None) and any(
        db is not None for db in (incident_db, proposal_db, run_db, handoff_db)
    ):
        raise ConfigError("P0 验证模式仅允许内存存储及脱敏文件导出", error_code="DEMO_MODE_CONFLICT")
    if online_model and (replay_input is not None or trigger_level is TriggerLevel.T0
                         or catalog_snapshot is not None
                         or Path(scenario_path).resolve() != DEFAULT_SCENARIO.resolve()):
        raise ConfigError("在线模型只允许非 T0 和内置合成场景，不能上传回放数据",
                          error_code="DEMO_MODE_CONFLICT")
    if mock and (replay_input is not None or shared is not None) and max_rounds != 1:
        raise ConfigError("只读输入仅验证单轮感知", error_code="DEMO_MODE_CONFLICT")
    ruleset = None
    shared_batch = None
    if shared is not None:
        resolved_rules, default_window = _resolve_rules(rules_path, settings)
        ruleset = FileRuleRepository(resolved_rules, default_window=default_window).load_active()
        if ruleset.is_example:
            raise ConfigError("共享库感知需明确提供非示例规则", error_code="SHARED_RULES_REQUIRED")
        shared_batch = load_shared_batch(*shared, ruleset)
        replay_input = shared_batch.perception_input
    scenario = load_scenario(scenario_path) if mock else {}
    if handoff_db is not None:
        from openkb_eval.evolve.handoff_run_store import DEFAULT_WRITER_WAIT_MS
        from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime

        if not str(handoff_db).strip() or str(handoff_db) == ":memory:":
            raise ConfigError("v1.2 运行库需要 SQLite 文件路径", error_code="HANDOFF_DB_PATH_REQUIRED")
        db_path = Path(handoff_db)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        evidence_path = db_path.with_name(db_path.name + ".evidence")
        if payload_dir is not None:
            evidence_path = Path(payload_dir)
        wait_ms = DEFAULT_WRITER_WAIT_MS if writer_wait_ms is None else writer_wait_ms
        with closing(sqlite3.connect(db_path)) as connection:
            try:
                handoff_runtime = HandoffEvolutionRuntime(
                    connection, evidence_path, writer_wait_ms=wait_ms,
                )
                # 配置改造后 rules_path 默认 None（表示读配置）；这里先解析成具体路径，
                # 避免 Path(None) 抛错，也与非 handoff 路径使用同一份规则来源。
                resolved_rules, _ = _resolve_rules(rules_path, settings)
                # 三态上限在交接运行时只接受 int：None 先按「配置 > 级别默认」解析。
                if llm_call_limit is not None:
                    handoff_limit = llm_call_limit
                else:
                    config = settings if settings is not None else AgentSettings()
                    handoff_limit = config.resolve_call_limit(trigger_level.value)
                if mock:
                    return handoff_runtime.run(
                        scenario, run_id=run_id, rules_path=Path(resolved_rules),
                        max_rounds=max_rounds, llm_call_limit=handoff_limit,
                        trigger_level=trigger_level, catalog_snapshot=catalog_snapshot,
                    )
                return _run_handoff_live(
                    handoff_runtime, run_id=run_id, rules_path=Path(resolved_rules),
                    llm_call_limit=handoff_limit, trigger_level=trigger_level,
                    settings=settings, replay_input=replay_input, incident_db=incident_db,
                    input_source="shared" if shared_batch is not None else "replay",
                    max_rounds=max_rounds,
                )
            except DuplicateRunLogError:
                raise
            except ValueError as exc:
                raise ConfigError(str(exc), error_code="HANDOFF_CONFIG_INVALID") from exc
    if not mock and trigger_level is not TriggerLevel.T0:
        return _run_live_demo(
            rules_path=rules_path,
            run_id=run_id,
            llm_call_limit=llm_call_limit,
            max_rounds=max_rounds,
            incident_db=incident_db,
            run_db=run_db,
            proposal_db=proposal_db,
            catalog_snapshot=catalog_snapshot,
            settings=settings,
            trigger_level=trigger_level,
            replay_input=replay_input,
            shared_input=shared,
            shared_batch=shared_batch,
            ruleset=ruleset,
            stage_observer=stage_observer,
        )
    if catalog_snapshot is None:
        catalog_snapshot = _mock_catalog_snapshot(scenario, run_id=run_id)
    with ExitStack() as resources:
        runtime = None
        # 只要会进入审批队列（run_db 或 proposal_db），审批名单就必须可用：
        # 名单不足会让所有提案永久卡在待审批。不能只校验 run_db——proposal_db
        # 同样会把提案写入待审批队列，漏掉它等于这条路完全没校验。
        # 没有配置文件时按内置默认（空名单）校验，照样拒绝——不能因为「没传 settings」
        # 就悄悄跳过，那会让缺配置的环境把提案写进无人能审的队列。
        # T0 不启动诊断闭环、不产生提案，因此不需要审批名单。
        uses_queue = (
            trigger_level is not TriggerLevel.T0
            and (run_db is not None or proposal_db is not None)
        )
        if uses_queue:
            roster = ApprovalRoster.from_settings(
                settings if settings is not None else AgentSettings()
            )
        else:
            roster = None
        if run_db is not None:
            runtime = resources.enter_context(
                EvolutionRuntime(
                    run_db,
                    approval_role=roster.role_of if roster is not None else None,
                    config_executor=change_executor,
                    # 会签人数交由 risk_policy 风险分级判定（不传固定双签门槛）。
                )
            )
        proposal_store = (
            resources.enter_context(SqliteProposalStore(proposal_db)) if proposal_db is not None else None
        )
        # D-2c：感知事件存储必须打开并下传，否则真实运行抛 INCIDENT_STORE_MISSING。
        incident_store = _open_incident_store(incident_db)
        if incident_store is not None:
            resources.callback(incident_store.close)
        if runtime is not None and runtime.run_log_store.get(run_id) is not None:
            raise ConfigError("此 run_id 已有运行记录", error_code="RUN_LOG_ALREADY_EXISTS")
        llm_client: LLMClient | None = None
        sources = None
        registry = None
        if online_model:
            try:
                from openkb_eval.evolve.llm.openai_compat import OpenAICompatClient
            except ImportError:
                raise ConfigError("在线模型需要安装项目的 http 可选依赖",
                                  error_code="DEMO_HTTP_DEPENDENCY_MISSING") from None
            load_env_file(_project_root() / ".env")
            model_config = build_llm_config(settings if settings is not None else AgentSettings())
            endpoint = urlsplit(model_config.base_url)
            host = endpoint.hostname or ""
            if (endpoint.scheme not in ("http", "https") or not host
                    or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment
                    or host in {"example.com", "example.org", "example.net"}
                    or host.endswith((".example.com", ".example.org", ".example.net", ".test", ".invalid"))):
                raise ConfigError("请配置可用的模型服务地址；不接受示例域名或带凭据的 URL",
                                  error_code="DEMO_MODEL_ENDPOINT_INVALID")
            llm_client = resources.enter_context(OpenAICompatClient(model_config))
            mock_registry, _ = build_mock_registry(scenario)
            registry = ToolRegistry()
            for name in ("probe.audit", "probe.retrieve", "metric.run"):
                registry.register(mock_registry.get(name))
            sources = RunSources(llm="online", perception_input="mock", probe="mock",
                                 metric="mock", dataset="mock", persistence="memory")
        elif replay_input is not None:
            input_source = "shared" if shared_batch is not None else "replay"
            sources = RunSources(llm="not_used", perception_input=input_source, probe="not_used",
                                 metric=input_source, dataset=input_source, persistence="memory")
        runner, _ = build_runner(
            scenario, rules_path=rules_path, run_id=run_id, llm_call_limit=llm_call_limit,
            max_rounds=max_rounds,
            incident_store=incident_store,
            proposal_store=proposal_store,
            run_log_store=runtime.run_log_store if runtime is not None else None,
            evolution_stage=runtime.stage if runtime is not None else None,
            catalog_snapshot=catalog_snapshot,
            settings=settings,
            llm_client=llm_client,
            replay_input=replay_input,
            sources=sources,
            ruleset=ruleset,
            registry=registry,
            perception_only=(mock and replay_input is not None),
        )
        result = runner.run(
            run_id=run_id,
            target_id=(replay_input.target_id if replay_input is not None else
                       str(scenario.get("target_id", "SYS-MOCK-001"))),
            trigger_level=trigger_level,
            trigger_source="demo-shared" if shared_batch is not None else
                           "demo-replay" if replay_input is not None else
                           "demo-online-model" if online_model else "demo",
        )
        if shared_batch is not None:
            result.shared_input = shared_batch
        return result


def _run_handoff_live(
    runtime: Any,
    *,
    run_id: str,
    rules_path: Path,
    llm_call_limit: int,
    trigger_level: TriggerLevel,
    settings: AgentSettings | None,
    replay_input: PerceptionInput | None,
    incident_db: str | Path | None,
    input_source: str = "replay",
    max_rounds: int = 1,
    on_stage: Any | None = None,
    target_state: Mapping[str, Any] | None = None,
    evaluation_k: Mapping[str, int] | None = None,
    state_meta: Mapping[str, Any] | None = None,
) -> AgentRunResult:
    """真实运行写入 v1.3 交接库：真实 Probe/Dataset/Metric + 真实模型。

    与 ``--mock`` 的区别只在装配：身份用 ``services.target`` / ``services.adapter_id``，
    证据来源为真实工具；表结构与投影逻辑完全共用。缺少感知输入或任一服务配置时
    直接失败，不退回 Mock。
    """
    from openkb_eval.evolve.live_services import build_live_tools, validate_services
    from openkb_eval.evolve.llm.openai_compat import OpenAICompatClient

    effective = settings if settings is not None else AgentSettings()
    load_env_file(_project_root() / ".env")
    validate_services(effective, trigger_level=trigger_level)
    if replay_input is None:
        raise ConfigError(
            "真实交接库运行需要真实感知输入（--replay-run / --shared 或 history 配置）",
            error_code="LIVE_PERCEPTION_INPUT_REQUIRED",
        )
    if replay_input.target_id != effective.services.target:
        raise ConfigError(
            "感知输入目标与 services.target 不一致，无法绑定 Metric 作用域",
            error_code="LIVE_TARGET_MISMATCH",
        )
    model_config = build_llm_config(effective)
    endpoint = urlsplit(model_config.base_url)
    host = endpoint.hostname or ""
    if (endpoint.scheme not in ("http", "https") or not host
            or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment
            or host in {"example.com", "example.org", "example.net"}
            or host.endswith((".example.com", ".example.org", ".example.net", ".test", ".invalid"))):
        raise ConfigError("请配置可用的模型服务地址；不接受示例域名或带凭据的 URL",
                          error_code="DEMO_MODEL_ENDPOINT_INVALID")
    if incident_db is None:
        incident_db = _default_live_incident_db(run_id)
    incident_store = _open_incident_store(incident_db)
    with ExitStack() as resources:
        if incident_store is not None:
            resources.callback(incident_store.close)
        tools = resources.enter_context(
            build_live_tools(effective, run_id=run_id, level=trigger_level),
        )
        llm_client = resources.enter_context(OpenAICompatClient(model_config))
        authorized = live_authorized_targets(effective)
        if authorized:
            from openkb_eval.evolve.approval_guard import ApprovalRoster

            ApprovalRoster.from_settings(effective)
        definitions = None
        capabilities: dict[str, Any] = {}
        definitions_path = effective.services.metric.definitions_path
        if definitions_path:
            from openkb_eval.evolve.handoff_catalog_store import load_metric_definitions
            from openkb_eval.evolve.t0_solver import load_registry_from_json

            path = Path(definitions_path)
            if not path.is_absolute():
                path = DEFAULT_PROJECT_ROOT / path
            definitions = load_metric_definitions(path)
            registry_path = Path(effective.services.metric.registry_path)
            if not registry_path.is_absolute():
                registry_path = DEFAULT_PROJECT_ROOT / registry_path
            # 口径用规范编码、注册表可能用页面别名：统一按规范编码匹配。
            from openkb_eval.evolve.metric_ids import to_code

            capabilities = {
                to_code(item.metric_id): item
                for item in load_registry_from_json(registry_path).metrics
            }
        from openkb_eval.evolve.handoff_catalog_store import target_rows
        from openkb_eval.evolve.rules import FileRuleRepository

        resolved, default_window = _resolve_rules(rules_path, effective)
        runtime_targets = target_rows(
            FileRuleRepository(resolved, default_window=default_window).load_active()
        )
        return runtime.run(
            {},
            run_id=run_id,
            rules_path=rules_path,
            max_rounds=max_rounds,
            llm_call_limit=llm_call_limit,
            trigger_level=trigger_level,
            catalog_snapshot=tools.catalog,
            metric_tool=tools.metric,
            registry=tools.registry,
            is_mock=False,
            system_code=effective.services.target,
            adapter_code=effective.services.adapter_id,
            adapter_name=effective.services.adapter_id,
            endpoint=effective.services.probe.base_url,
            mode=effective.services.adapter_mode,
            llm_client=llm_client,
            perception_input=replay_input,
            authorized_targets=authorized,
            settings=effective,
            incident_store=incident_store,
            case_reader=tools.metric.case_rows,
            metric_definitions=definitions,
            metric_capabilities=capabilities or None,
            metric_targets=runtime_targets,
            sources=RunSources(
                llm="online", perception_input=input_source,
                probe="live", metric="live", dataset="live", persistence="local_sqlite",
            ),
            on_stage=on_stage,
            target_state=target_state,
            evaluation_k=evaluation_k,
            state_meta=state_meta,
        )


def _run_live_demo(
    *,
    rules_path: str | Path | None,
    run_id: str,
    llm_call_limit: int | None,
    max_rounds: int,
    incident_db: str | Path | None,
    run_db: str | Path | None,
    proposal_db: str | Path | None,
    catalog_snapshot: DatasetCatalogSnapshot | None,
    settings: AgentSettings | None,
    trigger_level: TriggerLevel,
    replay_input: PerceptionInput | None,
    shared_input: tuple[Path, str] | None,
    shared_batch: Any | None,
    ruleset: RuleSet | None,
    stage_observer: Callable[[StageName, int], None] | None = None,
) -> AgentRunResult:
    """默认入口：真实 LLM + 真实 Probe/Dataset/Metric，缺配置直接失败。"""
    from openkb_eval.evolve.agent_runtime import AgentRuntime
    from openkb_eval.evolve.live_services import validate_services
    from openkb_eval.evolve.llm.openai_compat import OpenAICompatClient

    if catalog_snapshot is not None:
        raise ConfigError(
            "真实联调不接受调用方注入的目录快照；目录由 dataset.list 实时读取",
            error_code="DEMO_MODE_CONFLICT",
        )
    if run_db is not None or proposal_db is not None:
        raise ConfigError(
            "真实联调默认只写运行记录；请使用 --mock 走本地验收库，或由独立宿主入口写入正式库",
            error_code="DEMO_MODE_CONFLICT",
        )
    effective_settings = settings if settings is not None else AgentSettings()
    load_env_file(_project_root() / ".env")
    validate_services(effective_settings, trigger_level=trigger_level)

    resolved_rules, default_window = _resolve_rules(rules_path, effective_settings)
    live_ruleset = ruleset or FileRuleRepository(
        resolved_rules, default_window=default_window
    ).load_active()
    if live_ruleset.is_example:
        raise ConfigError(
            "真实联调不能使用示例劣化规则；请在 config/agent.yaml 配置非示例规则文件",
            error_code="LIVE_RULES_REQUIRED",
        )

    live_replay = replay_input
    shared_batch_result = shared_batch
    if shared_batch_result is None and shared_input is not None:
        shared_batch_result = load_shared_batch(*shared_input, live_ruleset)
        live_replay = shared_batch_result.perception_input
    if live_replay is None:
        history_db = effective_settings.services.history_db
        history_run = effective_settings.services.history_run_code
        if history_db and history_run:
            shared_batch_result = load_shared_batch(Path(history_db), history_run, live_ruleset)
            live_replay = shared_batch_result.perception_input
        else:
            raise ConfigError(
                "真实联调需要真实感知输入：请提供 --shared/--replay-run 或配置 "
                "services.history.database_path 与 services.history.run_code",
                error_code="LIVE_PERCEPTION_INPUT_REQUIRED",
            )
    if live_replay.target_id != effective_settings.services.target:
        raise ConfigError(
            "感知输入目标与 services.target 不一致，无法绑定 Metric 作用域",
            error_code="LIVE_TARGET_MISMATCH",
        )

    if incident_db is None:
        incident_db = _default_live_incident_db(run_id)
    model_config = build_llm_config(effective_settings)
    endpoint = urlsplit(model_config.base_url)
    host = endpoint.hostname or ""
    if (endpoint.scheme not in ("http", "https") or not host
            or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment
            or host in {"example.com", "example.org", "example.net"}
            or host.endswith((".example.com", ".example.org", ".example.net", ".test", ".invalid"))):
        raise ConfigError("请配置可用的模型服务地址；不接受示例域名或带凭据的 URL",
                          error_code="DEMO_MODEL_ENDPOINT_INVALID")

    with ExitStack() as resources:
        runtime = resources.enter_context(
            AgentRuntime.connect(effective_settings, run_id=run_id, level=trigger_level)
        )
        llm_client = resources.enter_context(OpenAICompatClient(model_config))
        result = runtime.run(
            data=live_replay, rules=live_ruleset, llm=llm_client,
            local_db=Path(incident_db), llm_call_limit=llm_call_limit,
            max_rounds=max_rounds,
            input_source="shared" if shared_batch_result is not None else "replay",
            source_db=shared_input[0] if shared_input is not None else None,
            stage_observer=stage_observer,
        )
        if shared_batch_result is not None:
            result.shared_input = shared_batch_result
        return result


def live_authorized_targets(settings: AgentSettings) -> frozenset[tuple[str, Any, str]]:
    """把配置里显式授权的提案目标转换为 EvolutionStage 的授权集合。"""
    from openkb_eval.agent_core.models import ProposalType

    targets: set[tuple[str, Any, str]] = set()
    target_id = settings.services.target
    for item in settings.services.authorized_targets:
        try:
            proposal_type = ProposalType(item["proposal_type"])
        except (KeyError, ValueError):
            raise ConfigError(
                f"services.authorized_targets 含非法 proposal_type: {item!r}",
                error_code="CONFIG_INVALID",
            ) from None
        targets.add((target_id, proposal_type, item["target_component"]))
    return frozenset(targets)


def _default_live_incident_db(run_id: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    return DEFAULT_PROJECT_ROOT / "results" / f"live-{run_id}-{stamp}-incidents.sqlite"


def _open_incident_store(incident_db: str | Path | None) -> Any | None:
    """按路径打开文件型事件存储；``None`` 表示不持久化。

    路径为 ``:memory:`` 时返回 ``InMemoryIncidentStore``（仅测试用，``durable=False``）。
    """
    if incident_db is None:
        return None
    if str(incident_db) == ":memory:":
        return InMemoryIncidentStore()
    path = Path(incident_db)
    path.parent.mkdir(parents=True, exist_ok=True)
    return SqliteIncidentStore(path)


def _result_artifact(result: AgentRunResult, replay: ReplayBatch | None) -> dict[str, Any]:
    """Export only structural plan and validation facts, not model-generated text or tool params."""
    record: dict[str, Any] = {
        "run_id": result.log.run_id,
        "terminal_state": result.log.terminal_state.value,
        "completed_scope": result.log.completed_scope,
        "rules_version": result.log.rules_version,
        "sources": result.log.sources.model_dump() if result.log.sources else None,
        "calls": result.log.total_cost.model_dump(),
        "stages": [dict(stage=r.stage.value, status=r.status, llm_calls=r.llm_calls)
                   for r in result.log.stages],
        "error_code": (result.error or {}).get("error_code"),
    }
    if result.context.recipe is not None:
        recipe = result.context.recipe
        record["validated_plan"] = {
            "validation_status": "PASSED",
            "steps": [dict(step_id=s.step_id, tool=s.tool) for s in recipe.steps],
            "correction_count": result.context.budget.plan_validations,
        }
    if replay is not None:
        sample = replay.perception_input.metric_samples[0]
        record["replay"] = {
            "batch_id": sample.batch_ids[0], "target_id": replay.perception_input.target_id,
            "batch_created_at": replay.created_at.isoformat(),
            "dataset_sha256": replay.dataset_sha256,
            "metric_id": sample.metric_id, "dataset_version": sample.dataset_version,
            "metric_version": sample.metric_version, "period": sample.periods[0],
            "value": sample.values[0], "sample_size": sample.sample_sizes[0],
            "status": sample.result_statuses[0],
            "ci": [sample.point_ci_lowers[0], sample.point_ci_uppers[0]],
            "outcome": result.log.perception.outcome.value if result.log.perception else None,
        }
    if result.shared_input is not None:
        batch = result.shared_input
        perception = result.log.perception
        record["shared"] = {
            "run_code": batch.run_code, "target_id": batch.perception_input.target_id,
            "points": [point.export() for point in batch.points],
            "assessment": perception.model_dump(mode="json") if perception else None,
        }
    return record


def _print_summary(result: AgentRunResult) -> None:
    log = result.log
    ctx = result.context
    if log.sources is None:
        print(f"{MOCK_PREFIX} 这是一次模拟运行，不调用真实模型，也不写入正式评测结果。")
        print(f"{MOCK_PREFIX} run_id={log.run_id} terminal_state={log.terminal_state.value}")
        print(f"{MOCK_PREFIX} 模拟 LLM 调用={log.total_cost.llm_calls}  真实模型调用=0")
    else:
        print(f"[DEMO] 依赖来源={log.sources.model_dump_json()}，不写入正式评测结果。")
        print(f"[DEMO] run_id={log.run_id} terminal_state={log.terminal_state.value}")
        print(f"[DEMO] 发起模型请求={log.total_cost.llm_calls}")
    print(f"规则版本={log.rules_version}  completed_scope={log.completed_scope}")
    print("阶段：")
    for record in log.stages:
        print(
            f"  - {record.stage.value:<12} executor={record.executor.value:<13} "
            f"status={record.status:<18} llm={record.llm_calls} probe={record.probe_calls}"
        )

    if log.sources is not None:
        return

    if ctx.incident is not None:
        print(f"Incident: {ctx.incident.incident_id}  refs={ctx.incident.rule_refs}")
    if ctx.recipe is not None:
        print(f"EvalRecipe: {ctx.recipe.recipe_id}  steps={len(ctx.recipe.steps)}")
    if ctx.action_report is not None:
        for step in ctx.action_report.steps:
            print(f"  step {step.step_id} {step.tool:<16} {step.status.value}")
    if ctx.attribution_output is not None:
        attr = ctx.attribution_output.attribution
        rc = attr.root_cause_class.value if attr.root_cause_class else "UNRESOLVED"
        print(f"Attribution: {attr.attribution_id} status={attr.status.value} root_cause={rc}")
    for proposal in ctx.queued_proposals:
        print(
            f"ChangeProposal: {proposal.proposal_id} status={proposal.status.value} "
            f"risk={proposal.risk_level.value} ref={ctx.proposal_refs[proposal.proposal_id]}"
        )
    if ctx.notes and log.sources is None:
        print("运行备注：")
        for note in ctx.notes:
            print(f"  - [{note['stage']}] {note['message']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="OpenKB-Eval EvalAgent 五阶段运行（默认真实联调，--mock 使用 Mock 闭环）"
    )
    parser.add_argument("--scenario", default=str(DEFAULT_SCENARIO), help="场景 YAML 路径")
    parser.add_argument(
        "--rules",
        default=None,
        help="规则 YAML 路径；省略时读 config/agent.yaml 的 perception.rules_path，再退内置默认",
    )
    parser.add_argument("--run-id", default="RUN-MOCK-0001", help="运行标识")
    parser.add_argument(
        "--llm-call-limit",
        type=int,
        default=None,
        help="本循环 LLM 调用上限；省略时按 config/agent.yaml 或触发级别默认（0=明确不限）",
    )
    parser.add_argument("--max-rounds", type=int, default=1, help="诊断轮数上限")
    parser.add_argument(
        "--incident-db",
        default=None,
        help="事件库文件路径（如 data/incidents.db）；省略则不持久化，事故只存在于本次运行",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Agent 配置文件路径；省略时读 config/agent.yaml，文件不存在则用内置默认",
    )
    parser.add_argument(
        "--trigger-level",
        choices=["T0", "T1", "T2", "T3"],
        default="T2",
        help="触发级别（影响默认预算与是否启动诊断闭环；默认 T2）",
    )
    parser.add_argument("--json", action="store_true", help="输出完整运行记录 JSON")
    storage_options = parser.add_mutually_exclusive_group()
    storage_options.add_argument("--proposal-db", type=Path, help="保存 Mock 提案及入队事件的 SQLite 路径")
    storage_options.add_argument("--run-db", type=Path, help="保存 Mock RunLog、提案与生命周期事件的 SQLite 路径")
    storage_options.add_argument("--handoff-db", type=Path, help="SQLite v1.2 五阶段 Mock 验收库")
    parser.add_argument("--payload-dir", type=Path, help="v1.2 证据正文目录")
    parser.add_argument("--writer-wait-ms", type=int, help="v1.2 SQLite 写锁等待毫秒数")
    parser.add_argument(
        "--mock", action="store_true",
        help="显式使用 Mock 工具/规则/模型（否则默认走真实 Probe/Metric/Dataset 联调）",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--online-model", action="store_true", help="仅用内置合成场景验证在线模型")
    modes.add_argument("--replay-run", type=Path, help="回放交付包中的单份 RUN JSON")
    modes.add_argument("--shared", type=Path, help="只读 SQLite v1.3 共享库")
    parser.add_argument("--shared-run", help="感知锚定的共享库 run_code（非报告批次号）")
    parser.add_argument("--replay-questions", type=Path, help="RUN 对应的原始题库文件")
    parser.add_argument("--replay-metric", help="回放指标规范编码或历史编号")
    parser.add_argument("--result-json", type=Path, help="保存脱敏验证记录（新文件，不覆盖）")
    args = parser.parse_args(argv)

    try:
        # 单文件配置：有 config/agent.yaml 就按它跑，没有则回落内置默认。
        settings = load_settings(args.config)
        # 触发级别与另两个真实入口用同一解析函数（非法值给出 CONFIG_INVALID）。
        trigger_level = resolve_trigger_level(args.trigger_level)
        # 负数上限在装配阶段才会以 ValueError 冒出来（退出码 1），与另两个入口的
        # 「流程性失败 = 2」不一致；这里提前按配置错误拦下。
        if args.llm_call_limit is not None and args.llm_call_limit < 0:
            raise ConfigError("--llm-call-limit 不得为负", error_code="CONFIG_INVALID")
        # 启动阶段求解 T0 清单：注册表含 LLM 依赖或清单为空即拒绝启动。
        # 只有 T0 才依赖这份清单；其它级别跑诊断不需要它，因此 T0 缺少注册表时
        # 明确报错，而不是悄悄跳过校验。
        # changelog_mode=alerting 尚未接入，启动期明确拒绝，避免静默按 context_only 跑。
        assert_changelog_mode_supported(settings.perception.changelog_mode)
        resolution = resolve_for_settings(settings)
        if trigger_level is TriggerLevel.T0:
            if resolution is None:
                raise ConfigError(
                    "T0 需要按指标注册表求解指标清单，但未配置 perception.registry_path",
                    error_code="T0_REGISTRY_MISSING",
                )
            print(
                f"[T0] 注册表版本={resolution.registry_version} "
                f"指纹={resolution.registry_digest} 指标数={len(resolution.t0_metrics)}"
            )
        if (args.shared is None) != (not args.shared_run):
            raise ConfigError("共享库须同时提供 --shared 与 --shared-run", error_code="SHARED_CONFIG_INVALID")
        replay = None
        if args.replay_run is not None:
            if args.replay_questions is None or not args.replay_metric:
                raise ConfigError("回放须同时提供 RUN、原始题库和指标", error_code="REPLAY_CONFIG_INVALID")
            replay = load_replay_sample(args.replay_run, args.replay_questions, args.replay_metric)
        elif args.replay_questions is not None or args.replay_metric is not None:
            raise ConfigError("回放题库或指标必须与 --replay-run 一起提供", error_code="REPLAY_CONFIG_INVALID")
        result = run_demo(
            scenario_path=args.scenario,
            rules_path=args.rules,
            run_id=args.run_id,
            llm_call_limit=args.llm_call_limit,
            max_rounds=args.max_rounds,
            incident_db=args.incident_db,
            proposal_db=args.proposal_db,
            run_db=args.run_db,
            handoff_db=args.handoff_db,
            payload_dir=args.payload_dir,
            writer_wait_ms=args.writer_wait_ms,
            settings=settings,
            trigger_level=trigger_level,
            online_model=args.online_model,
            replay_input=replay.perception_input if replay is not None else None,
            shared=(args.shared, args.shared_run) if args.shared is not None else None,
            mock=True if args.mock else None,
        )
        if args.result_json is not None:
            with args.result_json.open("x", encoding="utf-8") as stream:
                json.dump(_result_artifact(result, replay), stream, ensure_ascii=False, indent=2)
                stream.write("\n")
    except (ConfigError, DuplicateRunLogError, OSError, ProposalPersistenceError) as exc:
        # 配置类错误是「流程性失败」，不是程序崩溃：打印原因并返回 2（README 口径）
        print(f"[CONFIG-ERROR] {exc}", file=sys.stderr)
        return EXIT_FLOW_FAILURE
    except sqlite3.Error:
        print("[STORAGE-ERROR] 运行记录的 SQLite 写入或回读失败", file=sys.stderr)
        return EXIT_FLOW_FAILURE

    _print_summary(result)
    if args.json:
        print(result.log.model_dump_json(indent=2) if result.log.sources is None else
              json.dumps(_result_artifact(result, replay), ensure_ascii=False, indent=2))
    return _EXIT_CODES.get(result.log.terminal_state, EXIT_FLOW_FAILURE)


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    sys.exit(main())
