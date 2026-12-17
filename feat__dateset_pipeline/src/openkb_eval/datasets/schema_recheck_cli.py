"""最小 Schema 复校命令行：对已存在的题目文件或六文件目录做只读复校。

命令：

- ``units <文件> [--dataset QA-D1] [--batch B-2026-11-02]``：复校单个题目文件；
- ``package <六文件目录>``：复校交付目录（复用 S5 ``read_delivery_package``）。

退出码：0 = 全部通过；1 = 有失败项；2 = 有未实现/缺材料（无失败）；3 = 输入错误。
本命令只读，不写台账、不改文件。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from openkb_eval.datasets import schema_recheck as sr

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_PARTIAL = 2
EXIT_INPUT_ERROR = 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="schema-recheck", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    units = sub.add_parser("units", help="复校单个题目文件")
    units.add_argument("path", type=Path)
    units.add_argument("--dataset", default=None)
    units.add_argument("--batch", default=None, help="本批批次号（B-YYYY-MM-DD），用于批次关联")
    package = sub.add_parser("package", help="复校六文件交付目录")
    package.add_argument("path", type=Path)
    args = parser.parse_args(argv)

    try:
        result = (
            sr.recheck_units(args.path, dataset=args.dataset, batch_id=args.batch)
            if args.command == "units"
            else sr.recheck_package(args.path)
        )
    except (ValueError, UnicodeError) as error:
        print(f"输入错误：{error}", file=sys.stderr)
        return EXIT_INPUT_ERROR
    print(sr.to_json(result))
    if result.status == "failed":
        return EXIT_FAILED
    if result.status in ("missing", "unimplemented"):
        return EXIT_PARTIAL
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
