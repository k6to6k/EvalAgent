"""Shared-v1.3 rule diagnostics and the generic real-perception entry.

``review`` is the read-only preview (may explicitly load pending rules, never writes).
``perceive`` is the deployment-shaped entry: active rules only, real non-mock context,
and a durable SQLite Incident store.  Both reuse ``load_shared_batch`` and
``PerceptionStage``; there is no second metric/sample conversion or rule engine here.

FastGPT input is additionally checked for gold/snapshot comparability.  Preview
labels the result (``formal_comparable`` / ``diagnostic_only`` / ``incomparable``);
``perceive`` refuses to persist incidents from input that is not formally
comparable, because persisting them would turn an unmatched QA batch into a
business incident.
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


def _fastgpt_comparability(
    shared: Path, run_code: str, target_id: str, qa_path: Path | None = None,
) -> dict[str, Any] | None:
    if target_id != "fastgpt":
        return None
    from openkb_eval.evolve.fastgpt_comparability import assess_fastgpt_run

    report = assess_fastgpt_run(shared, run_code, qa_path=qa_path)
    return {
        "classification": report.classification,
        "formal_scoring_eligible": report.formal_scoring_eligible,
        "reasons": report.reasons[:12],
        "warnings": report.warnings[:6],
        "metrics": [
            {key: metric.get(key) for key in
             ("metric", "dataset", "stored_value", "recomputed_hits", "scoring_sum_hits",
              "unique_gold_docs", "gold_docs_found_in_returns", "rule", "ok")}
            for metric in report.metrics
        ],
    }


def review(shared: Path, run_code: str, rules_path: Path, *,
           qa_path: Path | None = None) -> dict[str, Any]:
    """Preview one anchor. No incident store, planning, probe or model is connected."""
    rules = load_ruleset(rules_path, preview=True)
    batch = load_shared_batch(shared, run_code, rules)
    data = batch.perception_input
    comparability = _fastgpt_comparability(shared, run_code, data.target_id, qa_path)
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
        "comparability": comparability,
        "assessment": ctx.perception.model_dump(mode="json"),
        "points": [p.export() for p in batch.points if p.run_code == run_code],
    }


def perceive(
    shared: Path, run_code: str, rules_path: Path, *, incident_db: Path, run_id: str | None = None,
    trigger_level: TriggerLevel = TriggerLevel.T2, trigger_source: str = "shared-perceive",
    qa_path: Path | None = None, allow_diagnostic: bool = False,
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
    comparability: dict[str, Any] | None = None
    if data.target_id == "fastgpt":
        from openkb_eval.evolve.fastgpt_comparability import formal_fastgpt_gate

        allowed, report = formal_fastgpt_gate(
            shared, run_code, qa_path=qa_path, allow_diagnostic=allow_diagnostic,
        )
        comparability = {
            "classification": report.classification,
            "formal_scoring_eligible": report.formal_scoring_eligible,
            "reasons": report.reasons[:12],
        }
        if not allowed:
            raise RuntimeError(
                "FastGPT 输入不满足正式建单的可比性要求（"
                + report.classification + "）：" + "；".join(report.reasons[:4])
            )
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
        "planning_started": False, "comparability": comparability,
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
    parser.add_argument("--qa", type=Path, default=None,
                        help="FastGPT 冻结题卷（默认 eval/datasets/LOCAL-2026-EXPANDED/qa.jsonl）")
    parser.add_argument("--allow-diagnostic", action="store_true",
                        help="仅允许有标识的历史回放诊断，不进入正式建单")
    args = parser.parse_args()
    if args.incident_db is not None:
        result = perceive(
            args.shared, args.shared_run, args.rules, incident_db=args.incident_db,
            run_id=args.run_id, trigger_level=TriggerLevel(args.trigger_level),
            qa_path=args.qa, allow_diagnostic=args.allow_diagnostic,
        )
    else:
        result = review(args.shared, args.shared_run, args.rules, qa_path=args.qa)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(text + "\n")
    else:
        print(text)


if __name__ == "__main__":
    main()
