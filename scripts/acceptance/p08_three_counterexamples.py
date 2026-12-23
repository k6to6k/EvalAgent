"""Three migrated negative/control scripts: legacy, unmapped, assembly.

* legacy: an old pending 1/2 order survives restart with zero writes, then a
  second distinct approver applies exactly once.
* unmapped: FastGPT 220-item QA gold identifiers do not map to Wiki; an earlier
  controlled-growth period is diagnostic-only; neither may be formally scored.
* assembly: missing live dependencies leave the formal capability report
  not-ready (never silently ready); FastGPT has no local-JSON retrieval executor.

The candidate checkout defaults to this repository root (override ``--root`` /
``OPENKB_P08_ROOT``, e.g. for the historical B checkout).  The FastGPT
comparison replays a historical shared-run database that has no portable
default and must be supplied explicitly (``--fastgpt-db`` /
``OPENKB_P08_FASTGPT_DB``); it is never assumed to be the current candidate.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from p08_scenario_lib import BEFORE, make_accounts, request, seed_pending, serve, snapshot, state  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
T0 = "aa319cc17e4d473a8caf24d9777b98bf"
PERIOD1 = "4a53ec74bb144725a2dbde51f53c5685"


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else None


def legacy(work: Path, root: Path) -> dict:
    d = work / "legacy"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    accounts = make_accounts()
    cal = d / "calibration.json"
    cal.write_text(json.dumps(BEFORE), encoding="utf-8")
    ref = seed_pending(root, d / "handoff.sqlite", d / "handoff.sqlite.evidence", cal)
    with serve(root, d, accounts, "normal") as (base, _p):
        first = request(base, accounts, ref, "approve", "QA1")
        snap1 = state(d)
        snapshot(d, "one_of_two")
    with serve(root, d, accounts, "normal") as (base, _p):
        read = request(base, accounts, ref)
        snap2 = state(d)
        second = request(base, accounts, ref, "approve", "Ops1")
        snap3 = state(d)
        snapshot(d, "applied")
    ok = (
        first == [200, "partially_approved"]
        and read == [200, "partially_approved"]
        and second == [200, "APPLIED"]
        and snap1["writes"] == [] and snap2["writes"] == [] and snap2["journal"] == []
        and snap2["signatures"] == 1 and snap2["file"] == "v1"
        and snap3["writes"] == ["v2"] and snap3["journal"] == [["apply", "APPLIED"]]
        and snap3["file"] == "v2" and snap3["signatures"] == 2
    )
    return {"name": "legacy_pending_restart_no_auto_write", "ok": ok,
            "first": first, "restart_read": read, "second": second,
            "one_of_two": {k: snap1[k] for k in ("status", "signatures", "writes", "journal", "file")},
            "restart": {k: snap2[k] for k in ("status", "signatures", "writes", "journal", "file")},
            "applied": {k: snap3[k] for k in ("status", "signatures", "writes", "journal", "file")}}


def unmapped(root: Path, fastgpt_db: Path) -> dict:
    from openkb_eval.evolve.fastgpt_comparability import (
        assess_fastgpt_run, assess_wiki_220_mismatch, formal_fastgpt_gate,
    )

    wiki = assess_wiki_220_mismatch(root)
    direct = assess_fastgpt_run(fastgpt_db, T0, qa_path=root / "data" / "wiki_e2e" / "QA-D3.cases.jsonl")
    allowed_current, _ = formal_fastgpt_gate(fastgpt_db, T0)
    allowed_period, period = formal_fastgpt_gate(fastgpt_db, PERIOD1)
    allowed_diag, _ = formal_fastgpt_gate(fastgpt_db, PERIOD1, allow_diagnostic=True)
    ok = (
        wiki["gold_doc_intersection"] == 0 and wiki["fastgpt_cases_mappable_to_wiki"] == 0
        and wiki["wiki_21_cases_mapped_to_run4"] == 21
        and direct.classification == "incomparable" and not direct.formal_scoring_eligible
        and allowed_current is True
        and allowed_period is False and period.classification == "diagnostic_only"
        and allowed_diag is True
    )
    return {"name": "unmapped_wiki_220_and_earlier_period", "ok": ok,
            "wiki_mismatch": wiki,
            "fastgpt_with_wiki_qa": {"classification": direct.classification,
                                     "reasons": direct.reasons[:3]},
            "current_t0_allowed": allowed_current,
            "period1_gate": {"allowed": allowed_period, "classification": period.classification,
                             "diagnostic_allowed": allowed_diag}}


def assembly(work: Path, root: Path) -> dict:
    from openkb_eval.agent_core.agent_settings import Approver
    from openkb_eval.evolve.formal_assembly import inspect_formal_capabilities

    empty_db = work / "assembly.sqlite"
    empty_db.write_bytes(b"")
    cfg = root / "config" / "agent.fastgpt.yaml"
    report = inspect_formal_capabilities(
        config_path=cfg, handoff_db=empty_db,
        accounts={"QA1": {"role": "quality"}, "Ops1": {"role": "ops"}},
        approvers=(Approver("QA1", "quality"), Approver("Ops1", "ops")),
        calibration_path=None, judge_consumer_url=None,
        target_id="fastgpt", retest_config_path=None,
    )
    by_name = {item["capability"]: item for item in report["capabilities"]}
    missing = set(report["missing"])
    ok = (
        report["ready"] is False
        and {"probe", "dataset", "metric", "llm", "fresh_measurement",
             "retrieval_config", "retrieval_executor", "live_runner"} <= missing
        and by_name["retrieval_config"]["available"] is False
        and by_name["retrieval_executor"]["available"] is False
        and "FastGPT 无受控" in by_name["retrieval_config"]["reason"] or
        ("FastGPT 无受控" in str(by_name.get("retrieval_config", {}).get("reason", "")))
    )
    return {"name": "assembly_fail_closed_no_local_json_executor", "ok": ok,
            "ready": report["ready"], "missing": report["missing"],
            "retrieval_config": by_name.get("retrieval_config"),
            "retrieval_executor": by_name.get("retrieval_executor"),
            "fresh_measurement": by_name.get("fresh_measurement")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Historical/migrated control cases: legacy pending restart, FastGPT/Wiki "
                    "unmapped QA, and fail-closed assembly.",
    )
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--root", type=Path,
                        help="candidate checkout root (default: $OPENKB_P08_ROOT or this repository root)")
    parser.add_argument("--fastgpt-db", type=Path,
                        help="historical FastGPT shared-run SQLite database "
                             "(default: $OPENKB_P08_FASTGPT_DB)")
    args = parser.parse_args(argv)
    root = (args.root or _env_path("OPENKB_P08_ROOT") or REPO_ROOT).resolve()
    fastgpt_db = args.fastgpt_db or _env_path("OPENKB_P08_FASTGPT_DB")
    if fastgpt_db is None:
        print("error: missing --fastgpt-db or OPENKB_P08_FASTGPT_DB "
              "(historical FastGPT shared-run database; no portable default)", file=sys.stderr)
        return 2
    if not fastgpt_db.is_file():
        print(f"error: FastGPT run database not found: {fastgpt_db} "
              "(check --fastgpt-db / OPENKB_P08_FASTGPT_DB)", file=sys.stderr)
        return 2
    required = [
        root / "src" / "openkb_eval",
        root / "formal_server.py",
        root / "config" / "agent.fastgpt.yaml",
        root / "data" / "wiki_e2e" / "QA-D3.cases.jsonl",
        root / "data" / "wiki_e2e" / "agent.wiki.yaml",
        root / "eval" / "datasets" / "LOCAL-2026-EXPANDED" / "qa.jsonl",
        root / "data" / "fastgpt_e2e" / "fastgpt_recall_rules.yaml",
    ]
    absent = [str(path) for path in required if not path.exists()]
    if absent:
        print(f"error: candidate root is incomplete: {root}; missing:\n  " + "\n  ".join(absent)
              + "\n(pass --root or set OPENKB_P08_ROOT)", file=sys.stderr)
        return 2
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(root / "src"))
    results = [legacy(work, root), unmapped(root, fastgpt_db), assembly(work, root)]
    summary = {"cases": results, "passed": sum(1 for r in results if r["ok"]),
               "total": len(results), "all_ok": all(r["ok"] for r in results)}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    for item in results:
        print(("PASS " if item["ok"] else "FAIL ") + item["name"])
    print(json.dumps({k: summary[k] for k in ("passed", "total", "all_ok")}, ensure_ascii=False))
    return 0 if summary["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
