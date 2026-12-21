"""Local acceptance for measured QA-D1 candidates. Never connected to a deployment.

Legacy isolated candidate regression fixture migrated from B (2026-12-21).
It is explicitly *not* imported by the default serve/formal wiring; keep it
for historical reproduction only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from openkb_eval.agent_core.models import TriggerLevel
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.incident_store_sqlite import SqliteIncidentStore
from openkb_eval.evolve.rules import load_ruleset
from openkb_eval.evolve.shared_input import load_shared_batch
from openkb_eval.evolve.stages.perception import PerceptionStage

TARGET = "s4_candidates"
METRIC = "recall_in_domain"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def inspect_batch(root: Path, code: str):
    """Cross-check the raw top-5 responses before using the shared metric."""
    with closing(sqlite3.connect((root / "report_store.db").as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT payload FROM eval_batches WHERE batch_id=?", (code,)).fetchone()
    require(row, "Missing batch")
    batch = json.loads(row[0])
    require(
        batch["batch_id"] == code
        and batch["status"] == "completed"
        and not batch.get("diagnostic_id")
        and batch["scope"]["tested_system"] == TARGET,
        "Not a completed candidate evaluation",
    )
    (metric,) = [m for m in batch["results"] if m["metric_id"] == METRIC]
    qa = (root / "eval/datasets/S4-D1/qa.jsonl").read_bytes()
    digest = hashlib.sha256(qa).hexdigest()
    rows = [json.loads(line) for line in qa.splitlines()]
    gold = {r["case_id"]: set(r["gold_doc_ids"]) for r in rows}
    n = len(rows)
    require(
        len(gold) == len({r["question"].strip() for r in rows}) == n >= 200
        and all(
            r["dataset_id"] == "QA-D1"
            and r["evaluation_k"] == 5
            and r["source"] == "SELF_GEN"
            and r["track"] == "PRIVATE"
            for r in rows
        ),
        "Invalid, mixed or duplicate candidates",
    )
    require(
        metric["provenance"]["trigger_level"] == "T2"
        and metric["coverage"]["complete"]
        and metric["sample"]["valid_count"] == metric["sample"]["total_count"] == n
        and metric["target"]["operator"] == "at_least"
        and metric["target"]["value"] == 0.9,
        "Incomplete evaluation or unexpected target",
    )
    evidence = {e["evidence_id"]: e for e in batch["evidence"]}
    require(len(evidence) == len(batch["evidence"]), "Duplicate evidence")
    hits = {}
    for ref in metric["evidence_refs"]:
        e = evidence[ref]
        q = e["case_id"]
        require(
            e["probe"] == "retrieve"
            and e["k"] == 5
            and e["dataset_id"] == "QA-D1"
            and q not in hits
            and q in gold
            and gold[q],
            "Wrong case or retrieval depth",
        )
        docs = [c["doc_id"] for c in e["metadata"]["response"]["chunks"]]
        hits[q] = bool(set(docs[:5]) & gold[q])
    require(
        hits.keys() == gold.keys() and sum(hits.values()) / n == metric["value"],
        "Top-5 evidence disagrees with metric",
    )
    audits = [
        e["metadata"]["response"]["corpus_stats"]
        for e in batch["evidence"]
        if e["probe"] == "audit" and e["metadata"]["response"].get("corpus_stats") is not None
    ]
    require(audits and all(a["kb"] == TARGET for a in audits), "Wrong audit")
    require(len({a["corpus_sha256"] for a in audits}) == 1, "Inconsistent audits")
    audit = audits[0]
    return metric, hits, gold, evidence, digest, audit["corpus_sha256"]


def load_candidate(root: Path, code: str):
    require(len(code) == 32 and all(c in "0123456789abcdef" for c in code), "Invalid batch id")
    rules = load_ruleset(Path(__file__).with_name("candidate_acceptance.yaml"))
    batch = load_shared_batch(root / "shared_v13.sqlite3", code, rules)
    data = batch.perception_input
    require(data.target_id == TARGET, "Wrong system")
    (point,) = [p for p in batch.points if p.run_code == code and p.metric_id == METRIC]
    m, hits, _, _, digest, corpus = inspect_batch(root, code)
    require(
        point.track == "PRIVATE"
        and point.question_source == "SELF_GEN"
        and point.datasets == ("QA-D1",)
        and point.dataset_versions == {"QA-D1": digest[:16]}
        and point.fingerprints == {"QA-D1": {"corpus": corpus, "dataset": digest}}
        and point.effective_target
        and point.effective_target.relation == "gte"
        and point.effective_target.value == 0.9
        and not point.comparison_issue
        and point.record_kind == m["record_kind"] == "formal"
        and point.status == "MEASURABLE"
        and point.source_status == m["status"]
        and point.value == m["value"]
        and point.sample["valid_count"] == len(hits)
        and point.ci == (m["confidence_interval"]["lower"], m["confidence_interval"]["upper"])
        and set(point.evidence_refs) == set(m["evidence_refs"] + m["scoring_evidence_refs"]),
        "Shared input does not match the qualified source batch",
    )
    require(point.source_status == "red" and point.ci[1] < 0.9, "No confirmed target miss")
    (sample,) = [s for s in data.metric_samples if s.metric_id == METRIC]
    require(sample.batch_ids == (code,), "Ambiguous anchor")
    return rules, replace(data, metric_samples=(sample,))


def perceive(root, code, dest):
    rules, data = load_candidate(root, code)
    saved = dest / "incident.json"
    if saved.exists():
        require(
            json.loads(saved.read_text("utf8"))["incident_id"] == f"INC-S4-{code}",
            "Use one output directory per candidate batch",
        )
    dest.mkdir(parents=True, exist_ok=True)
    ctx = RunContext(
        run_id=f"S4-{code}",
        target_id=TARGET,
        trigger_level=TriggerLevel.T2,
        trigger_source="candidate-acceptance",
        trigger_time=utcnow(),
        budget=BudgetLedger(),
        is_mock=False,
    )
    with SqliteIncidentStore(dest / "incidents.sqlite3") as store:
        PerceptionStage(rules, data, incident_store=store).run(ctx)
    require(ctx.incident and ctx.perception.detail["incident_persisted"], ctx.perception.reason)
    with SqliteIncidentStore(dest / "incidents.sqlite3") as store:
        require(store.get(ctx.incident.incident_id) == ctx.incident, "Incident readback failed")
    print(ctx.incident.incident_id, ctx.perception.detail["incident_resolution"])
    return ctx


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    ctx = perceive(args.input.resolve(), args.batch, args.out)
    with (args.out / "incident.json").open("a+", encoding="utf8") as stream:
        if stream.tell():
            stream.seek(0)
            require(
                json.load(stream) == ctx.incident.model_dump(mode="json"),
                "Different saved incident",
            )
        else:
            stream.write(ctx.incident.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
