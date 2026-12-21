"""Shared-v1.3 rule diagnostics and the generic real-perception entry.

``review`` is the read-only preview (may explicitly load pending rules, never writes).
``perceive`` is the deployment-shaped entry: active rules only, real non-mock context,
and a durable SQLite Incident store.  Both reuse ``load_shared_batch`` and
``PerceptionStage``; there is no second metric/sample conversion or rule engine here.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from openkb_eval.agent_core.models import TriggerLevel
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.incident_store_sqlite import SqliteIncidentStore
from openkb_eval.evolve.rules import load_ruleset
from openkb_eval.evolve.shared_input import load_shared_batch
from openkb_eval.evolve.stages.perception import PerceptionStage


def review(shared: Path, run_code: str, rules_path: Path) -> dict[str, Any]:
    """Preview one anchor. No incident store, planning, probe or model is connected."""
    rules = load_ruleset(rules_path, preview=True)
    batch = load_shared_batch(shared, run_code, rules)
    data = batch.perception_input
    ctx = RunContext(
        run_id=f"preview-{run_code}", target_id=data.target_id, trigger_level=TriggerLevel.T2,
        trigger_source="shared-review", trigger_time=utcnow(), budget=BudgetLedger(), is_mock=True,
    )
    PerceptionStage(rules, data).run(ctx)
    if ctx.perception is None:
        raise RuntimeError("Missing perception result")
    return {
        "preview": True, "run_code": run_code, "target_id": data.target_id,
        "rules_version": rules.rules_version, "rules_sha256": rules.file_sha256,
        "review_pending": rules.review_pending, "llm_calls": ctx.budget.llm_calls,
        "incident_persisted": False, "planning_started": False,
        "assessment": ctx.perception.model_dump(mode="json"),
        "points": [p.export() for p in batch.points if p.run_code == run_code],
    }


def perceive(
    shared: Path, run_code: str, rules_path: Path, *, incident_db: Path, run_id: str | None = None,
    trigger_level: TriggerLevel = TriggerLevel.T2, trigger_source: str = "shared-perceive",
) -> dict[str, Any]:
    """Run real perception against one shared-v1.3 anchor and persist Incidents.

    This entry deliberately does not construct Planning/Attribution/LLM/tools.  It
    verifies that non-pending rules, shared-input qualification, Incident merge/replay
    and SQLite persistence work through the same production ``PerceptionStage`` that
    the five-stage Runner uses.
    """
    rules = load_ruleset(rules_path)  # pending/example rules rejected by normal loader
    batch = load_shared_batch(shared, run_code, rules)
    data = batch.perception_input
    rid = run_id or f"SHARED-{run_code}"
    ctx = RunContext(
        run_id=rid, target_id=data.target_id, trigger_level=trigger_level,
        trigger_source=trigger_source, trigger_time=utcnow(), budget=BudgetLedger(), is_mock=False,
    )
    with SqliteIncidentStore(incident_db) as store:
        PerceptionStage(rules, data, incident_store=store).run(ctx)
    if ctx.perception is None:
        raise RuntimeError("Missing perception result")
    incident = ctx.incident
    return {
        "preview": False, "run_id": rid, "run_code": run_code, "target_id": data.target_id,
        "rules_version": rules.rules_version, "rules_sha256": rules.file_sha256,
        "review_pending": rules.review_pending, "llm_calls": ctx.budget.llm_calls,
        "incident_persisted": ctx.perception.detail.get("incident_persisted", False) is True,
        "planning_started": False,
        "assessment": ctx.perception.model_dump(mode="json"),
        "incident": incident.model_dump(mode="json") if incident is not None else None,
        "points": [p.export() for p in batch.points if p.run_code == run_code],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shared", required=True, type=Path)
    parser.add_argument("--shared-run", required=True)
    parser.add_argument("--rules", required=True, type=Path)
    parser.add_argument("--output", type=Path, help="Write to a new file instead of stdout")
    parser.add_argument("--incident-db", type=Path,
                        help="启用真实感知并写入该 SQLite；省略时只读预演")
    parser.add_argument("--run-id", help="真实感知的 Agent run_id；重复提交保持幂等")
    parser.add_argument("--trigger-level", default="T2", choices=["T1", "T2", "T3"])
    args = parser.parse_args()
    if args.incident_db is not None:
        result = perceive(
            args.shared, args.shared_run, args.rules, incident_db=args.incident_db,
            run_id=args.run_id, trigger_level=TriggerLevel(args.trigger_level),
        )
    else:
        result = review(args.shared, args.shared_run, args.rules)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(text + "\n")
    else:
        print(text)


if __name__ == "__main__":
    main()
