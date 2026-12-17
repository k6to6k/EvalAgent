"""产出控制命令行（任务 02，v2）：在仓库根目录即可跑，不需要改源码。

命令：

- ``plan``     用计划 JSON + 台账 + 配额创建计划并首轮核算（不占用预算）；
- ``dispatch`` 派发若干个生成任务（``--request-id`` 必填，回执丢失后用同一标识重试不会重复派发）；
- ``result``   登记生成/审核结果（passed/failed/rejected；重复回调只记一次，内容不同则拒绝）；
- ``release``  释放一个真实尝试的在途占用（``--attempt-id``，只释放未回调的尝试）；
- ``settle``   把已由任务 01 入账的待入账结果结算掉；
- ``cancel``   取消计划，释放剩余占用并返回实际释放数；
- ``budget``   查看各集配额、有效数、其他占用、本计划在途/待入账、剩余交付与尝试预算；
- ``status``   计划全貌（预算、结果、台账一致性核对）。

每个子命令只读取自己的参数。示例见 ``examples/generation/``。台账一律只读打开；控制库独立于台账文件。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from openkb_eval.datasets import generation_control as gc
from openkb_eval.datasets import ledger as lg

EXIT_OK = 0
EXIT_REJECTED = 1
EXIT_INPUT_ERROR = 2


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise gc.ControlError(f"文件不存在：{path}") from None
    except (UnicodeError, ValueError) as error:
        raise gc.ControlError(f"JSON 无法解析：{path}；{error}") from None


def _print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2))


def load_plan(payload: dict[str, Any]) -> gc.BatchPlan:
    if not isinstance(payload, dict):
        raise gc.InvalidInput("计划输入必须是 JSON 对象")
    targets = payload.get("targets")
    delivery = payload.get("delivery_targets")
    if not isinstance(targets, dict) or not isinstance(delivery, dict):
        raise gc.InvalidInput("计划必须包含 targets 与 delivery_targets")
    retire = payload.get("retire_unit_ids") or {}
    if not isinstance(retire, dict):
        raise gc.InvalidInput("retire_unit_ids 必须是 dataset → 数组")
    raw_origin = payload.get("origin")
    if raw_origin is None:
        origin: dict[str, str] = {}
    elif isinstance(raw_origin, dict):
        origin = {str(k): str(v) for k, v in raw_origin.items()}
    else:
        raise gc.InvalidInput("origin 必须是 dataset → 数据集 的 JSON 对象")
    paired = payload.get("paired") or []
    if not isinstance(paired, list) or not all(
        isinstance(group, list) and all(isinstance(item, str) for item in group) for group in paired
    ):
        raise gc.InvalidInput('paired 必须是数据集数组的数组，例如 [["QA-D4","QA-D4C"]]')
    plan_id = payload.get("plan_id")
    if not isinstance(plan_id, str) or not plan_id:
        raise gc.InvalidInput("计划必须给出 plan_id")
    # R8：非法值不被替换成默认值（例如 candidate_cap=0 不能变成 3）
    candidate_cap = payload.get("candidate_cap", 3)
    if type(candidate_cap) is not int or candidate_cap < 1:
        raise gc.InvalidInput("candidate_cap 必须是正整数")
    return gc.BatchPlan(
        plan_id=plan_id,
        targets={str(k): str(v) for k, v in targets.items()},
        delivery_targets={str(k): v for k, v in delivery.items()},
        candidate_budget=payload.get("candidate_budget"),
        origin=origin,
        retire_unit_ids={str(k): tuple(v) for k, v in retire.items()},
        candidate_cap=candidate_cap,
        paired=tuple(tuple(group) for group in paired),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="满额后的产出控制（任务 02）")
    subs = parser.add_subparsers(dest="command", required=True)

    plan = subs.add_parser("plan", help="创建计划并首轮核算")
    plan.add_argument("--ledger", required=True)
    plan.add_argument("--control", required=True)
    plan.add_argument("--plan", required=True)
    plan.add_argument("--quotas", required=True)
    plan.add_argument("--config-version", default="unknown")
    plan.add_argument("--ledger-mode", choices=sorted(lg.MODES), default="mock")

    dispatch = subs.add_parser("dispatch", help="派发生成任务")
    dispatch.add_argument("--ledger", required=True)
    dispatch.add_argument("--control", required=True)
    dispatch.add_argument("--plan-id", required=True)
    dispatch.add_argument("--dataset", required=True)
    dispatch.add_argument("--count", type=int, required=True)
    dispatch.add_argument("--quotas", required=True)
    dispatch.add_argument("--config-version", default="unknown")
    dispatch.add_argument("--request-id", required=True, help="本次派发请求标识（重试复用）")
    dispatch.add_argument("--origin-unit", help="派生任务的来源题编号（如 QA-D1-0001）")
    dispatch.add_argument("--ledger-mode", choices=sorted(lg.MODES), default="mock")

    result = subs.add_parser("result", help="登记结果")
    result.add_argument("--control", required=True)
    result.add_argument("--plan-id", required=True)
    result.add_argument("--result-id", required=True, help="派发返回的 attempt_id")
    result.add_argument("--dataset", required=True)
    result.add_argument("--state", choices=sorted(gc.RESULT_STATES), required=True)
    result.add_argument("--unit-id")
    result.add_argument(
        "--content-sha256", help="候选内容指纹（passed 必填，用于核对任务 01 的接收事实）"
    )

    release = subs.add_parser("release", help="释放一个真实尝试")
    release.add_argument("--control", required=True)
    release.add_argument("--plan-id", required=True)
    release.add_argument("--dataset", required=True)
    release.add_argument("--attempt-id", required=True)
    release.add_argument("--reason", default="failed")

    settle = subs.add_parser("settle", help="结算已入账的待入账结果")
    settle.add_argument("--dataset", help="只结算某个数据集")
    settle.add_argument("--control", required=True)
    settle.add_argument("--ledger", required=True)
    settle.add_argument("--plan-id", required=True)

    cancel = subs.add_parser("cancel", help="取消计划")
    cancel.add_argument("--control", required=True)
    cancel.add_argument("--plan-id", required=True)
    cancel.add_argument("--ledger", required=True)

    budget = subs.add_parser("budget", help="查看预算")
    budget.add_argument("--ledger", required=True)
    budget.add_argument("--control", required=True)
    budget.add_argument("--plan-id", required=True)
    budget.add_argument("--quotas", required=True)
    budget.add_argument("--config-version", default="unknown")

    status = subs.add_parser("status", help="计划全貌")
    status.add_argument("--ledger", required=True)
    status.add_argument("--control", required=True)
    status.add_argument("--plan-id", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "result":
            with gc.GenerationControl(args.control) as control:
                _print(
                    control.report_result(
                        args.plan_id,
                        result_id=args.result_id,
                        dataset=args.dataset,
                        state=args.state,
                        unit_id=args.unit_id,
                        content_sha256=args.content_sha256,
                    )
                )
            return EXIT_OK
        if args.command == "release":
            with gc.GenerationControl(args.control) as control:
                _print(
                    control.release(
                        args.plan_id,
                        attempt_id=args.attempt_id,
                        dataset=args.dataset,
                        reason=args.reason,
                    )
                )
            return EXIT_OK
        if args.command == "settle":
            with lg.Ledger(args.ledger) as ledger, gc.GenerationControl(args.control) as control:
                _print(control.settle(args.plan_id, ledger=ledger, dataset=args.dataset))
            return EXIT_OK
        if args.command == "cancel":
            with lg.Ledger(args.ledger) as ledger, gc.GenerationControl(args.control) as control:
                _print(control.cancel(args.plan_id, ledger=ledger))
            return EXIT_OK
        if args.command == "status":
            with lg.Ledger(args.ledger) as ledger, gc.GenerationControl(args.control) as control:
                view = control.plan_view(args.plan_id)
                view["consistency"] = {
                    dataset: control.verify_units(args.plan_id, dataset=dataset, ledger=ledger)
                    for dataset in view["budgets"]
                }
                _print(view)
            return EXIT_OK
        if args.command == "budget":
            quotas = lg.load_quotas(_load_json(Path(args.quotas)))
            with lg.Ledger(args.ledger) as ledger, gc.GenerationControl(args.control) as control:
                _print(
                    control.budget_snapshot(
                        args.plan_id,
                        ledger=ledger,
                        quotas=quotas,
                        config_version=args.config_version,
                    )
                )
            return EXIT_OK
        # plan / dispatch：这两个子命令才有 quotas 与 ledger-mode
        quotas = lg.load_quotas(_load_json(Path(args.quotas)))
        with lg.Ledger(args.ledger) as ledger:
            if ledger.mode is not None and ledger.mode != args.ledger_mode:
                raise gc.ControlError(
                    f"台账模式为 {ledger.mode}，与 --ledger-mode {args.ledger_mode} 不一致"
                )
            with gc.GenerationControl(args.control) as control:
                if args.command == "plan":
                    result = control.create_plan(
                        load_plan(_load_json(Path(args.plan))),
                        ledger=ledger,
                        quotas=quotas,
                        config_version=args.config_version,
                    )
                else:
                    origin = args.origin_unit

                    def attempt_origin(attempt_id: str, index: int) -> dict[str, Any]:
                        if origin is None:
                            return {}
                        return {"unit_id": origin, "attempt": index + 1}

                    result = control.dispatch(
                        args.plan_id,
                        dataset=args.dataset,
                        count=args.count,
                        ledger=ledger,
                        quotas=quotas,
                        config_version=args.config_version,
                        request_id=args.request_id,
                        attempt_origin=attempt_origin,
                    )
        _print(result)
        return EXIT_OK
    except (
        gc.StalePlan,
        gc.PlanClosed,
        gc.BudgetExhausted,
        gc.UnknownAttempt,
        gc.CallbackConflict,
        gc.IdempotencyConflict,
    ) as error:
        print(f"拒绝：{error}", file=sys.stderr)
        return EXIT_REJECTED
    except (gc.ControlError, lg.LedgerError) as error:
        print(f"无法执行：{error}", file=sys.stderr)
        return EXIT_INPUT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
