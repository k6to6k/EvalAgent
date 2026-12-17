"""Local entry points for numbering, release-group and lineage experiments."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from openkb_eval.datasets import ledger as lg
from openkb_eval.datasets import schema_recheck as sr
from openkb_eval.datasets.numbering_preview import SCHEMES, preview_numbering
from openkb_eval.datasets.release_group_simulation import simulate_release_group
from openkb_eval.datasets.result_lineage import compare_results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("numbering", "group", "compare", "native"))
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--source-scheme", choices=SCHEMES)
    args = parser.parse_args(argv)
    try:
        if args.command == "native":
            if args.source_scheme is None:
                raise ValueError("native 须提供 --source-scheme")
            result = sr.recheck_native_cases(args.input, source_scheme=args.source_scheme)
        else:
            payload = json.loads(args.input.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("输入须为 JSON 对象")
            operations = {
                "numbering": preview_numbering,
                "group": simulate_release_group,
                "compare": compare_results,
            }
            result = operations[args.command](payload)
    except (OSError, UnicodeError, ValueError, TypeError, lg.LedgerError, sqlite3.Error) as error:
        print(json.dumps({"status": "input_error", "error": str(error)}, ensure_ascii=False))
        return 3
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] in ("passed", "comparable"):
        return 0
    if result["status"] in ("missing", "review_required"):
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
