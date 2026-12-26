"""在交接包 SQLite（v1.3 口径）上跑五阶段：默认 Mock 验收库，可装配真实运行。

``is_mock=True``（默认）保持既有 Mock 夹具行为；``is_mock=False`` 时使用真实身份
（``system_code`` / ``adapter_code``）、真实工具与真实感知输入，写入的是同一套表。
"""

from __future__ import annotations

import argparse
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any, Mapping

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import EvalRecipe, StageName, ToolLayer, ToolSideEffect, TriggerLevel
from openkb_eval.agent_core.persistence import DuplicateRunLogError
from openkb_eval.agent_core.registry import Tool, ToolRegistry
from openkb_eval.agent_core.tool_result import ToolOutput
from openkb_eval.evolve.context import RunContext, utcnow
from openkb_eval.evolve.dataset_catalog import (
    AccessBoundary,
    DatasetCatalogItem,
    DatasetCatalogSnapshot,
    SamplingConstraints,
)
from openkb_eval.evolve.demo import (
    DEFAULT_RULES,
    DEFAULT_SCENARIO,
    _EXIT_CODES,
    build_runner,
    load_scenario,
)
from openkb_eval.evolve.handoff_action_store import ActionScope, HandoffActionStore
from openkb_eval.evolve.handoff_projection import case_result_rows
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore, proposal_drafts
from openkb_eval.evolve.handoff_run_store import (
    DEFAULT_DDL,
    DEFAULT_WRITER_WAIT_MS,
    HandoffRunStore,
    initialize_v12,
)
from openkb_eval.evolve.loop import AgentRunResult
from openkb_eval.evolve.proposal_store import ProposalPersistenceError
from openkb_eval.evolve.stages.action import ActionExecutionPolicy, ActionStage
from openkb_eval.evolve.stages.base import Stage, StageOutcome
from openkb_eval.evolve.stages.perception import PerceptionStage
from openkb_eval.evolve.tools.handoff_metric import (
    AsyncMockMetricRunTool,
    MetricTaskPolicy,
    MockMetricTaskService,
)
from openkb_eval.evolve.tools.mock_tools import MockAuditTool, MockRetrieveTool, build_mock_registry

def _mock_catalog(scenario: dict[str, Any], run_id: str) -> DatasetCatalogSnapshot:
    """Derive the Mock directory from fixture input, independently of the LLM's plan."""
    versions: dict[str, str] = {}
    for sample in scenario["metric_samples"]:
        dataset, _, version = sample["dataset_version"].partition("@")
        if dataset and version:
            if versions.setdefault(dataset, version) != version:
                raise ValueError(f"{dataset} 有多个 Mock 版本，请提供当前 Dataset 快照")
    return DatasetCatalogSnapshot(
        request_id=f"mock-handoff-catalog-{run_id}",
        fetched_at=utcnow(),
        items=tuple(
            DatasetCatalogItem(
                dataset_id=dataset,
                dataset_version=version,
                name=f"{dataset}（Mock）",
                track="PRIVATE",
                group="retrieval_qa",
                version_locked=False,
                case_schema_ref=f"mock-schema://{dataset}",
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
                case_count=1000,
            )
            for dataset, version in sorted(versions.items())
        ),
    )


class _ObservedStage:
    def __init__(
        self, stage: Stage, observe: Callable[[RunContext, StageOutcome], None],
    ) -> None:
        self.name = stage.name
        self.executor = stage.executor
        self._stage = stage
        self._observe = observe

    def run(self, ctx: RunContext) -> StageOutcome:
        outcome = self._stage.run(ctx)
        self._observe(ctx, outcome)
        return outcome


class HandoffEvolutionRuntime:
    """Isolated v1.3 runtime. Runs sharing a file wait for its single writer.

    默认仍是 Mock 验收库（身份带 ``MOCK-`` 前缀、证据来源为模拟）；真实运行传入
    ``is_mock=False`` 与真实的 ``system_code`` / ``adapter_code`` / ``operator``，
    并把真实 Probe / Metric 工具与目录快照注入 ``run``。
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        payload_dir: Path,
        *,
        ddl: Path = DEFAULT_DDL,
        writer_wait_ms: int = DEFAULT_WRITER_WAIT_MS,
        required_signatures: int | None = None,
    ) -> None:
        if connection.in_transaction:
            raise ValueError("初始化模拟运行前请结束现有事务")
        self.connection = connection
        self.payload_dir = payload_dir
        initialize_v12(connection, ddl, writer_wait_ms=writer_wait_ms)
        self.proposal_store = FormalProposalStore(
            connection, required_signatures=required_signatures, payload_root=payload_dir,
        )

    def run(
        self,
        scenario: dict[str, Any],
        *,
        run_id: str,
        rules_path: Path = DEFAULT_RULES,
        max_rounds: int = 1,
        llm_call_limit: int = 0,
        trigger_level: TriggerLevel = TriggerLevel.T2,
        catalog_snapshot: DatasetCatalogSnapshot | None = None,
        metric_tool: Tool | None = None,
        metric_policy: MetricTaskPolicy | None = None,
        probe_tools: Sequence[Tool] | None = None,
        action_policy: ActionExecutionPolicy | None = None,
        adapter_id: int | None = None,
        baseline_run_id: int | None = None,
        is_mock: bool = True,
        system_code: str | None = None,
        adapter_code: str | None = None,
        adapter_name: str | None = None,
        endpoint: str | None = None,
        mode: str = "blackbox",
        operator: str | None = None,
        llm_client: Any | None = None,
        planning_input: Any | None = None,
        planning_factory: Any | None = None,
        case_reader: Callable[[Any], list[dict[str, Any]]] | None = None,
        perception_input: Any | None = None,
        authorized_targets: Any | None = None,
        changelog_summary: str | None = None,
        settings: Any | None = None,
        registry: ToolRegistry | None = None,
        incident_store: Any | None = None,
        sources: Any | None = None,
        metric_definitions: Any | None = None,
        metric_capabilities: Any | None = None,
        metric_targets: Any | None = None,
        on_stage: Any | None = None,
        target_state: Mapping[str, Any] | None = None,
        evaluation_k: Mapping[str, int] | None = None,
        state_meta: Mapping[str, Any] | None = None,
    ) -> AgentRunResult:
        """Assemble dependencies and commit the complete observed run.

        ``is_mock=False`` 为真实运行：必须提供 ``system_code`` / ``adapter_code``，
        且 ``metric_tool`` / ``probe_tools`` / ``catalog_snapshot`` 由调用方注入真实实现；
        缺一项即报错，绝不静默退回 Mock。
        """
        if not run_id.strip() or max_rounds < 1 or llm_call_limit < 0:
            raise ValueError("run_id 必须非空，max_rounds 至少为 1，LLM 调用上限不得为负")
        if trigger_level not in (TriggerLevel.T2, TriggerLevel.T3):
            raise ValueError("evolution_loop 只接收 T2 和 T3")
        if type(is_mock) is not bool:
            raise ValueError("is_mock 必须为布尔值")
        if self.connection.in_transaction:
            raise ValueError("模拟运行需要自己管理事务")
        target_id = str(
            scenario.get("target_id")
            or (system_code if not is_mock else None)
            or "SYS-MOCK-001"
        )
        if not is_mock:
            missing = [
                name for name, value in (
                    ("system_code", system_code), ("adapter_code", adapter_code),
                    ("catalog_snapshot", catalog_snapshot), ("metric_tool", metric_tool),
                    ("registry/probe_tools", registry if registry is not None else probe_tools),
                ) if value is None or (isinstance(value, str) and not value.strip())
            ]
            if missing:
                raise ValueError("真实运行缺少装配项：" + "、".join(missing))
        snapshot = catalog_snapshot
        if snapshot is None:
            snapshot = _mock_catalog(scenario, run_id)
        if registry is None and metric_tool is None:
            metric_tool = AsyncMockMetricRunTool(
                MockMetricTaskService(scenario.get("metrics", {})), policy=metric_policy,
            )
        if registry is None and probe_tools is None:
            probe_tools = (
                MockAuditTool(scenario.get("audit", {})),
                MockRetrieveTool(scenario.get("retrieve", {})),
            )
        if registry is None:
            registry, _ = build_mock_registry(
                scenario, metric_tool=metric_tool, probe_tools=probe_tools,
            )
        if not is_mock and planning_factory is None and llm_client is None:
            raise ValueError("真实运行需要真实的规划客户端或规划工厂")
        if not is_mock and perception_input is None:
            raise ValueError("真实运行需要真实的感知输入（replay / shared 批次）")
        probe_names = tuple(
            spec.name.removeprefix("probe.") for spec in registry.list_specs()
            if spec.layer is ToolLayer.PROBE and spec.side_effects is ToolSideEffect.READ_ONLY
        )
        # Mock 验收库保持既有重试夹具；真实运行不覆盖，沿用阶段按配置装配的策略。
        policy = action_policy
        if policy is None and is_mock:
            policy = ActionExecutionPolicy(
                max_attempts=4, retry_delay_ms=20, max_retry_delay_ms=100,
            )
        # Wait for SQLite's writer lock before starting the run or creating evidence files.
        self.connection.execute("BEGIN IMMEDIATE")
        action_store: HandoffActionStore | None = None
        try:
            run_store = HandoffRunStore(
                self.connection, run_id=run_id, target_id=target_id, level=trigger_level,
                llm_call_limit=llm_call_limit, probes=probe_names,
                adapter_id=adapter_id, baseline_run_id=baseline_run_id,
                is_mock=is_mock, system_code=system_code, adapter_code=adapter_code,
                adapter_name=adapter_name, endpoint=endpoint, mode=mode, operator=operator,
            )
            # 阶段三：指标口径与目标线在跑前登记，供 run_metric.target_value 快照回溯。
            if metric_definitions is not None:
                run_store.upsert_metric_definitions(
                    metric_definitions, metric_capabilities or {},
                )
            if metric_targets is not None:
                run_store.upsert_metric_targets(
                    metric_targets, system_id=run_store.system_id,
                    effective_from=utcnow().isoformat(),
                )

            def scope(ctx: RunContext) -> ActionScope:
                return ActionScope(
                    run_store.loop_id, run_store.recipe_ids[ctx.round],
                    run_store.probe_batch(ctx.round),
                )

            def metric_batch(ctx: RunContext, output: ToolOutput) -> int | None:
                data = output.payload
                batch = data.get("batch_id")
                if (not isinstance(batch, str) or not batch
                    or data.get("diagnostic_id") != f"{ctx.run_id}-r{ctx.round}"):
                    return None
                status = data.get("provider_task_status")
                if status is None:
                    return run_store.metric_batch(batch)
                if not isinstance(status, str) or status not in {"completed", "partial", "failed"}:
                    return None
                provenance = data.get("provenance")
                level = provenance.get("trigger_level") if isinstance(provenance, dict) else None
                return run_store.metric_batch(
                    batch, status=status, level=TriggerLevel(level) if level is not None else None,
                )

            def project_metric(
                ctx: RunContext, action_scope: ActionScope, step: Any, output: ToolOutput,
            ) -> None:
                # run_metric 归属指标批次（metric.run 产出的 run），不是探针批次。
                batch_run_id = metric_batch(ctx, output)
                if batch_run_id is None:
                    batch_run_id = run_store.probe_batches.get(ctx.round)
                if batch_run_id is None:
                    return
                payload = output.payload if isinstance(output.payload, dict) else {}
                datasets = payload.get("datasets")
                code = None
                if isinstance(datasets, list) and datasets and isinstance(datasets[0], dict):
                    code = datasets[0].get("dataset_id")
                elif isinstance(payload.get("dataset_version"), str):
                    code = payload["dataset_version"].partition("@")[0] or None
                item = snapshot.find(code) if isinstance(code, str) else None
                total = item.case_count if item is not None else None
                rows = None
                gap = None
                if case_reader is not None:
                    try:
                        rows = case_result_rows(case_reader(output.payload))
                    except Exception as exc:  # 逐题失败降级为 partial，不拖垮整轮
                        gap = f"逐题未投影：{exc}"
                try:
                    run_store.project_metric_result(
                        recipe_id=action_scope.recipe_id, round_no=ctx.round,
                        batch_run_id=batch_run_id, payload=output.payload,
                        total_cases=total, case_rows=rows, case_gap=gap,
                    )
                except Exception as exc:
                    # 投影失败只记录，不改写指标步骤本身的结果：诊断结论仍以结构化证据为准。
                    run_store.record_projection_failure(
                        recipe_id=action_scope.recipe_id, round_no=ctx.round,
                        metric_code=str(payload.get("metric_id") or "<unknown>"), reason=str(exc),
                    )

            action_store = HandoffActionStore(
                self.connection, self.payload_dir, scope, metric_run_id=metric_batch,
                is_mock=is_mock, metric_observer=project_metric,
            )
            action_store.create_schema()
            result = self._execute(
                scenario, run_store=run_store, action_store=action_store, registry=registry,
                snapshot=snapshot, policy=policy, target_id=target_id,
                rules_path=rules_path, max_rounds=max_rounds, llm_client=llm_client,
                planning_input=planning_input, planning_factory=planning_factory,
                perception_input=perception_input, authorized_targets=authorized_targets,
                changelog_summary=changelog_summary, settings=settings,
                incident_store=incident_store, sources=sources,
                on_stage=on_stage,
                target_state=target_state, evaluation_k=evaluation_k, state_meta=state_meta,
            )
            self.connection.execute("COMMIT")
        except BaseException:
            try:
                if action_store is not None:
                    action_store.rollback_payloads()
            finally:
                if self.connection.in_transaction:
                    self.connection.execute("ROLLBACK")
            raise
        action_store.commit_payloads()
        return result

    def _execute(
        self,
        scenario: dict[str, Any],
        *,
        run_store: HandoffRunStore,
        action_store: HandoffActionStore,
        registry: ToolRegistry,
        snapshot: DatasetCatalogSnapshot,
        policy: ActionExecutionPolicy,
        target_id: str,
        rules_path: Path,
        max_rounds: int,
        llm_client: Any | None = None,
        planning_input: Any | None = None,
        planning_factory: Any | None = None,
        perception_input: Any | None = None,
        authorized_targets: Any | None = None,
        changelog_summary: str | None = None,
        settings: Any | None = None,
        incident_store: Any | None = None,
        sources: Any | None = None,
        on_stage: Any | None = None,
        target_state: Mapping[str, Any] | None = None,
        evaluation_k: Mapping[str, int] | None = None,
        state_meta: Mapping[str, Any] | None = None,
    ) -> AgentRunResult:
        write_errors: list[Exception] = []

        def persist(write: Callable[[], None]) -> None:
            try:
                write()
            except Exception as exc:
                write_errors.append(exc)
                raise

        def observe_recipe(ctx: RunContext, recipe: EvalRecipe, errors: tuple[str, ...]) -> None:
            persist(lambda: run_store.capture_recipe(ctx, recipe, errors))

        def capture_attribution(ctx: RunContext, outcome: StageOutcome) -> None:
            codes = action_store.evidence_codes(ctx)
            attribution_id = run_store.capture_attribution(
                ctx, outcome, codes, action_store.read_payload,
            )
            if attribution_id is not None:
                self.proposal_store.save_drafts(
                    run_store.loop_id, attribution_id, proposal_drafts(ctx), evidence_codes=codes,
                )

        def observe_stage(stage: Stage) -> Stage:
            if isinstance(stage, PerceptionStage):
                if incident_store is not None:
                    stage.incident_store = incident_store
                wrapped: Stage = _ObservedStage(
                    stage, lambda ctx, _: persist(lambda: run_store.capture_event(ctx, stage.ruleset)),
                )
            elif stage.name is StageName.ACTING:
                # 保留装配阶段算出的授权集合与重试策略，只补观测回调。
                wrapped = ActionStage(
                    registry, policy=policy or stage.policy, step_observer=action_store,
                    operation_authorized_tools=stage.operation_authorized_tools,
                )
            elif stage.name is StageName.ATTRIBUTING:
                wrapped = _ObservedStage(
                    stage, lambda ctx, outcome: persist(lambda: capture_attribution(ctx, outcome)),
                )
            else:
                wrapped = stage
            if on_stage is not None:
                # 阶段结束后的回调（只在开始回调之外再报一次结束 → 逐阶段耗时）。
                _name = stage.name
                wrapped = _ObservedStage(
                    wrapped, lambda ctx, _outcome: on_stage(_name, ctx.round, "end"),
                )
            return wrapped

        runner, _ = build_runner(
            scenario, run_id=run_store.run_id, rules_path=rules_path,
            llm_call_limit=run_store.llm_call_limit, max_rounds=max_rounds,
            proposal_store=self.proposal_store, run_log_store=run_store,
            catalog_snapshot=snapshot, registry=registry,
            recipe_observer=observe_recipe,
            stage_transform=observe_stage,
            is_mock=run_store.is_mock, llm_client=llm_client,
            replay_input=perception_input, authorized_targets=authorized_targets,
            changelog_summary=changelog_summary, settings=settings, sources=sources,
            planning_input=planning_input, planning_factory=planning_factory,
            # 交接运行时总是跑完整五阶段：回放输入只是感知来源，不停在感知。
            perception_only=False,
            # G3：真实配置状态 + 固定评测 K（与 B 执行器同源），传给归因阶段。
            target_state=target_state, evaluation_k=evaluation_k, state_meta=state_meta,
            # 每阶段开始前回调（loop.py `_execute_stage`）→ 实时进度（run_shared_diagnostics.on_stage）。
            stage_observer=(
                (lambda stage_name, round_no: on_stage(stage_name, round_no, "start"))
                if on_stage is not None else None
            ),
        )
        result = runner.run(
            run_id=run_store.run_id, target_id=target_id, trigger_level=run_store.level,
        )
        if action_store.write_error is not None:
            raise action_store.write_error
        if write_errors:
            raise write_errors[0]
        for outcome in result.stage_outcomes:
            if outcome.status == "PERSISTENCE_FAILED":
                raise ProposalPersistenceError(outcome.message)
        return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="五阶段联调 SQLite v1.2 Mock 模拟")
    parser.add_argument("--db", type=Path, required=True, help="独立模拟数据库路径")
    parser.add_argument("--payload-dir", type=Path, required=True, help="Mock 证据正文目录")
    parser.add_argument("--ddl", type=Path, default=DEFAULT_DDL, help="交接包 SQLite v1.2 DDL")
    parser.add_argument("--scenario", type=Path, default=DEFAULT_SCENARIO)
    parser.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    parser.add_argument("--run-id", default="RUN-HANDOFF-0001")
    parser.add_argument("--max-rounds", type=int, default=1)
    parser.add_argument("--llm-call-limit", type=int, default=0)
    parser.add_argument(
        "--writer-wait-ms", type=int, default=DEFAULT_WRITER_WAIT_MS,
        help="SQLite 等待写锁的毫秒数（默认 30000）",
    )
    args = parser.parse_args(argv)
    try:
        scenario = load_scenario(args.scenario)
        with closing(sqlite3.connect(args.db)) as connection:
            runtime = HandoffEvolutionRuntime(
                connection, args.payload_dir, ddl=args.ddl, writer_wait_ms=args.writer_wait_ms,
            )
            result = runtime.run(
                scenario, run_id=args.run_id, rules_path=args.rules,
                max_rounds=args.max_rounds, llm_call_limit=args.llm_call_limit,
            )
    except (
        ConfigError, DuplicateRunLogError, ProposalPersistenceError, sqlite3.Error, OSError, ValueError,
    ) as exc:
        parser.exit(2, f"[MOCK-RUN] {exc}\n")
    print(result.log.model_dump_json(indent=2))
    return _EXIT_CODES[result.log.terminal_state]


if __name__ == "__main__":
    raise SystemExit(main())
