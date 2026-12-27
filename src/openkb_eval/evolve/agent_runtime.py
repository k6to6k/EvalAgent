"""装配真实工具与现有 Runner；只向本地 Agent 日志库写入。"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from openkb_eval.agent_core.agent_settings import AgentSettings
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import AgentRunTerminalState, RunSources, StageName, TriggerLevel
from openkb_eval.agent_core.persistence import DuplicateRunLogError, SqliteRunLogStore
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve import live_services
from openkb_eval.evolve.artifacts import SqliteArtifactStore
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.incident_store_sqlite import SqliteIncidentStore
from openkb_eval.evolve.llm.base import LLMClient
from openkb_eval.evolve.loop import AgentRunResult
from openkb_eval.evolve.proposal_store import SqliteProposalStore
from openkb_eval.evolve.rules import RuleSet
from openkb_eval.evolve.stages.base import StageOutcome
from openkb_eval.evolve.stages.perception import PerceptionInput
from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage

_LOCAL_TABLES = frozenset({
    "agent_run_log", "incident", "incident_key", "incident_run", "incident_observation",
    "incident_status_event", "change_proposal", "proposal_lifecycle_event", "evolution_archive",
    "agent_artifact",
})


def _local_path(path: Path) -> Path:
    if not path.name or path.name == ":memory:":
        raise ConfigError("真实联调需要本地持久化文件", error_code="LOCAL_RUN_DB_REQUIRED")
    path = path.resolve()
    if path.exists():
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                objects = set(db.execute(
                    "SELECT type, name FROM sqlite_master "
                    "WHERE type != 'index' AND substr(name, 1, 7) != 'sqlite_'"
                ))
                allowed = {("table", name) for name in _LOCAL_TABLES}
        except sqlite3.Error as exc:
            raise ConfigError("无法核验本地运行库", error_code="LOCAL_RUN_DB_INVALID") from exc
        if not objects or not objects <= allowed:
            raise ConfigError("运行日志不能写入共享库或交接库", error_code="SHARED_WRITE_UNSUPPORTED")
    return path


class _CatalogPlanning(PlanningStage):
    """基础校验与修正通过后，按本轮目录与采样复核计划中的 metric 步骤。"""

    def __init__(
        self, client: LLMClient, registry: ToolRegistry, data: PlanningInput,
        metric: Any, **options: Any,
    ) -> None:
        super().__init__(client, registry, data, **options)
        self.metric = metric

    def run(self, ctx: RunContext) -> StageOutcome:
        outcome = super().run(ctx)
        if outcome.terminal_state is not None or outcome.status != "PLAN_OK" or ctx.recipe is None:
            return outcome
        errors = self.metric.plan_errors(ctx)
        if not errors:
            return outcome
        ctx.recipe = None
        ctx.add_note("planning", "指标与本轮题库或采样不匹配", errors=list(errors))
        return StageOutcome(
            stage=self.name, status="PLAN_FAILED",
            terminal_state=AgentRunTerminalState.PLAN_FAILED,
            message="，".join(errors), llm_calls=outcome.llm_calls,
            extra={**outcome.extra, "errors": list(errors)},
        )


class _ArtifactSink:
    """包装任意阶段，在归因阶段结束后保存归因结果。"""

    def __init__(self, stage: Any, artifacts: SqliteArtifactStore, run_id: str) -> None:
        self.stage = stage
        self.artifacts = artifacts
        self.run_id = run_id
        self.name = stage.name
        self.executor = stage.executor

    def run(self, ctx: RunContext) -> StageOutcome:
        outcome = self.stage.run(ctx)
        if self.name is StageName.ATTRIBUTING:
            self.artifacts.save_attribution(self.run_id, ctx.round, ctx.attribution_output)
        return outcome


@dataclass(frozen=True)
class AgentRuntime:
    """复用既有 HTTP 工具与五阶段 Runner，不导入共享库写入模块。"""

    settings: AgentSettings
    run_id: str
    level: TriggerLevel
    tools: live_services.LiveTooling

    @classmethod
    @contextmanager
    def connect(
        cls, settings: AgentSettings, *, run_id: str, level: TriggerLevel,
    ) -> Iterator[AgentRuntime]:
        live_services.validate_services(settings, trigger_level=level)
        with live_services.build_live_tools(settings, run_id=run_id, level=level) as tools:
            yield cls(settings, run_id, level, tools)

    def planning_input(self) -> PlanningInput:
        names = tuple(spec.name for spec in self.tools.registry.list_specs())
        summary = dict.fromkeys(names, "available")
        if "probe.capability" in names:
            summary["probe.capability"] = self.tools.probe_version
        if "dataset.list" in names:
            summary["dataset.list"] = json.dumps([
                item.model_dump(mode="json", include={"dataset_id", "dataset_version", "track", "case_count"})
                for item in self.tools.catalog.items
            ], ensure_ascii=False)
        if "metric.run" in names:
            bind_catalog = getattr(self.tools.metric, "bind_catalog", None)
            summary["metric.run"] = (
                json.dumps(bind_catalog(self.tools.catalog), ensure_ascii=False, sort_keys=True)
                if callable(bind_catalog) else "available"
            )
        return PlanningInput(names, summary)

    def planning_factory(self, artifacts: Any = None) -> Any:
        """供 build_runner 装配带题库交叉校验的规划阶段，并沿用规划配置。

        传入 ``artifacts`` 时，每个校验过的计划（含失败版本）都会落本地留痕。
        """
        options = {
            "forbidden_tool_prefixes": self.settings.planning.forbidden_tool_prefixes,
            "max_probe_steps": self.settings.planning.max_probe_steps,
        }

        def build(
            client: LLMClient, registry: ToolRegistry, data: PlanningInput,
        ) -> _CatalogPlanning:
            if artifacts is not None:
                options["recipe_observer"] = (
                    lambda ctx, recipe, errors: artifacts.save_recipe(
                        self.run_id, ctx.round, recipe, errors,
                    )
                )
            return _CatalogPlanning(client, registry, data, self.tools.metric, **options)

        return build

    def run(
        self, *, data: PerceptionInput, rules: RuleSet, llm: LLMClient, local_db: Path,
        input_source: Literal["shared", "replay"], llm_call_limit: int | None = None,
        max_rounds: int = 1, source_db: Path | None = None,
        stage_observer: Any | None = None,
    ) -> AgentRunResult:
        """执行一轮诊断；仅在本地保存运行、事件和待人工审批提案。"""
        from openkb_eval.evolve.demo import build_runner, live_authorized_targets

        if rules.is_example or data.is_mock or any(sample.is_mock for sample in data.metric_samples):
            raise ConfigError("真实联调不接受示例规则或模拟输入", error_code="LIVE_INPUT_INVALID")
        if data.target_id != self.settings.services.target:
            raise ConfigError("感知输入目标与 services.target 不一致", error_code="LIVE_TARGET_MISMATCH")
        history_db = self.settings.services.history_db
        for protected in (source_db, Path(history_db) if history_db else None):
            if protected is not None and (
                local_db.resolve() == protected.resolve()
                or (local_db.exists() and protected.exists() and local_db.samefile(protected))
            ):
                raise ConfigError("运行日志不能写入历史输入库", error_code="SHARED_WRITE_UNSUPPORTED")
        path = _local_path(local_db)
        targets = live_authorized_targets(self.settings)
        # G3：真实配置状态 + 固定评测 K（确定性读取），供归因提示词注入与 before 校验。
        from openkb_eval.evolve.target_capability import (
            attribution_state_from_catalog,
            build_target_capability_catalog,
        )
        try:
            _capability_catalog = build_target_capability_catalog(settings=self.settings)
            _target_state, _evaluation_k, _state_meta = attribution_state_from_catalog(_capability_catalog)
        except Exception as exc:  # noqa: BLE001 - 能力/状态不可读不阻塞诊断（target_state=None）
            _target_state, _evaluation_k, _state_meta = None, None, None
            # G3：区分「配置读取异常」与「能力不支持」——读取异常留日志，
            # 能力不支持（attribution_state_from_catalog 正常返回 None）不报异常。
            logging.getLogger(__name__).warning(
                "G3 capability read failed: %s: %s", type(exc).__name__, str(exc)[:200],
            )
        if targets:
            from openkb_eval.evolve.approval_guard import ApprovalRoster

            ApprovalRoster.from_settings(self.settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        with ExitStack() as resources:
            logs = resources.enter_context(SqliteRunLogStore(path))
            if logs.get(self.run_id) is not None:
                raise DuplicateRunLogError("该运行编号已有本地日志")
            incidents = SqliteIncidentStore(path)
            resources.callback(incidents.close)
            proposals = resources.enter_context(SqliteProposalStore(path)) if targets else None
            artifacts = SqliteArtifactStore(path)
            resources.callback(artifacts.close)
            runner, _ = build_runner(
                {}, run_id=self.run_id, llm_call_limit=llm_call_limit, is_mock=False,
                max_rounds=max_rounds,
                incident_store=incidents, run_log_store=logs, proposal_store=proposals,
                catalog_snapshot=self.tools.catalog, settings=self.settings, llm_client=llm,
                replay_input=data, ruleset=rules, registry=self.tools.registry,
                perception_only=False, authorized_targets=targets, changelog_summary="",
                planning_input=self.planning_input(),
                planning_factory=self.planning_factory(artifacts),
                target_state=_target_state, evaluation_k=_evaluation_k, state_meta=_state_meta,
                stage_transform=lambda stage: _ArtifactSink(stage, artifacts, self.run_id),
                stage_observer=stage_observer,
                sources=RunSources(
                    llm="online", perception_input=input_source, probe="live", metric="live",
                    dataset="live", persistence="local_sqlite",
                ),
            )
            return runner.run(
                run_id=self.run_id, target_id=data.target_id, trigger_level=self.level,
                trigger_source="demo-live",
            )
