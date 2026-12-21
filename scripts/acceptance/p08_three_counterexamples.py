"""Three migrated negative/control scripts: legacy, unmapped, assembly.

* legacy: an old pending 1/2 order survives restart with zero writes, then a
  second distinct approver applies exactly once.
* unmapped: FastGPT 220-item QA gold identifiers do not map to Wiki; an earlier
  controlled-growth period is diagnostic-only; neither may be formally scored.
* assembly: missing live dependencies leave the formal capability report
  not-ready (never silently ready); FastGPT has no local-JSON retrieval executor.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from p08_scenario_lib import BEFORE, make_accounts, request, seed_pending, serve, snapshot, state  # noqa: E402

ROOT = Path(r"D:\学习\KEYAN\EvalAgent_B_P0_5至P0_8_20261221")
HANDOFF = Path(r"D:\学习\KEYAN\openkb-eval_src\B侧P0-5至P0-8连续实施_DeepSeek_20261221_2016")
FASTGPT_DB = Path(r"D:\学习\KEYAN\openkb-eval_src\A侧交付_20261221\运行结果数据\eval\agent_input\shared_v13.sqlite3")
T0 = "aa319cc17e4d473a8caf24d9777b98bf"
PERIOD1 = "4a53ec74bb144725a2dbde51f53c5685"


def legacy(work: Path) -> dict:
    d = work / "legacy"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    accounts = make_accounts()
    cal = d / "calibration.json"
    cal.write_text(json.dumps(BEFORE), encoding="utf-8")
    ref = seed_pending(ROOT, d / "handoff.sqlite", d / "handoff.sqlite.evidence", cal)
    with serve(ROOT, d, accounts, "normal") as (base, _p):
        first = request(base, accounts, ref, "approve", "QA1")
        snap1 = state(d)
        snapshot(d, "one_of_two")
    with serve(ROOT, d, accounts, "normal") as (base, _p):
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


def unmapped() -> dict:
    from openkb_eval.evolve.fastgpt_comparability import (
        assess_fastgpt_run, assess_wiki_220_mismatch, formal_fastgpt_gate,
    )

    wiki = assess_wiki_220_mismatch(ROOT)
    direct = assess_fastgpt_run(FASTGPT_DB, T0, qa_path=ROOT / "data" / "wiki_e2e" / "QA-D3.cases.jsonl")
    allowed_current, _ = formal_fastgpt_gate(FASTGPT_DB, T0)
    allowed_period, period = formal_fastgpt_gate(FASTGPT_DB, PERIOD1)
    allowed_diag, _ = formal_fastgpt_gate(FASTGPT_DB, PERIOD1, allow_diagnostic=True)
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


def assembly(work: Path) -> dict:
    from openkb_eval.agent_core.agent_settings import Approver
    from openkb_eval.evolve.formal_assembly import inspect_formal_capabilities

    empty_db = work / "assembly.sqlite"
    empty_db.write_bytes(b"")
    cfg = ROOT / "config" / "agent.fastgpt.yaml"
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(ROOT / "src"))
    results = [legacy(work), unmapped(), assembly(work)]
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
