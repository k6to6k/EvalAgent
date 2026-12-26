#!/usr/bin/env python3
"""Assemble a clean Scheme A SQLite v1.3 company shared-input DB.

Creates ``eval/agent_input/shared_v13_company.sqlite3`` (28 tables, zero HNU
rows), syncs the verified company insurance baseline batch from
``OPENKB_EVAL_MAIN_ROOT/eval/report_store_company_119.db``, backfills
``provenance.fingerprints.QA-D1.corpus`` per the 2026-12-25 evaluation-team
authorization (``e4e06c870a061b1c``), verifies idempotency, and optionally runs
``PerceptionStage._check_comparability``.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from openkb_eval.evolve.company_shared_sync import (  # noqa: E402
    check_shared_batch_comparability,
    init_empty_v13_shared_db,
    sync_report_store_with_corpus_fingerprint,
)

DEFAULT_BASELINE_BATCH = "11dadfa2a1324bb387b3d7be9dad9dea"
DEFAULT_CORPUS_FP = "e4e06c870a061b1c"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="装配方案 A 干净公司库共享输入 DB（shared_v13_company.sqlite3）",
    )
    parser.add_argument(
        "--out",
        default=str(ROOT / "eval" / "agent_input" / "shared_v13_company.sqlite3"),
        help="输出 SQLite 路径（默认 eval/agent_input/shared_v13_company.sqlite3）",
    )
    parser.add_argument(
        "--dependency-root",
        default=os.environ.get("OPENKB_EVAL_MAIN_ROOT", ""),
        help="评测基线包目录（默认读 OPENKB_EVAL_MAIN_ROOT）",
    )
    parser.add_argument(
        "--report-store",
        default="",
        help="源 report_store_company_119.db 路径（默认取 dependency-root/eval/report_store_company_119.db）",
    )
    parser.add_argument(
        "--batch-id",
        action="append",
        dest="batch_ids",
        help="限定同步的 batch_id（可重复；默认 11dadfa2a1324bb387b3d7be9dad9dea）",
    )
    parser.add_argument(
        "--corpus-fingerprint",
        default=DEFAULT_CORPUS_FP,
        help="评测侧确认的 8093 语料 versionHash（默认 e4e06c870a061b1c）",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="若输出 DB 已存在，先重建干净空模板再同步",
    )
    parser.add_argument(
        "--verify-comparability",
        action="store_true",
        help="同步后用 PerceptionStage._check_comparability 核验无缺指纹拒比",
    )
    args = parser.parse_args(argv)

    dep_root = Path(args.dependency_root).resolve() if args.dependency_root else None
    report_store = (
        Path(args.report_store).resolve()
        if args.report_store
        else (dep_root / "eval" / "report_store_company_119.db" if dep_root else None)
    )
    if report_store is None or not report_store.is_file():
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "未找到 report_store_company_119.db，请设置 --dependency-root 或 OPENKB_EVAL_MAIN_ROOT",
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    out_path = Path(args.out).resolve()
    batch_ids = args.batch_ids or [DEFAULT_BASELINE_BATCH]
    if args.overwrite or not out_path.is_file():
        init_empty_v13_shared_db(out_path, overwrite=args.overwrite)

    first = sync_report_store_with_corpus_fingerprint(
        report_store,
        out_path,
        corpus_fingerprint=args.corpus_fingerprint,
        dependency_root=dep_root,
        batch_ids=batch_ids,
    )
    second = sync_report_store_with_corpus_fingerprint(
        report_store,
        out_path,
        corpus_fingerprint=args.corpus_fingerprint,
        dependency_root=dep_root,
        batch_ids=batch_ids,
    )
    result: dict[str, object] = {
        "ok": bool(first["ok"] and second["ok"]),
        "shared_db": str(out_path),
        "batch_ids": batch_ids,
        "first_sync": first,
        "idempotency_check": {
            "runs_added": second["sync"].get("runs"),
            "skipped": second["sync"].get("skipped"),
            "corpus_backfill_updated": second["corpus_backfill"].get("updated_rows"),
            "idempotent": (
                second["sync"].get("runs", 0) == 0
                and second["corpus_backfill"].get("updated_rows", 0) == 0
            ),
        },
    }
    if args.verify_comparability:
        comp = check_shared_batch_comparability(
            out_path, baseline_batch_id=batch_ids[0], current_batch_id=batch_ids[-1],
        )
        result["comparability"] = comp
        result["ok"] = bool(result["ok"] and comp.get("ok"))

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
