"""把公共基线集建成独立知识库：`kb/<name>/`。

    python scripts/bench_build_kb.py --bench benchmarks/pub-zh-wiki-v1 --name pub_zh_v1

默认会编码向量（首次建库几十秒到几分钟）；`--no-embed` 只写文本，第一次检索时再编码。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb.benchkb import build_from_benchmark  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description="从公共基线集建独立知识库")
    ap.add_argument("--bench", required=True, help="benchmarks/<name>/ 目录")
    ap.add_argument("--name", required=True, help="知识库名（只能 ASCII）")
    ap.add_argument("--title", default="", help="库标题（默认取基线包标题）")
    ap.add_argument("--no-embed", action="store_true", help="跳过向量编码")
    ap.add_argument("--rebuild", action="store_true", help="覆盖已有同名库")
    args = ap.parse_args()

    summary = build_from_benchmark(
        Path(args.bench), args.name,
        overwrite=args.rebuild, encode=not args.no_embed, title=args.title)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
