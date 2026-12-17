"""manifest 业务对账命令行：文件指纹 / 唯一题数 / 各集数量 / 审核引用。

用法::

    manifest-reconcile <交付目录> \\
        [--quotas quotas.json] [--plan plan.json] \\
        [--reference reference.json] [--ledger ledger.sqlite --ledger-sha256 <batch_sha256>]

- ``--reference``：调用方给出的审核引用（批次/数据集/版本/策略/回执引用），
  不接受交付包自报；字段见 ``manifest_reconcile.Reference``；
- ``--ledger``：只核对**已存在**的台账文件；文件不存在时本条不通过，且绝不新建台账
  （``ledger.Ledger`` 构造会建库，这里改用只读连接读取批次事实）。

退出码：0 全部通过；1 有失败项；2 有缺材料/未实现/未对账（not_applicable）；3 输入错误。只读，不写台账。
结果总会打印到 stdout（即使调用方没有捕获），输入错误另外打印到 stderr。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from openkb_eval.datasets import manifest_reconcile as mr

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_PARTIAL = 2
EXIT_INPUT_ERROR = 3


class ReadOnlyLedger:
    """只读台账视图：只实现 ``ledger_fact``，不建库、不写 meta、不改 WAL。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._connection: sqlite3.Connection | None = None

    def __enter__(self) -> ReadOnlyLedger:
        self._connection = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        self._connection.row_factory = sqlite3.Row
        return self

    def __exit__(self, *exc: object) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def receipt_rows(self) -> list[dict[str, Any]]:
        """门禁回执的只读视图：回执 ID → 批次 / 内容指纹（package_sha256）。"""
        if self._connection is None:
            raise sqlite3.ProgrammingError("台账未打开（请用 with 语句）")
        try:
            rows = self._connection.execute("SELECT * FROM receipts").fetchall()
        except sqlite3.OperationalError:
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["receipt_id"] = str(item.get("receipt_id") or "")
            item["batch_id"] = str(item.get("batch_id") or "")
            if not item.get("package_sha256"):
                item.pop("package_sha256", None)
            out.append(item)
        return out

    def batch_row(self, batch_sha256: str) -> dict[str, Any] | None:
        """台账行里与交付对账有关的可选列：文件冻结指纹与包摘要（只读）。"""
        if self._connection is None:
            raise sqlite3.ProgrammingError("台账未打开（请用 with 语句）")
        try:
            row = self._connection.execute(
                "SELECT files, package_sha256 FROM batches WHERE batch_sha256 = ?",
                (batch_sha256,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        try:
            files = json.loads(str(row["files"])) if row["files"] else {}
        except ValueError:
            files = {}
        return {
            "files": files if isinstance(files, dict) else {},
            "package_sha256": row["package_sha256"],
        }

    def ledger_fact(self, batch_sha256: str) -> dict[str, Any] | None:
        if self._connection is None:
            raise sqlite3.ProgrammingError("台账未打开（请用 with 语句）")
        row = self._connection.execute(
            "SELECT batch_id, state, mode, dataset, version, previous_version, change_kind"
            " FROM batches WHERE batch_sha256 = ?",
            (batch_sha256,),
        ).fetchone()
        if row is None:
            return None
        fact = dict(row)
        fact["batch_sha256"] = batch_sha256
        fact["units"] = [
            {"unit_id": str(unit["unit_id"]), "content_sha256": str(unit["content_sha256"])}
            for unit in self._connection.execute(
                "SELECT unit_id, content_sha256 FROM batch_units WHERE batch_sha256 = ?"
                " ORDER BY unit_id",
                (batch_sha256,),
            )
        ]
        return fact


def _registry(reference: mr.Reference) -> list[dict[str, Any]]:
    """回执或台账文件本身也能提供“回执 → 批次 / 内容指纹”的登记（只读）。"""
    rows: list[dict[str, Any]] = []
    path = Path(str(reference.review_reference or ""))
    if path.is_file():
        if path.suffix == ".json":
            value: object = json.loads(path.read_text(encoding="utf-8"))
            rows.extend(
                item
                for item in (value if isinstance(value, list) else [value])
                if isinstance(item, dict)
            )
        elif path.suffix in (".sqlite", ".db", ".sqlite3"):
            with ReadOnlyLedger(path) as ledger:
                rows.extend(ledger.receipt_rows())
    return rows


def _json(path: str | None) -> dict[str, Any] | None:
    if path is None:
        return None
    value: object = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} 不是 JSON 对象")
    return {str(key): item for key, item in value.items()}


def _exit_for(status: str) -> int:
    """not_applicable 不是通过：有未对账项时退出码 2（87776 F5/F6）。"""
    if status == "failed":
        return EXIT_FAILED
    if status in ("missing", "unimplemented", "not_applicable"):
        return EXIT_PARTIAL
    return EXIT_OK


def _run(args: argparse.Namespace) -> tuple[int, str]:
    """返回 (退出码, 输出文本)；输出由 ``main`` 统一打印。"""
    try:
        # 给了 --quotas 但表为空 → 显式空表（{}）；没给才是 None（87815 F5）
        quotas = mr.load_quota(args.quotas) if args.quotas else None
        plan_raw = _json(args.plan)
        plan = (
            {str(k): int(v) for k, v in plan_raw.items() if not str(k).startswith("_")}
            if plan_raw
            else None
        )
        reference_raw = _json(args.reference) or {}
        # receipts 由 _registry 统一补齐，输入 JSON 里若也带 receipts 先留出来（87792 F4）
        inlined = reference_raw.get("receipts")
        identity = mr.Reference(
            **{k: v for k, v in reference_raw.items() if k in mr.Reference.__dataclass_fields__}
        )
        registry = (
            [dict(item) for item in inlined if isinstance(item, dict)]
            if isinstance(inlined, list)
            else []
        )
        registry = registry + _registry(identity)
        if args.ledger and Path(args.ledger).is_file():
            # 台账里也登记了回执（回执 ID → 批次）：一并只读取出，供“回执是否属于本批”核对
            with ReadOnlyLedger(Path(args.ledger)) as ledger:
                known = {str(item.get("receipt_id")) for item in registry}
                registry = registry + [
                    row for row in ledger.receipt_rows() if str(row.get("receipt_id")) not in known
                ]
        # 只读台账回执行：供“回执所属批次 / 回执 package_sha256”核对（按需打开，不常驻连接）
        receipt_reader = None
        if args.ledger and Path(args.ledger).is_file():
            ledger_file = Path(args.ledger)

            def receipt_reader() -> list[dict[str, Any]]:  # noqa: F811 - 局部闭包
                with ReadOnlyLedger(ledger_file) as opened:
                    return opened.receipt_rows()

        reference = dataclasses.replace(
            identity, receipts=registry or None, receipt_rows=receipt_reader
        )
        if args.ledger_sha256:
            reference.ledger_sha256 = args.ledger_sha256
    except (OSError, ValueError, TypeError) as error:
        return EXIT_INPUT_ERROR, f"输入错误：{error}"
    reference_arg = reference if reference_raw else None
    ledger_arg = Path(args.ledger) if args.ledger else None
    if ledger_arg is not None and not ledger_arg.is_file():
        result = mr.reconcile(args.directory, reference=reference_arg, quotas=quotas, plan=plan)
        result.add(
            "审核引用",
            "failed",
            f"台账 {str(ledger_arg)!r} 不存在：只核对已存在的台账，不新建",
            basis="台账只读",
        )
        return _exit_for(result.status), mr.to_json(result)
    try:
        if ledger_arg is not None:
            with ReadOnlyLedger(ledger_arg) as ledger:
                result = mr.reconcile(
                    args.directory, reference=reference_arg, quotas=quotas, plan=plan, ledger=ledger
                )
        else:
            result = mr.reconcile(args.directory, reference=reference_arg, quotas=quotas, plan=plan)
    except (OSError, sqlite3.Error) as error:
        return EXIT_INPUT_ERROR, f"台账或目录错误：{error}"
    return _exit_for(result.status), mr.to_json(result)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="manifest-reconcile", description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--quotas", default=None, help="配额文件（datasets[].units）")
    parser.add_argument("--plan", default=None, help='各集计划数 JSON，如 {"QA-D1": 20}')
    parser.add_argument("--reference", default=None, help="审核引用 JSON")
    parser.add_argument("--ledger", default=None, help="已存在的台账 sqlite 路径（只读打开）")
    parser.add_argument("--ledger-sha256", default=None)
    args = parser.parse_args(argv)
    code, text = _run(args)
    print(text)
    if code == EXIT_INPUT_ERROR:
        print(text, file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
