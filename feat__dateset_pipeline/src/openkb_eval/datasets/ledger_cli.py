"""累计台账命令行（任务 01）：人在仓库根目录就能跑，不需要改源码。

命令：

- ``submit``    提交一个批次（草案/失败/正式）；正式批次必须给 ``--quotas``（仅退役可不给），
                并通过 ``--mode mock|official`` 声明账本身份；
- ``summary``   当前有效规模与配额、历史条数（同一只读快照）；
- ``effective`` 某集当前有效单元明细，或 ``--version`` 指定的历史版本快照；
- ``history``   历史交付记录；
- ``retired``   当前已退役单元；``--history`` 输出多代退役记录；
- ``preview``   草案预检：按正式入账同一套规则判断“能否执行”，不写台账。

样例见 ``examples/ledger/``；台账文件与输出默认放在你指定的目录，不写入仓库。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from openkb_eval.datasets import ledger as lg

EXIT_OK = 0
EXIT_REJECTED = 1
EXIT_INPUT_ERROR = 2


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise lg.LedgerError(f"文件不存在：{path}") from None
    except (UnicodeError, ValueError) as error:
        raise lg.LedgerError(f"JSON 无法解析：{path}；{error}") from None


def _print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2))


def _add_mode(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--mode",
        choices=sorted(lg.MODES),
        default="mock",
        help="账本身份：mock=隔离模拟账本（默认），official=正式账本（当前未开放审核策略）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="跨批次累计台账（只统计已正式入库的唯一单元）")
    subs = parser.add_subparsers(dest="command", required=True)

    submit = subs.add_parser("submit", help="提交一个批次")
    submit.add_argument("--db", required=True, help="台账 SQLite 文件")
    submit.add_argument("--batch", required=True, help="批次 JSON（见 examples/ledger）")
    submit.add_argument(
        "--quotas",
        help="配额 JSON（examples/ledger/quotas_sample.json）；会新增单元时必须提供",
    )
    submit.add_argument("--json", action="store_true", help="以 JSON 输出结果与回执")
    _add_mode(submit)

    preview = subs.add_parser("preview", help="草案预检（不写台账）")
    preview.add_argument("--db", required=True, help="台账 SQLite 文件")
    preview.add_argument("--batch", required=True, help="草案 JSON")
    preview.add_argument("--quotas", help="配额 JSON")
    _add_mode(preview)

    summary = subs.add_parser("summary", help="当前有效规模与历史")
    summary.add_argument("--db", required=True, help="台账 SQLite 文件")

    for name, text in (
        ("history", "历史交付记录"),
        ("retired", "已退役单元"),
    ):
        command = subs.add_parser(name, help=text)
        command.add_argument("--db", required=True, help="台账 SQLite 文件")
        command.add_argument("--dataset", required=True, help="数据集编号，如 SEC-D1")
        if name == "retired":
            command.add_argument(
                "--history", action="store_true", help="输出多代退役记录（保留每次的内容与证据）"
            )

    effective = subs.add_parser("effective", help="某集当前有效单元明细或历史版本快照")
    effective.add_argument("--db", required=True, help="台账 SQLite 文件")
    effective.add_argument("--dataset", required=True, help="数据集编号")
    effective.add_argument("--version", help="历史版本快照（如 1.0.0）；缺省为当前有效集合")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "submit":
            record = lg.load_batch(_load_json(Path(args.batch)))
            quotas = lg.load_quotas(_load_json(Path(args.quotas))) if args.quotas else None
            with lg.Ledger(args.db) as ledger:
                result = ledger.submit(record, quotas=quotas, mode=args.mode)
            if args.json:
                _print(
                    {
                        "status": result.status,
                        "applied": result.applied,
                        "reason": result.reason,
                        "batch_id": result.batch_id,
                        "batch_sha256": result.batch_sha256,
                        "state": result.state,
                        "mode": result.mode,
                        "receipt": result.receipt,
                    }
                )
            else:
                print(f"{result.batch_id}：{result.status}（{result.reason or '已入账'}）")
            return EXIT_OK
        if args.command == "preview":
            record = lg.load_batch(_load_json(Path(args.batch)))
            quotas = lg.load_quotas(_load_json(Path(args.quotas))) if args.quotas else None
            with lg.Ledger(args.db) as ledger:
                _print(lg.preview_record(record, ledger, quotas=quotas, mode=args.mode))
            return EXIT_OK
        with lg.Ledger(args.db) as ledger:
            if args.command == "summary":
                _print(lg.summarize(ledger))
            elif args.command == "effective":
                rows = ledger.effective_units(args.dataset, version=args.version)
                _print(
                    {
                        "dataset": args.dataset,
                        "version": args.version,
                        "count": len(rows),
                        "units": rows,
                    }
                )
            elif args.command == "history":
                rows = ledger.history(args.dataset)
                _print({"dataset": args.dataset, "count": len(rows), "batches": rows})
            elif args.history:
                rows = ledger.retirement_history(args.dataset)
                _print({"dataset": args.dataset, "count": len(rows), "retirements": rows})
            else:
                rows = ledger.retired_units(args.dataset)
                _print({"dataset": args.dataset, "count": len(rows), "units": rows})
        return EXIT_OK
    except (lg.QuotaExceeded, lg.LedgerConflict, lg.LedgerScopeError) as error:
        print(f"拒绝：{error}", file=sys.stderr)
        return EXIT_REJECTED
    except (lg.InvalidEntry, lg.LedgerError) as error:
        print(f"无法执行：{error}", file=sys.stderr)
        return EXIT_INPUT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
