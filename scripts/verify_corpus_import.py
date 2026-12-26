#!/usr/bin/env python3
"""Pre-evaluation CLI for unified corpus & KB doc-id mapping verification.

Examples::

    python scripts/verify_corpus_import.py ^
      --dataset-manifest config/corpus_import_manifest.example.json ^
      --kb-receipt config/kb_import_receipt.example.json

    python scripts/verify_corpus_import.py ^
      --dataset-manifest manifest_qad1_460.json ^
      --kb-receipt receipt_sks.json ^
      --kb-receipt receipt_dify.json ^
      --out verify_report.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from openkb_eval.evolve.corpus_import_verification import (  # noqa: E402
    LAMP_MIN_SAMPLE_SIZE,
    verify_corpus_import_files,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="统一语料导入与文档编号映射评测前核验工具（fail-closed）",
    )
    parser.add_argument(
        "--dataset-manifest",
        required=True,
        help="数据集组交付清单 JSON（dataset-pack-manifest/v1）",
    )
    parser.add_argument(
        "--kb-receipt",
        action="append",
        dest="kb_receipts",
        required=True,
        help="知识库导入回执 JSON（kb-import-receipt/v1，可重复传多个以做跨 KB 横向可比核验）",
    )
    parser.add_argument(
        "--min-sample-size",
        type=int,
        default=LAMP_MIN_SAMPLE_SIZE,
        help=f"出灯最小有效样本量门槛（默认 {LAMP_MIN_SAMPLE_SIZE}）",
    )
    parser.add_argument(
        "--strict-formal",
        action="store_true",
        help="严格正式模式：当有效可评题数 < min-sample-size（仅 observation）时返回非零退出码",
    )
    parser.add_argument(
        "--out",
        default="",
        help="可选：将结构化核验报告写入指定 JSON 文件",
    )
    args = parser.parse_args(argv)

    report = verify_corpus_import_files(
        args.dataset_manifest,
        args.kb_receipts,
        min_sample_size=args.min_sample_size,
        strict_formal=args.strict_formal,
    )
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(text)
    return int(report.get("exit_code", 4))


if __name__ == "__main__":
    raise SystemExit(main())
