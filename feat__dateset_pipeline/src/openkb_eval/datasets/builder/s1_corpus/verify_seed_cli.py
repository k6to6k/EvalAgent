"""verify_seed CLI：python -m openkb_eval.datasets.builder.s1_corpus.verify_seed_cli"""

from __future__ import annotations

import argparse
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.verify_seed import format_issues, verify_batch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="S1 种子复核自动校验")
    parser.add_argument(
        "--batch-dir", type=Path, required=True, help="批次目录（含 corpus/seed_queue）"
    )
    args = parser.parse_args(argv)
    issues = verify_batch(args.batch_dir)
    print(format_issues(issues))
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
