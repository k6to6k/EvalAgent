#!/usr/bin/env python
"""导出 S1 语料交付包（数据集组可直接消费的快照 + 清单 + ACL + 变更日志）。

    python scripts/export_corpus_package.py --kb kb/pub_zh_v1 \
        --out deliverables/s1-pub_zh_v1-20261109

增量（第二批复用上一版的 manifest 做 diff）：

    python scripts/export_corpus_package.py --kb kb/pub_zh_v1 \
        --out deliverables/s1-pub_zh_v1-20261116 \
        --diff-from deliverables/s1-pub_zh_v1-20261109

字段说明见 docs/S1语料交付包_说明.md。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openkb import corpuspkg  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出 S1 语料交付包")
    parser.add_argument("--kb", default="kb/pub_zh_v1", help="知识库目录，如 kb/pub_zh_v1")
    parser.add_argument("--out", default="", help="输出目录，默认 deliverables/<dataset-id>")
    parser.add_argument("--dataset-id", default="", help="数据集版本标识")
    parser.add_argument("--diff-from", default="", help="上一版交付包目录（只导出增量变更）")
    parser.add_argument("--limit", type=int, default=0, help="只导出前 N 篇文档（0=全部，调试用）")
    parser.add_argument("--no-chunk-digests", action="store_true", help="不生成块级指纹")
    args = parser.parse_args(argv)

    kb_dir = Path(args.kb)
    dataset_id = args.dataset_id or f"s1-{kb_dir.name}-{corpuspkg._now_iso()[:10].replace('-', '')}"
    out_dir = Path(args.out) if args.out else ROOT / "deliverables" / dataset_id

    manifest = corpuspkg.export(
        kb_dir, out_dir, dataset_id=dataset_id,
        diff_from=args.diff_from or None, limit=args.limit,
        chunk_digests=not args.no_chunk_digests,
    )
    print(corpuspkg.describe(manifest))
    print(f"输出目录：{out_dir}")
    for name, info in (manifest.get("files") or {}).items():
        print(f"  {name:<15} {info['bytes']:>10} B  sha256={info['sha256'][:16]}…")
    if manifest.get("warnings"):
        print("警告：")
        for w in manifest["warnings"]:
            print("  -", w)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
