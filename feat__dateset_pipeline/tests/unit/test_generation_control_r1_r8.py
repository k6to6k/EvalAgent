"""任务 02 v2 复核 R1～R8 回归（逐条对应复核报告的构造）。

全部为模拟数据：台账 ``mode="mock"``，控制库与台账都在 tmp_path 内。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets import generation_control as gc
from openkb_eval.datasets import generation_control_cli as cli
from openkb_eval.datasets import ledger as lg

CONFIG = "review-r1-r8/mock"


def quotas(**overrides: int) -> dict[str, int]:
    base = {name: 1000 for name in lg.DATASETS}
    base.update(overrides)
    return base


def seed(
    led: lg.Ledger,
    dataset: str,
    units: list[lg.UnitEntry],
    bid: str,
    q: dict[str, int],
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


# ---------------------------------------------------------------- R1：配对两侧都是真实派发
def test_r1_paired_sides_are_real_dispatches(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 5, "QA-D4": 1, "QA-D4C": 1})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, "QA-D1", lg.seed_units("QA-D1", 1, 2), "SEED", q)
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
        control.dispatch(
            "PAIR",
            dataset="QA-D4",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="pair-a",
        )
        # 另一侧没有预占 inflight，而是可以被真实派发
        budgets = control.plan_view("PAIR")["budgets"]
        assert budgets["QA-D4"]["inflight"] == 1 and budgets["QA-D4C"]["inflight"] == 0
        sent = control.dispatch(
            "PAIR",
            dataset="QA-D4C",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="pair-b",
            attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
        )
        assert control.plan_view("PAIR")["budgets"]["QA-D4C"]["inflight"] == 1
        # 另一计划看得到本计划的真实占用（配额 1 已满）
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
        with pytest.raises(gc.BudgetExhausted):
            control.dispatch(
                "OTHER",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                request_id="other-1",
                attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
            )
        # 回调 → 待入账；释放另一侧 → 在途归还
        control.report_result(
            "PAIR",
            result_id=sent["dispatched"][0]["attempt_id"],
            dataset="QA-D4C",
            state="passed",
            unit_id="QA-D4C-0001",
            content_sha256="a" * 64,
        )
        assert control.plan_view("PAIR")["budgets"]["QA-D4C"]["reserved_delivery"] == 1
        assert control.release("PAIR", attempt_id="PAIR#QA-D4#1", dataset="QA-D4")["released"]


def test_r1_paired_side_blocked_when_other_side_unavailable(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 5, "QA-D4": 1, "QA-D4C": 2})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, "QA-D1", lg.seed_units("QA-D1", 1, 2), "SEED", q)
        seed(led, "QA-D4", lg.seed_units("QA-D4", 1, 1), "D4FULL", q)
        review = control.create_plan(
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
        assert review["paired"][0]["executable"] is False
        with pytest.raises(gc.BudgetExhausted):
            control.dispatch(
                "PAIR",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                request_id="pair-1",
                attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
            )
        assert control.dispatches("PAIR") == []


# ---------------------------------------------------------------- R2：来源规则按目标执行
@pytest.mark.parametrize("kind", ["qa", "qa_derived"])
def test_r2_d4c_requires_d1_source_for_any_class(tmp_path: Path, kind: str) -> None:
    q = quotas(**{"QA-D1": 5, "QA-D4C": 2})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        plan = gc.BatchPlan(
            plan_id="BYPASS", targets={"QA-D4C": kind}, delivery_targets={"QA-D4C": 1}
        )
        review = control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
        assert review["targets"]["QA-D4C"]["executable"] is False  # 没有 D1 来源
        with pytest.raises(gc.InvalidInput):
            control.dispatch(
                "BYPASS",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                request_id="bypass-1",
            )
        with pytest.raises(gc.InvalidInput):
            control.dispatch(
                "BYPASS",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                request_id="bypass-2",
                attempt_origin=lambda a, i: {"unit_id": "QA-D1-9999"},
            )
        assert control.dispatches("BYPASS") == []
        seed(led, "QA-D1", lg.seed_units("QA-D1", 1, 1), "D1", q)
        # 台账变化后旧计划需重新核算（与 F3 同一规则）
        control.create_plan(
            gc.BatchPlan(
                plan_id="BYPASS-2", targets={"QA-D4C": kind}, delivery_targets={"QA-D4C": 1}
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        sent = control.dispatch(
            "BYPASS-2",
            dataset="QA-D4C",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="bypass-3",
            attempt_origin=lambda a, i: {"unit_id": "QA-D1-0001"},
        )
        assert sent["dispatched"][0]["origin"]["unit_id"] == "QA-D1-0001"


# ---------------------------------------------------------------- R3：结算绑定接收事实
def test_r3_one_admitted_unit_settles_only_once(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 10})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        control.create_plan(
            gc.BatchPlan(plan_id="DUP", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": 2}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        items = control.dispatch(
            "DUP",
            dataset="QA-D1",
            count=2,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="dup-1",
        )["dispatched"]
        admitted = lg.make_unit("QA-D1", 1)
        for item in items:
            control.report_result(
                "DUP",
                result_id=item["attempt_id"],
                dataset="QA-D1",
                state="passed",
                unit_id=admitted.unit_id,
                content_sha256=admitted.content_sha256,
            )
        seed(led, "QA-D1", [admitted], "ONE", q)
        result = control.settle("DUP", ledger=led)
        assert len(result["settled"]) == 1 and len(result["uncredited"]) == 1
        assert control.verify_units("DUP", dataset="QA-D1", ledger=led)["settled_results"] == 1


def test_r3_preexisting_or_other_content_not_credited(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 10})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        old = lg.make_unit("QA-D1", 1, content="old never generated by this plan")
        seed(led, "QA-D1", [old], "OLD", q)
        control.create_plan(
            gc.BatchPlan(plan_id="OLD-ID", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        attempt = control.dispatch(
            "OLD-ID",
            dataset="QA-D1",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="old-1",
        )["dispatched"][0]["attempt_id"]
        control.report_result(
            "OLD-ID",
            result_id=attempt,
            dataset="QA-D1",
            state="passed",
            unit_id=old.unit_id,
            content_sha256=old.content_sha256,
        )
        # 计划创建前就存在的单元不能冒充本次交付
        assert control.settle("OLD-ID", ledger=led)["settled"] == []
        # 同号不同内容的接收也不能冒充
        control.create_plan(
            gc.BatchPlan(plan_id="C2", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        candidate = lg.make_unit("QA-D1", 2, content="candidate X")
        a2 = control.dispatch(
            "C2",
            dataset="QA-D1",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="c2-1",
        )["dispatched"][0]["attempt_id"]
        control.report_result(
            "C2",
            result_id=a2,
            dataset="QA-D1",
            state="passed",
            unit_id=candidate.unit_id,
            content_sha256=candidate.content_sha256,
        )
        seed(
            led,
            "QA-D1",
            [lg.make_unit("QA-D1", 2, content="different artifact Y")],
            "Y",
            q,
            version="1.1.0",
            previous_version="1.0.0",
            change_kind="expand",
        )
        assert control.settle("C2", ledger=led)["settled"] == []


# ---------------------------------------------------------------- R4：入账后被退役仍可结算
def test_r4_retired_after_admission_still_settles(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 5})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, "QA-D1", lg.seed_units("QA-D1", 1, 1), "SEED", q)
        control.create_plan(
            gc.BatchPlan(plan_id="HIST", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        attempt = control.dispatch(
            "HIST",
            dataset="QA-D1",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="hist-1",
        )["dispatched"][0]["attempt_id"]
        admitted = lg.make_unit("QA-D1", 2, content="admitted content")
        control.report_result(
            "HIST",
            result_id=attempt,
            dataset="QA-D1",
            state="passed",
            unit_id=admitted.unit_id,
            content_sha256=admitted.content_sha256,
        )
        seed(
            led,
            "QA-D1",
            [admitted],
            "ADMIT",
            q,
            version="1.1.0",
            previous_version="1.0.0",
            change_kind="expand",
        )
        seed(
            led,
            "QA-D1",
            [lg.make_unit("QA-D1", 3, content="replacement")],
            "SWAP",
            q,
            version="1.1.1",
            previous_version="1.1.0",
            change_kind="equivalent_replacement",
            retire_unit_ids=("QA-D1-0002",),
        )
        assert led.retired_units("QA-D1")[0]["unit_id"] == "QA-D1-0002"
        assert control.settle("HIST", ledger=led)["settled"] == [attempt]
        assert control.plan_view("HIST")["budgets"]["QA-D1"]["reserved_delivery"] == 0
        assert led.effective_counts()["QA-D1"] == 2


# ---------------------------------------------------------------- R5：release 只动真实在途
def test_r5_release_settled_attempt_does_not_touch_other_inflight(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 5})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, "QA-D1", lg.seed_units("QA-D1", 1, 1), "SEED", q)
        control.create_plan(
            gc.BatchPlan(plan_id="R5", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": 2}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        attempts = [
            item["attempt_id"]
            for item in control.dispatch(
                "R5",
                dataset="QA-D1",
                count=2,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                request_id="r5-1",
            )["dispatched"]
        ]
        admitted = lg.make_unit("QA-D1", 2)
        control.report_result(
            "R5",
            result_id=attempts[0],
            dataset="QA-D1",
            state="passed",
            unit_id=admitted.unit_id,
            content_sha256=admitted.content_sha256,
        )
        seed(
            led,
            "QA-D1",
            [admitted],
            "ADMIT",
            q,
            version="1.1.0",
            previous_version="1.0.0",
            change_kind="expand",
        )
        assert control.settle("R5", ledger=led)["settled"] == [attempts[0]]
        # 已结算尝试不能释放（R5），也不会把另一条在途减掉
        with pytest.raises(gc.InvalidInput, match="已结算"):
            control.release("R5", attempt_id=attempts[0], dataset="QA-D1")
        assert control.plan_view("R5")["budgets"]["QA-D1"]["inflight"] == 1
        cancelled = control.cancel("R5", ledger=led)
        assert cancelled["released"] == {"QA-D1": 1}


# ---------------------------------------------------------------- R6：回执结构与请求身份
def test_r6_receipt_shape_and_request_identity(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 5, "QA-D4C": 2})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    origin = {"unit_id": "QA-D1-0001"}
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, "QA-D1", lg.seed_units("QA-D1", 1, 2), "D1", q)
        control.create_plan(
            gc.BatchPlan(
                plan_id="R6", targets={"QA-D4C": "qa_derived"}, delivery_targets={"QA-D4C": 2}
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        first = control.dispatch(
            "R6",
            dataset="QA-D4C",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="stable",
            attempt_origin=lambda a, i: origin,
        )
        # 同 request_id 改来源 = 不同请求
        with pytest.raises(gc.IdempotencyConflict):
            control.dispatch(
                "R6",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                request_id="stable",
                attempt_origin=lambda a, i: {"unit_id": "QA-D1-0002"},
            )
        # 同 request_id 改数量同样冲突
        with pytest.raises(gc.IdempotencyConflict):
            control.dispatch(
                "R6",
                dataset="QA-D4C",
                count=2,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                request_id="stable",
                attempt_origin=lambda a, i: origin,
            )
    # 重开库重放：回执结构与首次完全一致（origin 仍是对象、含 pair_group）
    with lg.Ledger(ledger_path) as led2, gc.GenerationControl(control_path) as control2:
        replay = control2.dispatch(
            "R6",
            dataset="QA-D4C",
            count=1,
            ledger=led2,
            quotas=q,
            config_version=CONFIG,
            request_id="stable",
            attempt_origin=lambda a, i: origin,
        )
        assert replay["replayed"] is True
        assert replay["dispatched"] == first["dispatched"]
        assert isinstance(replay["dispatched"][0]["origin"], dict)
        assert "pair_group" in replay["dispatched"][0]


# ---------------------------------------------------------------- R7：替换槽与计划状态
def test_r7_failed_swap_can_retry_and_valid_plan_executable(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, "QA-D1", lg.seed_units("QA-D1", 1, 3), "SEED", q)
        review = control.create_plan(
            gc.BatchPlan(
                plan_id="SWAP",
                targets={"QA-D1": "private_swap"},
                delivery_targets={"QA-D1": 1},
                candidate_budget={"QA-D1": 3},
                retire_unit_ids={"QA-D1": ("QA-D1-0001",)},
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        assert review["targets"]["QA-D1"]["executable"] is True  # R7：有效替换不再误报
        first = control.dispatch(
            "SWAP",
            dataset="QA-D1",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="swap-1",
        )["dispatched"][0]["attempt_id"]
        control.report_result("SWAP", result_id=first, dataset="QA-D1", state="failed")
        retry = control.dispatch(
            "SWAP",
            dataset="QA-D1",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="swap-2",
        )
        assert retry["dispatched"][0]["retire_unit_id"] == "QA-D1-0001"
        assert control.plan_view("SWAP")["budgets"]["QA-D1"]["remaining_attempts"] == 1


# ---------------------------------------------------------------- R8：CLI 非法输入
def test_r8_cli_rejects_bad_cap_and_origin(tmp_path: Path) -> None:
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    lg.Ledger(ledger_path).close()
    (tmp_path / "q.json").write_text(
        json.dumps({"datasets": {"QA-D1": {"units": 10}}}), encoding="utf-8"
    )
    base = [
        "--ledger",
        str(ledger_path),
        "--control",
        str(control_path),
        "--quotas",
        str(tmp_path / "q.json"),
    ]
    cases = {
        "zero_cap": {
            "plan_id": "z",
            "targets": {"QA-D1": "qa"},
            "delivery_targets": {"QA-D1": 1},
            "candidate_cap": 0,
        },
        "bad_origin": {
            "plan_id": "o",
            "targets": {"QA-D1": "qa"},
            "delivery_targets": {"QA-D1": 1},
            "origin": ["QA-D1"],
        },
        "bad_paired": {
            "plan_id": "p",
            "targets": {"QA-D1": "qa", "QA-D3": "qa"},
            "delivery_targets": {"QA-D1": 1, "QA-D3": 1},
            "paired": [["QA-D1", 3]],
        },
    }
    for name, payload in cases.items():
        plan_file = tmp_path / f"{name}.json"
        plan_file.write_text(json.dumps(payload), encoding="utf-8")
        assert cli.main(["plan", *base, "--plan", str(plan_file)]) == 2, name


# ---------------------------------------------------------------- 等待窗口后挂起
def test_park_releases_unconfirmed_pending(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 3})
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        control.create_plan(
            gc.BatchPlan(plan_id="PARK", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        attempt = control.dispatch(
            "PARK",
            dataset="QA-D1",
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="park-1",
        )["dispatched"][0]["attempt_id"]
        control.report_result(
            "PARK",
            result_id=attempt,
            dataset="QA-D1",
            state="passed",
            unit_id="QA-D1-0001",
            content_sha256="b" * 64,
        )
        # 没有接收事实：等待窗口内保持待入账；窗口过后由 park 挂起并释放预算
        assert control.settle("PARK", ledger=led)["settled"] == []
        assert control.park("PARK", min_age_seconds=3600)["parked"] == []
        assert control.park("PARK", min_age_seconds=0)["parked"] == [attempt]
        assert control.plan_view("PARK")["budgets"]["QA-D1"]["reserved_delivery"] == 0
