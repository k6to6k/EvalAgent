"""S1 日报 CLI：python -m openkb_eval.datasets.builder.s1_corpus.daily_report_cli"""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.daily_report import write_daily_report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 S1 站会日报（只读批次产物）")
    parser.add_argument("--data-root", type=Path, default=Path("data"), help="数据根目录")
    parser.add_argument("--out", type=Path, required=True, help="日报输出路径（.md）")
    parser.add_argument("--date", help="生成时间（ISO 格式，可选，默认当前时间）")
    args = parser.parse_args(argv)
    generated_at = datetime.fromisoformat(args.date) if args.date else None
    digest = write_daily_report(args.data_root, args.out, generated_at=generated_at)
    print(
        f"日报已生成：{args.out}（批次 {digest.total_batches}，文档 {digest.total_documents}，"
        f"切片 {digest.total_chunks}，种子 {digest.total_seeds}）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
