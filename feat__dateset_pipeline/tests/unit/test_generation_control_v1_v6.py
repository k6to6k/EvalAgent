"""任务 02 v3 复核 V1～V6 回归（逐条对应 v3 复核报告的构造）。

全部为模拟数据：台账 ``mode="mock"``，控制库与台账都在 tmp_path 内。
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from openkb_eval.datasets import generation_control as gc
from openkb_eval.datasets import ledger as lg

CONFIG = "review-v1-v6/mock"
DS = "QA-D1"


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
    dataset: str = DS,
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


def plan(plan_id: str = "P", target: int = 1, **kwargs: object) -> gc.BatchPlan:
    return gc.BatchPlan(
        plan_id=plan_id,
        targets={DS: "qa"},
        delivery_targets={DS: target},
        **kwargs,  # type: ignore[arg-type]
    )


def send(
    control: gc.GenerationControl,
    led: lg.Ledger,
    q: dict[str, int],
    plan_id: str = "P",
    count: int = 1,
    request_id: str = "r1",
    **kwargs: object,
) -> list[dict]:
    return control.dispatch(
        plan_id,
        dataset=DS,
        count=count,
        ledger=led,
        quotas=q,
        config_version=CONFIG,
        request_id=request_id,
        **kwargs,  # type: ignore[arg-type]
    )["dispatched"]


def passed(
    control: gc.GenerationControl,
    attempt: str,
    unit: lg.UnitEntry,
    *,
    include_hash: bool = True,
    plan_id: str = "P",
) -> dict:
    kwargs = {"content_sha256": unit.content_sha256} if include_hash else {}
    return control.report_result(
        plan_id, result_id=attempt, dataset=DS, state="passed", unit_id=unit.unit_id, **kwargs
    )


# ---------------------------------------------------------------- V1：版本快照继承项不算新接收
def test_v1_inherited_old_unit_is_not_credited(tmp_path: Path) -> None:
    q = quotas()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        old = lg.make_unit(DS, 1, content="admitted before plan")
        seed(led, [old], "OLD", q)
        control.create_plan(plan(plan_id="INHERITED"), ledger=led, quotas=q, config_version=CONFIG)
        attempt = send(control, led, q, "INHERITED")[0]["attempt_id"]
        passed(control, attempt, old, plan_id="INHERITED")
        # 计划后只扩容新题 2，旧题 1 通过快照继承进入 1.1.0，但不是本次新接收
        seed(
            led,
            [lg.make_unit(DS, 2)],
            "EXPAND",
            q,
            version="1.1.0",
            previous_version="1.0.0",
            change_kind="expand",
        )
        assert control.settle("INHERITED", ledger=led)["settled"] == []
        assert control.verify_units("INHERITED", dataset=DS, ledger=led)["settleable"] == []


def test_v1_legitimate_revision_of_old_id_is_credited(tmp_path: Path) -> None:
    q = quotas()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, [lg.make_unit(DS, 1, content="old")], "OLD", q)
        control.create_plan(plan(plan_id="REV"), ledger=led, quotas=q, config_version=CONFIG)
        attempt = send(control, led, q, "REV")[0]["attempt_id"]
        revised = lg.make_unit(DS, 1, content="new legitimate revision")
        passed(control, attempt, revised, plan_id="REV")
        seed(
            led,
            [revised],
            "REVISED",
            q,
            version="2.0.0",
            previous_version="1.0.0",
            change_kind="gold_revision",
            retire_unit_ids=(revised.unit_id,),
        )
        result = control.settle("REV", ledger=led)
        assert result["settled"] == [attempt]
        assert result["details"][0]["batch_id"] == "REVISED"


def test_v1_legacy_second_precision_timestamp_compares_chronologically(tmp_path: Path) -> None:
    """旧秒级时间串按解析后时间比较，不靠 ISO 字符串（…41Z 实际早于 …41.7Z）。"""
    import sqlite3

    q = quotas()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        unit = lg.make_unit(DS, 1)
        seed(led, [unit], "OLD", q)
        control.create_plan(plan(plan_id="LEGACY"), ledger=led, quotas=q, config_version=CONFIG)
        attempt = send(control, led, q, "LEGACY")[0]["attempt_id"]
        passed(control, attempt, unit, plan_id="LEGACY")
        baseline_at = control.plan_view("LEGACY")["baseline_at"]
        legacy = str(baseline_at).split(".")[0] + "Z"
        with sqlite3.connect(led.path) as conn:
            conn.execute(
                "UPDATE versions SET created_at=? WHERE dataset=? AND version='1.0.0'", (legacy, DS)
            )
        # 旧秒级时间早于计划创建；字符串比较却会认为更晚
        assert legacy > str(baseline_at)
        assert control.settle("LEGACY", ledger=led)["settled"] == []


# ---------------------------------------------------------------- V2：接收身份统一，跨计划只结算一次
def test_v2_two_optional_results_credit_one_receipt_once(tmp_path: Path) -> None:
    q = quotas()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        control.create_plan(
            plan(plan_id="OPT", target=2), ledger=led, quotas=q, config_version=CONFIG
        )
        unit = lg.make_unit(DS, 1)
        for item in send(control, led, q, "OPT", count=2):
            passed(control, item["attempt_id"], unit, include_hash=False, plan_id="OPT")
        seed(led, [unit], "ONE", q)
        result = control.settle("OPT", ledger=led)
        assert len(result["settled"]) == 1 and len(result["uncredited"]) == 1


def test_v2_cross_plan_optional_then_explicit_credit_once(tmp_path: Path) -> None:
    q = quotas()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        control.create_plan(plan(plan_id="A"), ledger=led, quotas=q, config_version=CONFIG)
        control.create_plan(plan(plan_id="B"), ledger=led, quotas=q, config_version=CONFIG)
        unit = lg.make_unit(DS, 1)
        a = send(control, led, q, "A", request_id="a1")[0]["attempt_id"]
        b = send(control, led, q, "B", request_id="b1")[0]["attempt_id"]
        passed(control, a, unit, include_hash=False, plan_id="A")
        passed(control, b, unit, include_hash=True, plan_id="B")
        seed(led, [unit], "ONE", q)
        first = control.settle("A", ledger=led)
        second = control.settle("B", ledger=led)
        assert first["settled"] == [a]
        assert second["settled"] == [] and second["uncredited"] == [b]


# ---------------------------------------------------------------- V3：park 后旧结果不能再释放
def test_v3_parked_result_release_does_not_overdispatch(tmp_path: Path) -> None:
    q = quotas(**{DS: 1})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        control.create_plan(
            plan(plan_id="PARK", candidate_budget={DS: 3}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        first = send(control, led, q, "PARK", request_id="p1")[0]["attempt_id"]
        passed(control, first, lg.make_unit(DS, 1), plan_id="PARK")
        stamp = gc._as_time(control.result_view("PARK")[0]["at"])
        original_now = gc._now
        try:
            gc._now = lambda: (
                (stamp + timedelta(seconds=600))
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z")
            )
            assert control.park("PARK")["parked"] == [first]
        finally:
            gc._now = original_now
        retry = send(control, led, q, "PARK", request_id="p2")[0]["attempt_id"]
        with pytest.raises(gc.InvalidInput, match="挂起"):
            control.release("PARK", attempt_id=first, dataset=DS)
        budget = control.plan_view("PARK")["budgets"][DS]
        assert budget["inflight"] == 1
        assert retry.endswith("#2")
        with pytest.raises(gc.BudgetExhausted):
            send(control, led, q, "PARK", request_id="p3")


# ---------------------------------------------------------------- V4：通过待入账的替换仍占槽与交付目标
def test_v4_passed_replacement_keeps_slot_and_delivery(tmp_path: Path) -> None:
    q = quotas(**{DS: 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units(DS, 1, 3), "SEED", q)
        control.create_plan(
            gc.BatchPlan(
                plan_id="SWAP",
                targets={DS: "private_swap"},
                delivery_targets={DS: 1},
                candidate_budget={DS: 3},
                retire_unit_ids={DS: (f"{DS}-0001",)},
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        first = send(control, led, q, "SWAP", request_id="s1")[0]["attempt_id"]
        control.report_result("SWAP", result_id=first, dataset=DS, state="failed")
        retry = send(control, led, q, "SWAP", request_id="s2")[0]
        assert retry["retire_unit_id"] == f"{DS}-0001"
        replacement = lg.make_unit(DS, 4, content="passed replacement")
        passed(control, retry["attempt_id"], replacement, plan_id="SWAP")
        with pytest.raises(gc.BudgetExhausted):
            send(control, led, q, "SWAP", request_id="s3")
        budget = control.plan_view("SWAP")["budgets"][DS]
        assert budget["reserved_delivery"] + budget["inflight"] == budget["delivery"] == 1


# ---------------------------------------------------------------- V5：配对另一侧额度跨计划受保护
def test_v5_pair_reservation_blocks_other_plan(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 2, "QA-D4": 1, "QA-D4C": 1})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 2), "D1", q, dataset="QA-D1")
        control.create_plan(
            gc.BatchPlan(
                plan_id="PAIR",
                targets={"QA-D4": "qa", "QA-D4C": "qa_derived"},
                delivery_targets={"QA-D4": 1, "QA-D4C": 1},
                origin={"QA-D4C": "QA-D1"},
                paired=(("QA-D4", "QA-D4C"),),
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        control.create_plan(
            gc.BatchPlan(
                plan_id="OTHER",
                targets={"QA-D4C": "qa_derived"},
                delivery_targets={"QA-D4C": 1},
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        control.dispatch(
            "PAIR",
            dataset="QA-D4",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="pair-a",
        )
    # 另一个进程在两次派发之间抢额度：必须被配对预留拦住
    with (
        lg.Ledger(ledger_path) as led,
        gc.GenerationControl(control_path) as reader,
        pytest.raises(gc.BudgetExhausted),
    ):
        reader.dispatch(
            "OTHER",
            dataset="QA-D4C",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="other-1",
            attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
        )
    # 配对第二侧仍可正常完成整对
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        control.dispatch(
            "PAIR",
            dataset="QA-D4C",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="pair-b",
            attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
        )
        assert len([row for row in control.dispatches("PAIR")]) == 2


# ---------------------------------------------------------------- V6：回执结构与请求内顺序无损
def test_v6_pair_replay_keeps_pair_group_and_order(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 2, "QA-D4": 1, "QA-D4C": 1})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, lg.seed_units("QA-D1", 1, 2), "D1", q, dataset="QA-D1")
        control.create_plan(
            gc.BatchPlan(
                plan_id="PAIR",
                targets={"QA-D4": "qa", "QA-D4C": "qa_derived"},
                delivery_targets={"QA-D4": 1, "QA-D4C": 1},
                paired=(("QA-D4", "QA-D4C"),),
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        first = control.dispatch(
            "PAIR",
            dataset="QA-D4C",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="C",
            attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
        )
        control.dispatch(
            "PAIR",
            dataset="QA-D4",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="D4",
        )
        assert first["dispatched"][0]["pair_group"] == ["QA-D4", "QA-D4C"]
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        replay = control.dispatch(
            "PAIR",
            dataset="QA-D4C",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="C",
            attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
        )
        assert replay["replayed"] is True
        assert replay["dispatched"] == first["dispatched"]
        assert replay["dispatched"][0]["pair_group"] == ["QA-D4", "QA-D4C"]


def test_v6_double_digit_request_order_preserved(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 2, "QA-D4C": 2})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, lg.seed_units("QA-D1", 1, 2), "D1", q, dataset="QA-D1")
        control.create_plan(
            gc.BatchPlan(
                plan_id="SEQ",
                targets={"QA-D4C": "qa_derived"},
                delivery_targets={"QA-D4C": 2},
                candidate_cap=5,
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        for index in range(8):
            sent = control.dispatch(
                "SEQ",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                request_id=f"retry-{index}",
                attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
            )
            control.release("SEQ", attempt_id=sent["dispatched"][0]["attempt_id"], dataset="QA-D4C")
        first = control.dispatch(
            "SEQ",
            dataset="QA-D4C",
            count=2,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="batch-9-10",
            attempt_origin=lambda a, i: {"unit_id": f"QA-D1-{i + 1:04d}"},
        )
        assert [x["attempt_id"] for x in first["dispatched"]] == [
            "SEQ#QA-D4C#9",
            "SEQ#QA-D4C#10",
        ]
        replay = control.dispatch(
            "SEQ",
            dataset="QA-D4C",
            count=2,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="batch-9-10",
            attempt_origin=lambda a, i: {"unit_id": f"QA-D1-{i + 1:04d}"},
        )
        assert replay["replayed"] is True
        assert replay["dispatched"] == first["dispatched"]
