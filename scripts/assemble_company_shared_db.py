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
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from openkb_eval.evolve.company_shared_sync import (  # noqa: E402
    check_shared_batch_comparability,
    init_empty_v13_shared_db,
    sync_report_store_with_corpus_fingerprint,
    verify_scheme_a_three_files,
)

DEFAULT_BASELINE_BATCH = "11dadfa2a1324bb387b3d7be9dad9dea"
DEFAULT_CORPUS_FP = "e4e06c870a061b1c"
DEFAULT_DATASET_ID = "QA-D1"


def _load_baseline_defaults(config_path: Path | None) -> tuple[str, str, str]:
    if config_path is None or not config_path.is_file():
        return DEFAULT_BASELINE_BATCH, DEFAULT_CORPUS_FP, DEFAULT_DATASET_ID
    try:
        doc = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return DEFAULT_BASELINE_BATCH, DEFAULT_CORPUS_FP, DEFAULT_DATASET_ID
    base = doc.get("baseline") if isinstance(doc, dict) else None
    if not isinstance(base, dict):
        return DEFAULT_BASELINE_BATCH, DEFAULT_CORPUS_FP, DEFAULT_DATASET_ID
    return (
        str(base.get("batch_id") or DEFAULT_BASELINE_BATCH).strip(),
        str(base.get("corpus_version") or DEFAULT_CORPUS_FP).strip(),
        str(base.get("dataset_id") or DEFAULT_DATASET_ID).strip(),
    )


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
        "--baseline-config",
        default="",
        help="可选基线配置 JSON（如 config/baseline_acceptance.json），自动读取默认 batch_id/corpus_version/dataset_id",
    )
    parser.add_argument(
        "--dataset-id",
        default="",
        help="目标题集标识（默认读 --baseline-config 或 QA-D1）",
    )
    parser.add_argument(
        "--batch-id",
        action="append",
        dest="batch_ids",
        help="限定同步的 batch_id（可重复；默认读 --baseline-config 或 11dadfa2a1324bb387b3d7be9dad9dea）",
    )
    parser.add_argument(
        "--corpus-fingerprint",
        default="",
        help="经核验的语料 versionHash（默认读 --baseline-config 或 e4e06c870a061b1c）",
    )
    parser.add_argument(
        "--formal-db",
        default="",
        help="可选 formal.sqlite 路径；传入后一并执行方案 A 三文件完整性与零旧 HNU 泄漏自检",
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
    parser.add_argument(
        "--corpus-manifest",
        default="",
        help="统一语料核验清单（dataset-pack-manifest/v1）路径；提供后同步前 fail-closed 核验",
    )
    parser.add_argument(
        "--kb-receipt",
        action="append",
        dest="kb_receipts",
        default=[],
        help="知识库导入回执（kb-import-receipt/v1）路径，可重复",
    )
    parser.add_argument(
        "--strict-formal",
        action="store_true",
        help="统一语料核验严格正式模式（不足 200 题阻断放行）",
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

    baseline_cfg = Path(args.baseline_config).resolve() if args.baseline_config else (ROOT / "config" / "baseline_acceptance.json")
    default_batch, default_fp, default_ds = _load_baseline_defaults(baseline_cfg)
    corpus_fp = str(args.corpus_fingerprint or "").strip() or default_fp
    dataset_id = str(args.dataset_id or "").strip() or default_ds

    out_path = Path(args.out).resolve()
    batch_ids = args.batch_ids or [default_batch]
    if args.overwrite or not out_path.is_file():
        init_empty_v13_shared_db(out_path, overwrite=args.overwrite)

    first = sync_report_store_with_corpus_fingerprint(
        report_store,
        out_path,
        corpus_fingerprint=corpus_fp,
        dataset_id=dataset_id,
        dependency_root=dep_root,
        batch_ids=batch_ids,
    )
    second = sync_report_store_with_corpus_fingerprint(
        report_store,
        out_path,
        corpus_fingerprint=corpus_fp,
        dataset_id=dataset_id,
        dependency_root=dep_root,
        batch_ids=batch_ids,
    )
    formal_db = Path(args.formal_db).resolve() if args.formal_db else None
    scheme_a_check = verify_scheme_a_three_files(
        report_store,
        out_path,
        formal_db_path=formal_db,
    )
    result: dict[str, object] = {
        "ok": bool(first["ok"] and second["ok"] and scheme_a_check["ok"]),
        "shared_db": str(out_path),
        "dataset_id": dataset_id,
        "corpus_fingerprint": corpus_fp,
        "batch_ids": batch_ids,
        "native_corpus_fingerprint": bool(first["sync"].get("native_corpus_fingerprint")),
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
        "scheme_a_verification": scheme_a_check,
    }
    if str(args.corpus_manifest or "").strip():
        from openkb_eval.evolve.corpus_import_verification import verify_corpus_import_files

        corpus_check = verify_corpus_import_files(
            args.corpus_manifest,
            list(args.kb_receipts or []),
            strict_formal=bool(args.strict_formal),
        )
        result["corpus_import_verification"] = corpus_check
        result["ok"] = bool(
            result["ok"]
            and corpus_check.get("status") in ("READY_FORMAL", "READY_OBSERVATION")
        )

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
