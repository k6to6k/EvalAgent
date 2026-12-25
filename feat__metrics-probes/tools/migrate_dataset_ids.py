"""将显式采用旧仓库 v1.7 编号的 JSON 或 JSONL 快照转换到甲方确认编号。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from openkb_eval.metrics.catalog import migrate_legacy_dataset_ids


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--source-namespace", choices=["repository_v1_7"], required=True)
    args = parser.parse_args()
    if args.destination.exists():
        parser.error("输出文件已存在，请指定新文件")
    try:
        text = args.source.read_text(encoding="utf-8-sig")
        if args.source.suffix.lower() == ".jsonl":
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
            output = "\n".join(
                json.dumps(migrate_legacy_dataset_ids(row), ensure_ascii=False, allow_nan=False)
                for row in rows
            ) + "\n"
        else:
            output = json.dumps(
                migrate_legacy_dataset_ids(json.loads(text)), ensure_ascii=False,
                indent=2, allow_nan=False,
            ) + "\n"
    except (OSError, ValueError) as exc:
        parser.error(f"无法转换快照，请检查输入格式与文件路径（{type(exc).__name__}）")
    with args.destination.open("x", encoding="utf-8") as stream:
        stream.write(output)
    print(f"已输出 {args.destination}")


if __name__ == "__main__":
    main()
