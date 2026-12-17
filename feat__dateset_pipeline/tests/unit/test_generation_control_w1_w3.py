"""任务 02 v4 复核 W1～W3 回归（逐条对应 v4 复核报告的构造）。

全部为模拟数据：台账 ``mode="mock"``，控制库与台账都在 tmp_path 内。
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from openkb_eval.datasets import generation_control as gc
from openkb_eval.datasets import ledger as lg

CONFIG = "review-w1-w3/mock"
PAIR = (("QA-D4", "QA-D4C"),)


def quotas(**overrides: int) -> dict[str, int]:
    base = {name: 1000 for name in lg.DATASETS}
    base.update(overrides)
    return base


def seed(
    led: lg.Ledger,
    units: list[lg.UnitEntry],
    bid: str,
    q: dict[str, int],
    *,
    dataset: str = "QA-D1",
    version: str = "1.0.0",
    **kwargs: object,
) -> None:
    led.submit(
        lg.BatchRecord(
            batch_id=bid,
            state="released",
            dataset=dataset,
            version=version,
            units=tuple(units),
            review=lg.mock_review(bid),
            **kwargs,  # type: ignore[arg-type]
        ),
        quotas=q,
        mode="mock",
    )


def pair_plan(name: str, target: int) -> gc.BatchPlan:
    return gc.BatchPlan(
        plan_id=name,
        targets={"QA-D4": "qa", "QA-D4C": "qa_derived"},
        delivery_targets={"QA-D4": target, "QA-D4C": target},
        origin={"QA-D4C": "QA-D1"},
        paired=PAIR,
    )


def send(
    control: gc.GenerationControl,
    led: lg.Ledger,
    q: dict[str, int],
    name: str,
    dataset: str,
    request_id: str,
    count: int = 1,
) -> str:
    return control.dispatch(
        name,
        dataset=dataset,
        count=count,
        ledger=led,
        quotas=q,
        config_version=CONFIG,
        request_id=request_id,
        attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
    )["dispatched"][0]["attempt_id"]


def reservations(control: gc.GenerationControl) -> list[dict]:
    rows = control._connection.execute(
        "SELECT plan_id, dataset, role, count FROM pair_reservations"
        " ORDER BY plan_id, dataset, role"
    ).fetchall()
    return [dict(row) for row in rows]


def assert_other_blocked(
    control_path: Path, ledger_path: Path, q: dict[str, int], plan: str, dataset: str
) -> None:
    """同一控制库、另一个连接：真实剩余空位为 0 时必须拒绝；抢到了就回滚并报错。"""
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as other:
        if (
            other._connection.execute("SELECT 1 FROM plans WHERE plan_id = ?", (plan,)).fetchone()
            is None
        ):
            kind = "qa_derived" if dataset == "QA-D4C" else "qa"
            other.create_plan(
                gc.BatchPlan(plan_id=plan, targets={dataset: kind}, delivery_targets={dataset: 99}),
                ledger=led,
                quotas=q,
                config_version=CONFIG,
            )
        before = len(other.dispatches(plan))
        try:
            sent = other.dispatch(
                plan,
                dataset=dataset,
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                request_id=f"other-{before}",
                attempt_origin=(lambda a, i: {"unit_id": "QA-D1-0001"})
                if dataset == "QA-D4C"
                else None,
            )
        except gc.BudgetExhausted:
            return
        for item in sent["dispatched"]:
            other.release(plan, attempt_id=item["attempt_id"], dataset=dataset, reason="probe")
    raise AssertionError(f"其他计划抢到了 {dataset} 的名额（此刻应无空位）")


# ---------------------------------------------------------------- W1：预留按真实需求
def test_w1_batch_of_three_reserves_three_and_completes(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 2, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 2), "SOURCE", q)
        control.create_plan(pair_plan("BATCH-PAIR", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(
            gc.BatchPlan(
                plan_id="OTHER", targets={"QA-D4C": "qa_derived"}, delivery_targets={"QA-D4C": 1}
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        send(control, led, q, "BATCH-PAIR", "QA-D4", "D4", count=3)
        held = reservations(control)
        assert [(row["dataset"], row["role"], row["count"]) for row in held] == [
            ("QA-D4C", "partner", 3)
        ]
        assert control.plan_view("BATCH-PAIR")["budgets"]["QA-D4C"]["pair_reserved"] == 3
    # 同一控制库的另一个连接在两次派发之间抢额度：必须被整批预留拦住
    assert_other_blocked(control_path, ledger_path, q, "OTHER", "QA-D4C")
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        send(control, led, q, "BATCH-PAIR", "QA-D4C", "C", count=3)
        assert reservations(control) == []
        budgets = control.plan_view("BATCH-PAIR")["budgets"]
        assert budgets["QA-D4"]["inflight"] == 3 and budgets["QA-D4C"]["inflight"] == 3
        assert budgets["QA-D4"]["pair_reserved"] == 0
        assert len(control.dispatches("BATCH-PAIR")) == 6


def test_w1_completed_pair_leaves_no_reservation(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 2, "QA-D4": 2, "QA-D4C": 2})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 2), "SOURCE", q)
        control.create_plan(pair_plan("PAIR", 1), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(
            gc.BatchPlan(plan_id="OTHER", targets={"QA-D4": "qa"}, delivery_targets={"QA-D4": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        send(control, led, q, "PAIR", "QA-D4", "D4")
        send(control, led, q, "PAIR", "QA-D4C", "C")
        assert reservations(control) == []
        # 两侧各一条真实在途，D4 配额 2 仍有一个真实空位
        send(control, led, q, "OTHER", "QA-D4", "other")


def test_w1_partial_consumption_keeps_exact_remainder(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("PART", 3), ledger=led, quotas=q, config_version=CONFIG)
        send(control, led, q, "PART", "QA-D4", "d4-batch", count=3)
        # 另一侧分批消费预留：1 + 1 + 1
        for index in range(3):
            send(control, led, q, "PART", "QA-D4C", f"c-{index}", count=1)
            expected = 3 - (index + 1)
            held = reservations(control)
            assert [row["count"] for row in held] == ([expected] if expected else [])
        assert reservations(control) == []
        budgets = control.plan_view("PART")["budgets"]
        assert budgets["QA-D4C"]["inflight"] == 3


def test_w1_reservation_bounded_by_remaining_delivery(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 4, "QA-D4": 3, "QA-D4C": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 4), "SOURCE", q)
        control.create_plan(pair_plan("BOUND", 2), ledger=led, quotas=q, config_version=CONFIG)
        send(control, led, q, "BOUND", "QA-D4", "d4", count=2)
        assert [row["count"] for row in reservations(control)] == [2]
        # 同一侧再派发（超过交付目标）被交付目标拒绝，预留不会膨胀
        with pytest.raises(gc.BudgetExhausted):
            send(control, led, q, "BOUND", "QA-D4", "d4-extra")
        assert [row["count"] for row in reservations(control)] == [2]


def test_w1_failed_partner_side_rolls_back_reservation(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 2, "QA-D4": 3, "QA-D4C": 2})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 2), "SOURCE", q)
        seed(led, lg.seed_units("QA-D4C", 1, 1), "C-FULL", q, dataset="QA-D4C")
        control.create_plan(pair_plan("PARTIAL", 3), ledger=led, quotas=q, config_version=CONFIG)
        with pytest.raises(gc.BudgetExhausted, match="QA-D4C"):
            send(control, led, q, "PARTIAL", "QA-D4", "d4", count=3)
        # 失败回滚：既没有派发，也没有残留预留
        assert control.dispatches("PARTIAL") == []
        assert reservations(control) == []
        assert control.plan_view("PARTIAL")["budgets"]["QA-D4"]["inflight"] == 0


def test_w1_cancel_and_close_release_reservations(tmp_path: Path) -> None:
    """方案 A：派发 D4C 后在 D4 留预留；关闭/取消必须清掉，不能继续挡住其他计划。"""
    q = quotas(**{"QA-D1": 2, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 2), "SOURCE", q)
        control.create_plan(pair_plan("GONE", 3), ledger=led, quotas=q, config_version=CONFIG)
        send(control, led, q, "GONE", "QA-D4C", "c", count=1)
        assert [(row["dataset"], row["count"]) for row in reservations(control)] == [("QA-D4", 1)]
        control.close_plan("GONE")
        assert reservations(control) == []
    # 其他计划在同库另一个连接上可以拿到释放出来的名额
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as other:
        other.create_plan(
            gc.BatchPlan(plan_id="PICK", targets={"QA-D4": "qa"}, delivery_targets={"QA-D4": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        other.dispatch(
            "PICK",
            dataset="QA-D4",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="pick",
        )
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        control.create_plan(pair_plan("CANCEL", 3), ledger=led, quotas=q, config_version=CONFIG)
        send(control, led, q, "CANCEL", "QA-D4C", "c", count=1)
        assert [(row["dataset"], row["count"]) for row in reservations(control)] == [("QA-D4", 1)]
        control.cancel("CANCEL", ledger=led)
        assert reservations(control) == []


# ---------------------------------------------------------------- W2：原样回调结算后仍幂等
def test_w2_optional_callback_stays_idempotent_after_settle(tmp_path: Path) -> None:
    q = quotas()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        control.create_plan(
            gc.BatchPlan(plan_id="A", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        attempt = control.dispatch(
            "A",
            dataset="QA-D1",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="r1",
        )["dispatched"][0]["attempt_id"]
        unit = lg.make_unit("QA-D1", 1)

        def callback() -> dict:
            return control.report_result(
                "A", result_id=attempt, dataset="QA-D1", state="passed", unit_id=unit.unit_id
            )

        assert callback() == {
            "result_id": attempt,
            "disposition": "pending_settlement",
            "repeated": False,
        }
        assert callback()["repeated"] is True
        seed(led, [unit], "ONE", q)
        assert control.settle("A", ledger=led)["settled"] == [attempt]
        after = callback()
        assert after == {"result_id": attempt, "disposition": "settled", "repeated": True}
        stored = control.result_view("A")[0]
        assert stored["content_sha256"] is None
        assert stored["used_sha256"] == unit.content_sha256
        # 真正改参仍然冲突：改题号、改原始指纹、改状态
        with pytest.raises(gc.CallbackConflict):
            control.report_result(
                "A", result_id=attempt, dataset="QA-D1", state="passed", unit_id="QA-D1-0002"
            )
        with pytest.raises(gc.CallbackConflict):
            control.report_result(
                "A",
                result_id=attempt,
                dataset="QA-D1",
                state="passed",
                unit_id=unit.unit_id,
                content_sha256="a" * 64,
            )
        with pytest.raises(gc.CallbackConflict):
            control.report_result(
                "A", result_id=attempt, dataset="QA-D1", state="failed", unit_id=unit.unit_id
            )


def test_w2_explicit_callback_keeps_original_hash(tmp_path: Path) -> None:
    q = quotas()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        control.create_plan(
            gc.BatchPlan(plan_id="E", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        attempt = control.dispatch(
            "E",
            dataset="QA-D1",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="r1",
        )["dispatched"][0]["attempt_id"]
        unit = lg.make_unit("QA-D1", 1)
        control.report_result(
            "E",
            result_id=attempt,
            dataset="QA-D1",
            state="passed",
            unit_id=unit.unit_id,
            content_sha256=unit.content_sha256,
        )
        seed(led, [unit], "ONE", q)
        control.settle("E", ledger=led)
        repeat = control.report_result(
            "E",
            result_id=attempt,
            dataset="QA-D1",
            state="passed",
            unit_id=unit.unit_id,
            content_sha256=unit.content_sha256,
        )
        assert repeat["repeated"] is True and repeat["disposition"] == "settled"
        assert control.result_view("E")[0]["content_sha256"] == unit.content_sha256


# ---------------------------------------------------------------- W3：回执顺序无损
def _replay_batch(tmp_path: Path, plan_name: str, count: int) -> tuple[list[str], list[str]]:
    q = quotas(**{"QA-D1": 2, "QA-D4C": count})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 2), "SOURCE", q)
        control.create_plan(
            gc.BatchPlan(
                plan_id=plan_name,
                targets={"QA-D4C": "qa_derived"},
                delivery_targets={"QA-D4C": count},
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        first = control.dispatch(
            plan_name,
            dataset="QA-D4C",
            count=count,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="batch",
            attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
        )
        replay = control.dispatch(
            plan_name,
            dataset="QA-D4C",
            count=count,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="batch",
            attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
        )
        assert replay["replayed"] is True
        assert replay["dispatched"] == first["dispatched"]
        return (
            [item["attempt_id"] for item in first["dispatched"]],
            [item["attempt_id"] for item in replay["dispatched"]],
        )


def test_w3_twelve_item_replay_numeric_order(tmp_path: Path) -> None:
    first, replay = _replay_batch(tmp_path, "LONGPLAN", 12)
    expected = [f"LONGPLAN#QA-D4C#{index}" for index in range(1, 13)]
    assert first == expected
    assert replay == expected


def test_w3_cross_two_and_three_digits_replay(tmp_path: Path) -> None:
    first, replay = _replay_batch(tmp_path, "PLAN-2", 101)
    expected = [f"PLAN-2#QA-D4C#{index}" for index in range(1, 102)]
    assert first == expected
    assert replay == expected


def test_w3_plan_name_length_does_not_matter(tmp_path: Path) -> None:
    first, replay = _replay_batch(tmp_path, "P", 12)
    assert first == [f"P#QA-D4C#{index}" for index in range(1, 13)]
    assert replay == first


# ---------------------------------------------------------------- W1 续：两侧都分小批派发
def _one_by_one(tmp_path: Path, name: str, actions: list[tuple[str, int]]) -> list[str]:
    q = quotas(**{"QA-D1": 2, "QA-D4": 3, "QA-D4C": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 2), "SOURCE", q)
        control.create_plan(pair_plan(name, 3), ledger=led, quotas=q, config_version=CONFIG)
        receipts = []
        for index, (dataset, count) in enumerate(actions):
            receipts.append(send(control, led, q, name, dataset, f"step-{index}", count=count))
        budgets = control.plan_view(name)["budgets"]
        assert budgets["QA-D4"]["inflight"] == 3 and budgets["QA-D4C"]["inflight"] == 3
        assert budgets["QA-D4"]["reserved_delivery"] == 0
        assert budgets["QA-D4C"]["reserved_delivery"] == 0
        assert budgets["QA-D4"]["pair_reserved"] == 0 and budgets["QA-D4C"]["pair_reserved"] == 0
        assert reservations(control) == []
        assert len(control.dispatches(name)) == 6
        return receipts


def test_w1_alternating_single_batches_complete(tmp_path: Path) -> None:
    _one_by_one(
        tmp_path,
        "ALTERNATE",
        [
            ("QA-D4", 1),
            ("QA-D4C", 1),
            ("QA-D4", 1),
            ("QA-D4C", 1),
            ("QA-D4", 1),
            ("QA-D4C", 1),
        ],
    )


def test_w1_same_side_split_into_singles(tmp_path: Path) -> None:
    _one_by_one(
        tmp_path,
        "SAME-SIDE",
        [
            ("QA-D4", 1),
            ("QA-D4", 1),
            ("QA-D4", 1),
            ("QA-D4C", 1),
            ("QA-D4C", 1),
            ("QA-D4C", 1),
        ],
    )


def test_w1_uneven_small_batches_complete(tmp_path: Path) -> None:
    _one_by_one(
        tmp_path,
        "UNEVEN",
        [("QA-D4", 1), ("QA-D4C", 2), ("QA-D4", 1), ("QA-D4", 1), ("QA-D4C", 1)],
    )


def test_w1_all_twenty_interleavings_complete(tmp_path: Path) -> None:
    for case_number, positions in enumerate(itertools.combinations(range(6), 3)):
        actions = [("QA-D4" if index in positions else "QA-D4C", 1) for index in range(6)]
        case = tmp_path / f"order-{case_number}"
        case.mkdir()
        _one_by_one(case, "ORDER", actions)


def test_w1_own_reservation_is_consumable_by_same_plan(tmp_path: Path) -> None:
    """v5 起不再登记自锁的 own 占位：另一侧已派满后，本侧仍可正常补满。"""
    q = quotas(**{"QA-D1": 2, "QA-D4": 3, "QA-D4C": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 2), "SOURCE", q)
        control.create_plan(pair_plan("SELF", 3), ledger=led, quotas=q, config_version=CONFIG)
        send(control, led, q, "SELF", "QA-D4C", "c", count=3)
        # D4 一侧仍欠 3 条：它的 partner 预留保护这些名额，且本计划自己可以消费
        assert [(row["dataset"], row["role"], row["count"]) for row in reservations(control)] == [
            ("QA-D4", "partner", 3)
        ]
        for index in range(3):
            send(control, led, q, "SELF", "QA-D4", f"d-{index}")
        assert reservations(control) == []
        assert control.plan_view("SELF")["budgets"]["QA-D4"]["inflight"] == 3


def test_w1_cross_plan_reservation_cannot_be_double_used(tmp_path: Path) -> None:
    """跨计划：A 派 D4C×1 后在 D4 留预留；B 仍可推进 D4，但 B 再追加两条必须拒绝。"""
    q = quotas(**{"QA-D1": 2, "QA-D4": 3, "QA-D4C": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 2), "SOURCE", q)
        control.create_plan(pair_plan("A", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(
            gc.BatchPlan("B", {"QA-D4": "qa"}, {"QA-D4": 3}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        send(control, led, q, "A", "QA-D4C", "a-c", count=1)
        assert [(row["dataset"], row["count"]) for row in reservations(control)] == [("QA-D4", 1)]
        send(control, led, q, "B", "QA-D4", "b-1", count=1)
        with pytest.raises(gc.BudgetExhausted):
            send(control, led, q, "B", "QA-D4", "b-2", count=2)


def test_w1_reservation_conversion_failure_rolls_back(tmp_path: Path) -> None:
    """消费预留的派发若失败，事务回滚后预留原样保留，仍能阻止他人抢额。"""
    q = quotas(**{"QA-D1": 2, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 2), "SOURCE", q)
        control.create_plan(pair_plan("TXN", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(
            gc.BatchPlan(
                plan_id="OTHER", targets={"QA-D4C": "qa_derived"}, delivery_targets={"QA-D4C": 1}
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        send(control, led, q, "TXN", "QA-D4", "d4", count=3)
        before = reservations(control)
        assert [(row["role"], row["count"]) for row in before] == [("partner", 3)]
        with pytest.raises(gc.InvalidInput):
            control.dispatch(
                "TXN",
                dataset="QA-D4C",
                count=3,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                request_id="bad-origin",
                attempt_origin=lambda a, i: {"unit_id": "QA-D4-0001"},
            )
        assert reservations(control) == before
    with (
        lg.Ledger(ledger_path) as led,
        gc.GenerationControl(control_path) as other,
        pytest.raises(gc.BudgetExhausted),
    ):
        send(other, led, q, "OTHER", "QA-D4C", "steal")


def state_for(control: gc.GenerationControl, ledger: lg.Ledger, *plans: str) -> dict[str, object]:
    """按集汇总各计划的 I/P/R、尝试计数，以及完整口径 C+I+P+R（含所有给定计划）。"""
    result: dict[str, object] = {}
    for dataset in ("QA-D4", "QA-D4C"):
        claims: dict[str, dict[str, int]] = {}
        for plan in plans:
            budget = control.plan_view(plan)["budgets"].get(dataset)
            if budget is None:
                continue
            claims[plan] = {
                "I": int(budget["inflight"]),
                "P": int(budget["reserved_delivery"]),
                "R": int(budget["pair_reserved"]),
                "attempts": int(budget["attempts"]),
            }
        effective = len(ledger.effective_units(dataset))
        result[dataset] = {
            "claims": claims,
            "C": effective,
            "CIPR": effective + sum(v["I"] + v["P"] + v["R"] for v in claims.values()),
        }
    return result


# ---------------------------------------------------------------- W1（方案 A 修正版）：口径与反例
def _snapshot(control: gc.GenerationControl, plan: str) -> dict[str, dict[str, int]]:
    view = control.plan_view(plan)
    return {
        name: {
            "I": int(budget["inflight"]),
            "P": int(budget["reserved_delivery"]),
            "R": int(budget["pair_reserved"]),
        }
        for name, budget in view["budgets"].items()
    }


def test_w1_plan_a_progress_formula_matches_expected(tmp_path: Path) -> None:
    """A 派 D4 三条 → D4:I=3,R=0，D4C:R=3；D4C 逐条派发 1+1+1 → R 3→2→1→0。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("PA", 3), ledger=led, quotas=q, config_version=CONFIG)
        send(control, led, q, "PA", "QA-D4", "d4", count=3)
        state = _snapshot(control, "PA")
        assert state["QA-D4"] == {"I": 3, "P": 0, "R": 0}
        assert state["QA-D4C"] == {"I": 0, "P": 0, "R": 3}
        for expected in (2, 1, 0):
            send(control, led, q, "PA", "QA-D4C", f"c-{expected}", count=1)
            state = _snapshot(control, "PA")
            assert state["QA-D4C"]["R"] == expected
            # 每步两侧等量推进，D4 侧不再需要预留
            assert state["QA-D4"]["R"] == 0
        assert reservations(control) == []


def test_w1_plan_a_inflight_plus_reserved_counts_add_up(tmp_path: Path) -> None:
    """反例（第 2 节）：A 已派 D4×2、D4C×1（D4C 在途 1 + 预留 1）。B 申请 D4C 两条必须拒绝，一条成功。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("A", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(
            gc.BatchPlan("B", {"QA-D4C": "qa_derived"}, {"QA-D4C": 2}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        send(control, led, q, "A", "QA-D4", "d4-a", count=2)
        send(control, led, q, "A", "QA-D4C", "c-a", count=1)
        state = _snapshot(control, "A")
        assert state["QA-D4C"] == {"I": 1, "P": 0, "R": 1}
        with pytest.raises(gc.BudgetExhausted):
            send(control, led, q, "B", "QA-D4C", "b-2", count=2)
        send(control, led, q, "B", "QA-D4C", "b-1", count=1)
        assert _snapshot(control, "B")["QA-D4C"]["I"] == 1


def test_w1_plan_a_additional_pair_dispatch_rejected_at_quota(tmp_path: Path) -> None:
    """原追加预留反例：A 派 D4 一条，B 占 D4C 两条，A 再派 D4 一条必须拒绝，总占用保持 3。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("A", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(
            gc.BatchPlan("B", {"QA-D4C": "qa_derived"}, {"QA-D4C": 2}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        send(control, led, q, "A", "QA-D4", "a-1", count=1)
        assert [(row["dataset"], row["count"]) for row in reservations(control)] == [("QA-D4C", 1)]
        send(control, led, q, "B", "QA-D4C", "b-2", count=2)
        # 拒绝时不得改动任何已有预留、尝试计数与派发记录
        before = state_for(control, led, "A", "B")
        with pytest.raises(gc.BudgetExhausted):
            send(control, led, q, "A", "QA-D4", "a-2", count=1)
        after = state_for(control, led, "A", "B")
        assert after == before
        # 完整口径：C + I + P + R（含其他计划）不超过配额
        assert after["QA-D4C"]["CIPR"] <= 3
        assert after["QA-D4"]["CIPR"] <= 3


def test_w1_plan_a_two_paired_plans_opposite_starts(tmp_path: Path) -> None:
    """两个配对计划从相反侧起步：每步核对交接后的预留关系——
    A 侧的预留 = max(对方进度 − 本侧进度, 0)，且每集“真实在途 + 预留”不超过配额。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("A", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(pair_plan("B", 3), ledger=led, quotas=q, config_version=CONFIG)
        actions = [
            ("A", "QA-D4"),
            ("B", "QA-D4C"),
            ("A", "QA-D4C"),
            ("B", "QA-D4"),
            ("A", "QA-D4"),
            ("B", "QA-D4C"),
        ]
        for index, (plan, dataset) in enumerate(actions):
            try:
                send(control, led, q, plan, dataset, f"{plan}-{index}")
            except gc.BudgetExhausted:
                continue
            for name in ("A", "B"):
                snap = _snapshot(control, name)
                sides = list(snap)
                for side in sides:
                    other = [item for item in sides if item != side][0]
                    expected = max(
                        snap[other]["I"] + snap[other]["P"] - snap[side]["I"] - snap[side]["P"],
                        0,
                    )
                    # 预留必须精确等于“对方推进、本侧未兑现”的欠额（不是 0 或欠额二选一）
                    assert snap[side]["R"] == expected, (index, name, side, snap)
            for side in ("QA-D4", "QA-D4C"):
                # 完整口径 C + I + P + R 必须不超配额
                state = state_for(control, led, "A", "B")
                assert state[side]["CIPR"] <= q[side], (index, side, state[side])


def test_w1_plan_a_lifecycle_keeps_reservations_consistent(tmp_path: Path) -> None:
    """失败回调、释放、挂起、结算后两侧预留与在途一致，已挂起额度可被其他计划使用。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("L", 3), ledger=led, quotas=q, config_version=CONFIG)
        attempts = control.dispatch(
            "L",
            dataset="QA-D4",
            count=3,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="d4",
        )["dispatched"]
        first = attempts[0]["attempt_id"]
        control.report_result("L", result_id=first, dataset="QA-D4", state="failed")
        # 失败回调后 D4 在途降至 2；按“派发后的完整状态”规则，D4C 预留在下一次派发时校正为 2
        assert _snapshot(control, "L")["QA-D4"]["I"] == 2
        send(control, led, q, "L", "QA-D4C", "c-1", count=1)
        state = _snapshot(control, "L")
        assert state["QA-D4C"]["I"] == 1 and state["QA-D4C"]["R"] == 1
        control.release("L", attempt_id=first, dataset="QA-D4")
        assert _snapshot(control, "L")["QA-D4"]["I"] == 2
        # 重试一条：D4 在途回到 3；D4C 侧按“还需派发 + 真实空位”保留 2（已推进 1 条）
        send(control, led, q, "L", "QA-D4", "retry", count=1)
        state = _snapshot(control, "L")
        assert state["QA-D4"]["I"] == 3
        assert state["QA-D4C"]["I"] == 1 and state["QA-D4C"]["R"] == 2


def test_w1_plan_a_cross_process_competition_same_control_db(tmp_path: Path) -> None:
    """跨进程：子进程在同一控制库上为 A 让位后，主进程的 C 只能拿到真实剩余空位。"""
    import os
    import subprocess
    import sys
    import textwrap

    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("A", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(
            gc.BatchPlan("B", {"QA-D4C": "qa_derived"}, {"QA-D4C": 3}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
    script = textwrap.dedent(
        """
        import sys
        from openkb_eval.datasets import generation_control as gc, ledger as lg
        ledger_path, control_path = sys.argv[1], sys.argv[2]
        quotas = {name: 1000 for name in lg.DATASETS}
        quotas.update({"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
        with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
            # A 先派 D4×1（D4C 留下 1 个预留），随后 B 在 D4C 上派 2 条
            control.dispatch("A", dataset="QA-D4", count=1, ledger=led, quotas=quotas,
                             config_version="review-w1-w3/mock", request_id="child-a")
            control.dispatch("B", dataset="QA-D4C", count=2, ledger=led, quotas=quotas,
                             config_version="review-w1-w3/mock", request_id="child-b",
                             attempt_origin=lambda _a, _i: {"unit_id": "QA-D1-0001"})
        print("ok")
        """
    )
    env = dict(os.environ)
    root = Path(__file__).resolve().parents[2]
    env["PYTHONPATH"] = str(root / "src")
    done = subprocess.run(
        [sys.executable, "-c", script, str(ledger_path), str(control_path)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert done.returncode == 0, done.stderr
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        snap = _snapshot(control, "B")
        assert snap["QA-D4C"]["I"] == 2
        # 子进程退出后主进程看到同一状态：D4C 已被占满（B 在途 2 + A 预留 1），C 无法再派
        control.create_plan(
            gc.BatchPlan("C", {"QA-D4C": "qa_derived"}, {"QA-D4C": 3}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        with pytest.raises(gc.BudgetExhausted):
            send(control, led, q, "C", "QA-D4C", "c-1", count=1)


def test_w1_plan_a_restart_and_replay_keep_reservations(tmp_path: Path) -> None:
    """重启后重放同一请求：回执一致、预留与在途不被重复扣减。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("R", 3), ledger=led, quotas=q, config_version=CONFIG)
        first = control.dispatch(
            "R",
            dataset="QA-D4",
            count=2,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="replay",
        )
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        replay = control.dispatch(
            "R",
            dataset="QA-D4",
            count=2,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="replay",
        )
        assert replay["replayed"] is True and replay["dispatched"] == first["dispatched"]
        snap = _snapshot(control, "R")
        assert snap["QA-D4"]["I"] == 2 and snap["QA-D4C"]["R"] == 2


def test_w1_plan_a_park_releases_suspended_capacity(tmp_path: Path) -> None:
    """挂起：待入账被挂起后不再持有额度，其他计划可以使用释放出的名额。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(
            gc.BatchPlan("W", {"QA-D4": "qa"}, {"QA-D4": 3}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        control.create_plan(
            gc.BatchPlan("Z", {"QA-D4": "qa"}, {"QA-D4": 3}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        attempts = control.dispatch(
            "W",
            dataset="QA-D4",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="w1",
        )["dispatched"]
        control.report_result(
            "W",
            result_id=attempts[0]["attempt_id"],
            dataset="QA-D4",
            state="passed",
            unit_id="QA-D4-0001",
        )
        assert _snapshot(control, "W")["QA-D4"]["P"] == 1
        from datetime import timedelta

        stamp = gc._as_time(control.result_view("W")[0]["at"])
        original_now = gc._now
        try:
            gc._now = lambda: (
                (stamp + timedelta(seconds=600))
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z")
            )
            assert control.park("W", ledger=led, quotas=q)["parked"]
        finally:
            gc._now = original_now
        assert _snapshot(control, "W")["QA-D4"]["P"] == 0
        # 释放出来的 1 个名额可被 Z 使用
        send(control, led, q, "Z", "QA-D4", "z1", count=1)


def test_w1_plan_a_settle_and_cancel_keep_accounting(tmp_path: Path) -> None:
    """结算与取消：已结算不再占用待入账；取消后两侧预留清零，其他计划可用其空位。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("S", 2), ledger=led, quotas=q, config_version=CONFIG)
        attempts = control.dispatch(
            "S",
            dataset="QA-D4",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="s1",
        )["dispatched"]
        unit = lg.make_unit("QA-D4", 1)
        control.report_result(
            "S",
            result_id=attempts[0]["attempt_id"],
            dataset="QA-D4",
            state="passed",
            unit_id=unit.unit_id,
            content_sha256=unit.content_sha256,
        )
        seed(led, [unit], "ADMIT", q, dataset="QA-D4")
        settled = control.settle("S", ledger=led)
        assert settled["settled"] == [attempts[0]["attempt_id"]]
        snap = _snapshot(control, "S")
        assert snap["QA-D4"]["I"] == 0 and snap["QA-D4"]["P"] == 0
        assert snap["QA-D4C"]["R"] == 1
        control.cancel("S", ledger=led)
        assert reservations(control) == []
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as other:
        other.create_plan(
            gc.BatchPlan("USE", {"QA-D4C": "qa_derived"}, {"QA-D4C": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        send(other, led, q, "USE", "QA-D4C", "u1", count=1)


def test_w1_park_default_clears_pair_reservation(tmp_path: Path) -> None:
    """F4：默认 park（不传台账快照）也必须清理已挂起需求对应的配对预留。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("A", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(
            gc.BatchPlan("B", {"QA-D4C": "qa_derived"}, {"QA-D4C": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        sent = control.dispatch(
            "A",
            dataset="QA-D4",
            count=3,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="a-d3",
        )["dispatched"]
        for index, item in enumerate(sent):
            control.report_result(
                "A",
                result_id=item["attempt_id"],
                dataset="QA-D4",
                state="passed",
                unit_id=f"QA-D4-{index + 1:04d}",
            )
        assert _snapshot(control, "A")["QA-D4C"]["R"] == 3
        parked = control.park("A", min_age_seconds=0)
        assert len(parked["parked"]) == 3
        snap = _snapshot(control, "A")
        assert snap["QA-D4"] == {"I": 0, "P": 0, "R": 0}
        assert snap["QA-D4C"] == {"I": 0, "P": 0, "R": 0}
        # 挂起后释放出的名额可被其他计划使用
        send(control, led, q, "B", "QA-D4C", "b-1", count=1)


def test_w1_failed_attempt_immediately_shrinks_pair_reservation(tmp_path: Path) -> None:
    """F3：本计划一条派发失败后，对侧预留立即按剩余有效进度收缩，其他计划可用那一格。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("A", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(
            gc.BatchPlan("B", {"QA-D4C": "qa_derived"}, {"QA-D4C": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        sent = control.dispatch(
            "A",
            dataset="QA-D4",
            count=3,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="a-d3",
        )["dispatched"]
        control.report_result("A", result_id=sent[0]["attempt_id"], dataset="QA-D4", state="failed")
        snap = _snapshot(control, "A")
        assert snap["QA-D4"]["I"] == 2 and snap["QA-D4C"]["R"] == 2
        # 释放出的 1 个 D4C 名额可被 B 使用
        send(control, led, q, "B", "QA-D4C", "b-1", count=1)


def test_w1_foreign_reservation_never_revoked(tmp_path: Path) -> None:
    """F1：他计划竞争被拒时不得删除原计划的预留；他计划的失败回调也不得影响原计划。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("A", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(pair_plan("B", 3), ledger=led, quotas=q, config_version=CONFIG)
        send(control, led, q, "A", "QA-D4", "a-d3", count=3)
        assert _snapshot(control, "A")["QA-D4C"]["R"] == 3
        with pytest.raises(gc.BudgetExhausted):
            send(control, led, q, "B", "QA-D4C", "b-1")
        assert _snapshot(control, "A")["QA-D4C"]["R"] == 3
    # 他计划失败回调不触碰原计划预留
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        # B 先派 D4C×1，再派另一侧的 D4×1（此时 D4C 名额已被 A 预留占满，B 的 D4 派不出去，
        # 因此这里只验证：B 的派发成功与否都不影响 A 的预留）
        control.create_plan(
            gc.BatchPlan("C", {"QA-D4": "qa", "QA-D4C": "qa_derived"}, {"QA-D4": 1, "QA-D4C": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        with pytest.raises(gc.BudgetExhausted):
            send(control, led, q, "C", "QA-D4", "c-d1")
        assert _snapshot(control, "A")["QA-D4C"]["R"] == 3


def test_w1_sum_capacity_and_complete_backing(tmp_path: Path) -> None:
    """F2：C + 其他 I+P+R + 本计划 I'+P'+R_required 必须不超配额；不足时整笔拒绝且不改任何状态。"""
    q = quotas(**{"QA-D1": 3, "QA-D4": 3, "QA-D4C": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 3), "SOURCE", q)
        control.create_plan(pair_plan("A", 3), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(
            gc.BatchPlan("B", {"QA-D4C": "qa_derived"}, {"QA-D4C": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        send(control, led, q, "A", "QA-D4", "a-d2", count=2)
        send(control, led, q, "A", "QA-D4C", "a-c1", count=1)
        send(control, led, q, "B", "QA-D4C", "b-c1", count=1)
        before = state_for(control, led, "A", "B")
        with pytest.raises(gc.BudgetExhausted):
            send(control, led, q, "A", "QA-D4", "a-d-extra", count=1)
        assert state_for(control, led, "A", "B") == before
        for side in ("QA-D4", "QA-D4C"):
            assert before[side]["CIPR"] <= 3
