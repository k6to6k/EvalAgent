"""W1.3 live five-stage run into the formal handoff store.

Reuses AgentRuntime's real Probe/Dataset/Metric/LLM assembly and
HandoffEvolutionRuntime's FormalProposalStore so a live LLM proposal is queued
directly in the same handoff DB read by formal_server.py.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from openkb_eval.agent_core.agent_settings import AgentSettings
from openkb_eval.agent_core.models import RunSources, ToolLayer, TriggerLevel
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.agent_runtime import AgentRuntime
from openkb_eval.evolve.entry_config import build_llm_config
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
from openkb_eval.evolve.incident_merge import IncidentResolution
from openkb_eval.evolve.llm.openai_compat import OpenAICompatClient
from openkb_eval.evolve.rules import FileRuleRepository
from openkb_eval.evolve.shared_input import load_shared_batch
from openkb_eval.evolve.demo import live_authorized_targets
from openkb_eval.evolve.stages.planning import PlanningInput


class _HandoffIncidentStore:
    """Connection-local durable resolution; HandoffRunStore writes the event in the same transaction."""

    durable = True

    def resolve(self, draft: Any, *, keys: tuple[str, ...], run_id: str,
                validate_resolved: Any = None) -> IncidentResolution:
        if validate_resolved is not None:
            validate_resolved(draft)
        return IncidentResolution(draft, "created")


def run_live_handoff(
    settings: AgentSettings,
    *,
    connection: sqlite3.Connection,
    payload_dir: Path,
    run_id: str,
    rules_path: str | Path | None = None,
    max_rounds: int = 1,
    llm_call_limit: int = 8,
    level: TriggerLevel = TriggerLevel.T2,
    include_probes: bool = True,
    include_dataset: bool = True,
) -> Any:
    """Run real services + real LLM and persist the observed proposal in handoff DB.

    Raises on missing live config instead of falling back to mock.  An
    insufficient-evidence LLM outcome is a valid run but produces no proposal.
    """
    host = HandoffEvolutionRuntime(connection, Path(payload_dir))
    rules = FileRuleRepository(
        rules_path or settings.perception.rules_path,
        default_window=settings.perception.default_window,
    ).load_active()
    batch = load_shared_batch(
        Path(settings.services.history_db), settings.services.history_run_code, rules,
    )
    model = build_llm_config(settings)
    with AgentRuntime.connect(settings, run_id=run_id, level=level) as runtime, OpenAICompatClient(model) as llm:
        registry = runtime.tools.registry
        planning_input = runtime.planning_input()
        if not include_probes:
            # Real metric/dataset tools only: the probe is a read-only SUT
            # instrument; excluding it from this planning run is an explicit
            # toolset boundary, never a mock substitution.
            registry = ToolRegistry()
            for spec in runtime.tools.registry.list_specs():
                if spec.layer is not ToolLayer.PROBE and (
                    include_dataset or not spec.name.startswith("dataset.")
                ):
                    registry.register(runtime.tools.registry.get(spec.name))
            names = tuple(spec.name for spec in registry.list_specs())
            planning_input = PlanningInput(
                names, {name: "available (live)" for name in names},
            )
        return host.run(
            {}, run_id=run_id, rules_path=rules_path or settings.perception.rules_path,
            max_rounds=max_rounds, llm_call_limit=llm_call_limit, trigger_level=level,
            catalog_snapshot=runtime.tools.catalog, metric_tool=runtime.tools.metric,
            registry=registry, is_mock=False,
            system_code=settings.services.target, adapter_code=settings.services.adapter_id,
            adapter_name=settings.services.adapter_id, mode="blackbox", operator="W1-live",
            llm_client=llm, planning_input=planning_input,
            settings=settings,
            perception_input=batch.perception_input,
            authorized_targets=live_authorized_targets(settings), changelog_summary="",
            incident_store=_HandoffIncidentStore(),
            sources=RunSources(
                llm="online", perception_input="shared", probe="live", metric="live",
                dataset="live", persistence="local_sqlite",
            ),
        )


__all__ = ["run_live_handoff"]
