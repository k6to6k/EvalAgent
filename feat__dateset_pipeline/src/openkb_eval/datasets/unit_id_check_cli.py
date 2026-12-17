"""Check one ledger batch JSON against an existing SQLite ledger, read-only.

Run python -m openkb_eval.datasets.unit_id_check_cli --batch batch.json --ledger ledger.sqlite.
Exit codes are 0 for a successful ID check, 1 for a conflict, 2 for missing
comparison material and 3 for an input or database error.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any

from openkb_eval.datasets import ledger as lg
from openkb_eval.datasets.unit_id_check import check_batch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", type=Path, required=True)
    parser.add_argument("--ledger", type=Path)
    args = parser.parse_args(argv)
    try:
        value: Any = json.loads(args.batch.read_text(encoding="utf-8-sig"))
        if not isinstance(value, dict):
            raise ValueError("批次 JSON 必须是对象")
        report = check_batch(value, ledger_path=args.ledger)
    except (OSError, UnicodeError, ValueError, TypeError, sqlite3.Error, lg.LedgerError) as error:
        print(
            json.dumps(
                {"status": "input_error", "error": str(error), "read_only": True},
                ensure_ascii=False,
            )
        )
        return 3
    print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    return {"passed": 0, "failed": 1, "missing": 2}[report.status]


if __name__ == "__main__":
    raise SystemExit(main())
