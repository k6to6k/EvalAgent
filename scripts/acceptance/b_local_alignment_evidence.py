"""Read-only offline evidence for B local alignment (U5/U6/R1/R2).

No network, no writes to input DBs.  All paths are explicit CLI arguments or
environment variables, so no absolute machine path is baked into production
code or tests.  The generated JSON contains only counts/identifiers/reasons,
never raw questions, answers, document text or credentials.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.evolve.baseline_precheck import qualify_configured_baseline  # noqa: E402
from openkb_eval.evolve.fastgpt_comparability import assess_fastgpt_run  # noqa: E402
from openkb_eval.evolve.qa_baseline_mapping import assess_qa_baseline_mapping  # noqa: E402

OLD_T0 = "aa319cc17e4d473a8caf24d9777b98bf"
OLD_T2 = "889b679fd0974f61b5f8901f70686910"
NEW_0010 = "59961b1b6a73447980c81b092b4156e4"
NEW_0013 = "5c0ed790f4ae45e5a243324551e66772"


def _sha(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _r2(history_db: Path) -> dict:
    report = {}
    for label, code in (("old_t0", OLD_T0), ("old_t2", OLD_T2),
                        ("new_0010", NEW_0010), ("new_0013", NEW_0013)):
        item = assess_fastgpt_run(history_db, code)
        report[label] = {
            "run_code": code,
            "classification": item.classification,
            "formal_scoring_eligible": item.formal_scoring_eligible,
            "target": item.target,
            "adapter": item.adapter,
            "anchors": item.anchors,
            "reasons": item.reasons,
            "metrics": [
                {
                    "metric": m.get("metric"), "ok": m.get("ok"),
                    "recomputed_hits": m.get("recomputed_hits"),
                    "scoring_sum_hits": m.get("scoring_sum_hits"),
                    "recomputed_recall": m.get("recomputed_recall"),
                    "gold_docs_found_in_returns": m.get("gold_docs_found_in_returns"),
                    "reasons": m.get("reasons", []),
                }
                for m in item.metrics
            ],
        }
    report["assertions"] = {
        "old_t0_formal": report["old_t0"]["classification"] == "formal_comparable",
        "old_t2_formal": report["old_t2"]["classification"] == "formal_comparable",
        "new_0010_incomparable": report["new_0010"]["classification"] == "incomparable",
        "new_0013_incomparable": report["new_0013"]["classification"] == "incomparable",
        "new_snapshot_rejected": any("ec7d57363c7795cb" in r and "不在四期已知快照中" in r
                                     for r in report["new_0010"]["reasons"]),
        "unknown_target_rejected": any("scope.tested_system=unknown" in r
                                       for r in report["new_0010"]["reasons"]),
        "no_fixed_hit_reason": not any("命中数" in r for r in report["new_0010"]["reasons"]),
        "no_fixed_gold_coverage_reason": not any("返回中出现的 gold 文档数" in r
                                                 for r in report["new_0010"]["reasons"]),
    }
    return report


def _r1(args: argparse.Namespace) -> dict:
    result: dict = {}
    if args.wiki_wrong_qa and args.wiki_wrong_baseline:
        result["wrong_220_mapping"] = assess_qa_baseline_mapping(
            args.wiki_wrong_qa, args.wiki_wrong_baseline, dataset_id="QA-D3",
            require_gold=True,
        )
    if args.wiki_positive_qa and args.wiki_positive_baseline:
        result["positive_21_mapping"] = assess_qa_baseline_mapping(
            args.wiki_positive_qa, args.wiki_positive_baseline,
            dataset_id="QA-D3", require_gold=True,
        )
    if args.wrong_config:
        pre = qualify_configured_baseline(args.wrong_config)
        result["wrong_220_precheck"] = {
            "qualified": pre.get("qualified"),
            "reasons": pre.get("reasons"),
            "qa_mapping": pre.get("qa_mapping", {}).get("counts", {}),
            "qa_mapping_ok": pre.get("qa_mapping", {}).get("ok"),
            "checks": [(c.get("name"), c.get("ok")) for c in pre.get("checks", [])],
        }
    if args.positive_config:
        pre = qualify_configured_baseline(args.positive_config)
        result["positive_21_precheck"] = {
            "qualified": pre.get("qualified"),
            "reasons": pre.get("reasons"),
            "qa_mapping": pre.get("qa_mapping", {}).get("counts", {}),
            "qa_mapping_ok": pre.get("qa_mapping", {}).get("ok"),
        }
    return result


def _u6(report_store: Path) -> dict:
    if not report_store.is_file():
        return {"available": False}
    conn = sqlite3.connect(report_store.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        counts: dict[str, int] = {}
        plugin_ids: dict[str, int] = {}
        statuses: dict[str, int] = {}
        samples: list[dict] = []
        flags = {"unavailable": False, "observation": False, "observation_without_value": False}
        for (raw,) in conn.execute("SELECT payload FROM eval_batches"):
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                continue
            for row in payload.get("results") or []:
                if not isinstance(row, dict):
                    continue
                prov = row.get("provenance") if isinstance(row.get("provenance"), dict) else {}
                plugin = prov.get("plugin_provenance") if isinstance(prov.get("plugin_provenance"), dict) else None
                detector = prov.get("detector_version")
                plugin_backend = prov.get("plugin_backend")
                if not (plugin or detector or plugin_backend):
                    continue
                key = str(row.get("metric_id") or "?")
                status = str(row.get("status") or "?")
                counts[key] = counts.get(key, 0) + 1
                statuses[status] = statuses.get(status, 0) + 1
                if status == "na" and plugin and (plugin.get("available") is False or plugin.get("load_error")):
                    flags["unavailable"] = True
                if status == "observation":
                    flags["observation"] = True
                    if row.get("value") is None:
                        flags["observation_without_value"] = True
                if plugin:
                    pid = str(plugin.get("plugin_id") or "?")
                    plugin_ids[pid] = plugin_ids.get(pid, 0) + 1
                if len(samples) < 12:
                    samples.append({
                        "metric_id": key, "status": status,
                        "value": row.get("value"),
                        "reason": str(row.get("reason") or "")[:140],
                        "detector_version": str(detector or ""),
                        "plugin_id": str((plugin or {}).get("plugin_id") or ""),
                        "plugin_version": str((plugin or {}).get("plugin_version") or ""),
                        "available": (plugin or {}).get("available"),
                        "load_error": str((plugin or {}).get("load_error") or "")[:120],
                    })
        return {
            "available": True,
            "plugin_result_rows": sum(counts.values()),
            "by_metric": counts,
            "by_status": statuses,
            "by_plugin_id": plugin_ids,
            "samples": samples,
            "assertions": {
                "unavailable_preserved": flags["unavailable"],
                "observation_preserved": flags["observation"],
                "no_zero_substitution": not flags["observation_without_value"],
            },
        }
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history-db", type=Path, required=True)
    ap.add_argument("--report-store", type=Path, default=None)
    ap.add_argument("--wiki-wrong-qa", type=Path, default=None)
    ap.add_argument("--wiki-wrong-baseline", type=Path, default=None)
    ap.add_argument("--wiki-positive-qa", type=Path, default=None)
    ap.add_argument("--wiki-positive-baseline", type=Path, default=None)
    ap.add_argument("--wrong-config", type=Path, default=None)
    ap.add_argument("--positive-config", type=Path, default=None)
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    required_inputs = {
        "history-db": args.history_db,
    }
    for label, value in required_inputs.items():
        if not value.is_file():
            print(f"missing required asset --{label}: {value}", file=sys.stderr)
            return 2
    out = {
        "schema": "openkb-b-local-alignment-evidence/v1",
        "inputs": {
            "history_db": {"path": str(args.history_db.resolve()), "sha256": _sha(args.history_db)},
            "report_store": {"path": str(args.report_store.resolve()) if args.report_store else None,
                             "sha256": _sha(args.report_store) if args.report_store else None},
        },
        "r2_fastgpt": _r2(args.history_db),
        "r1_wiki_mapping": _r1(args),
        "u6_plugin_results": _u6(args.report_store) if args.report_store else {"available": False},
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "r2_assertions": out["r2_fastgpt"]["assertions"],
        "r1": {k: {kk: vv for kk, vv in v.items() if kk in ("ok", "qualified", "reasons")}
               for k, v in out["r1_wiki_mapping"].items()},
        "u6_assertions": out["u6_plugin_results"].get("assertions"),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
