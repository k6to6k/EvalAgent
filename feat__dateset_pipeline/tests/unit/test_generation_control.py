"""满额后的产出控制（任务 02）八组验收用例 + 重试/重启/取消/迟到回调回归。

全部为**模拟**数据：台账 ``mode="mock"``，审核证据 ``lg.mock_review``；
例子里的台账单元由 ``lg.make_unit`` 构造，可直接改样例数字后观察控制结果。
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing as mp
import uuid
from pathlib import Path

import pytest

from openkb_eval.datasets import generation_control as gc
from openkb_eval.datasets import ledger as lg

ROOT = Path(__file__).resolve().parents[2]
CONFIG = "quotas 1.5.1 / mock"


def _unit_sha(unit_id: str) -> str:
    """候选内容指纹：模拟生成器返回与题号一致的指纹。"""
    return hashlib.sha256(f"candidate:{unit_id}".encode()).hexdigest()


def quotas(**overrides: int) -> dict[str, int]:
    base = {name: 1000 for name in lg.DATASETS}
    base.update(overrides)
    return base


def make_ledger(
    tmp_path: Path, dataset: str, version: str, units: list[lg.UnitEntry], bid: str
) -> lg.Ledger:
    led = lg.Ledger(tmp_path / "ledger.sqlite")
    led.submit(
        lg.BatchRecord(
            batch_id=bid,
            state="released",
            dataset=dataset,
            version=version,
            units=tuple(units),
            review=lg.mock_review(bid),
        ),
        quotas=quotas(),
        mode="mock",
    )
    return led


def new_control(tmp_path: Path) -> gc.GenerationControl:
    return gc.GenerationControl(tmp_path / "control.sqlite")


def send(
    control: gc.GenerationControl,
    plan_id: str,
    *,
    dataset: str,
    count: int,
    ledger: lg.Ledger,
    quotas: dict[str, int],
    config_version: str = CONFIG,
    request_id: str | None = None,
    attempt_origin=None,
):
    """派发辅助：默认按“计划-数据集-调用次数”生成 request_id（真实调用方由调用方给）。"""
    return control.dispatch(
        plan_id,
        dataset=dataset,
        count=count,
        ledger=ledger,
        quotas=quotas,
        config_version=config_version,
        request_id=request_id or f"req-{plan_id}-{dataset}-{uuid.uuid4().hex[:8]}",
        attempt_origin=attempt_origin,
    )


# ---------------------------------------------------------------- 用例 1：满额但来源可复用
def test_case01_full_dataset_still_feeds_derived_target(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 3, "QA-D4C": 2})
    with make_ledger(tmp_path, "QA-D1", "1.0.0", lg.seed_units("QA-D1", 1, 3), "B-D1") as led:
        before_units = [row["unit_id"] for row in led.effective_units("QA-D1")]
        with new_control(tmp_path) as control:
            plan = gc.BatchPlan(
                plan_id="P1",
                targets={"QA-D1": "qa", "QA-D4C": "qa_derived"},
                delivery_targets={"QA-D1": 2, "QA-D4C": 2},
                origin={"QA-D4C": "QA-D1"},
            )
            review = control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
            assert review["targets"]["QA-D1"]["available"] == 0
            # 满额的 D1 不再派发正常新增
            with pytest.raises(gc.BudgetExhausted, match="余额不足"):
                send(
                    control,
                    "P1",
                    dataset="QA-D1",
                    count=1,
                    ledger=led,
                    quotas=q,
                    config_version=CONFIG,
                )
            # 含 D1 资格的来源仍可供 D4C 使用，来源题引用保留
            dispatched = send(
                control,
                "P1",
                dataset="QA-D4C",
                count=2,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                attempt_origin=lambda attempt, index: {"unit_id": f"QA-D1-{index + 1:04d}"},
            )
            assert [d["origin"]["unit_id"] for d in dispatched["dispatched"]] == [
                "QA-D1-0001",
                "QA-D1-0002",
            ]
            assert [row["unit_id"] for row in led.effective_units("QA-D1")] == before_units
            assert (
                control.budget_snapshot("P1", ledger=led, quotas=q, config_version=CONFIG)[
                    "datasets"
                ]["QA-D1"]["remaining_delivery"]
                == 0
            )


# ---------------------------------------------------------------- 用例 2：候选不冒充交付
def test_case02_candidates_are_not_deliveries(tmp_path: Path) -> None:
    q = quotas(**{"QA-D3": 10})
    ledger = lg.Ledger(tmp_path / "ledger.sqlite")  # 首版之前没有版本，台账为空
    with ledger as led, new_control(tmp_path) as control:
        # 尝试预算 6、交付目标 2：在途占用不得把交付目标放大；失败不返还尝试次数（F1）
        plan = gc.BatchPlan(
            plan_id="P2",
            targets={"QA-D3": "qa"},
            delivery_targets={"QA-D3": 2},
            candidate_budget={"QA-D3": 6},
        )
        control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
        first = send(
            control, "P2", dataset="QA-D3", count=2, ledger=led, quotas=q, config_version=CONFIG
        )
        assert [item["attempt_id"] for item in first["dispatched"]] == ["P2#QA-D3#1", "P2#QA-D3#2"]
        with pytest.raises(gc.BudgetExhausted, match="剩余交付目标"):
            send(
                control, "P2", dataset="QA-D3", count=1, ledger=led, quotas=q, config_version=CONFIG
            )
        # 控制层不改台账：入账仍由任务 01 完成
        assert led.effective_counts()["QA-D3"] == 0
        for attempt in ("P2#QA-D3#1", "P2#QA-D3#2"):
            control.report_result("P2", result_id=attempt, dataset="QA-D3", state="rejected")
            # 失败/拒绝是终态，释放该尝试的在途占用（R5：只按真实尝试释放）
            control.release("P2", attempt_id=attempt, dataset="QA-D3", reason="rejected")
        view = control.plan_view("P2")
        assert view["budgets"]["QA-D3"]["inflight"] == 0
        assert view["budgets"]["QA-D3"]["reserved_delivery"] == 0
        assert view["budgets"]["QA-D3"]["attempts"] == 2
        assert view["budgets"]["QA-D3"]["remaining_attempts"] == 4
        # 2 个候选通过 → 转为待入账交付；此时交付目标用满
        second = send(
            control, "P2", dataset="QA-D3", count=2, ledger=led, quotas=q, config_version=CONFIG
        )
        for idx, item in enumerate(second["dispatched"], start=1):
            control.report_result(
                "P2",
                result_id=item["attempt_id"],
                dataset="QA-D3",
                state="passed",
                unit_id=f"QA-D3-{idx:04d}",
                content_sha256=lg.make_unit("QA-D3", idx).content_sha256,
            )
        view = control.plan_view("P2")
        assert view["budgets"]["QA-D3"]["reserved_delivery"] == 2
        assert view["budgets"]["QA-D3"]["inflight"] == 0
        assert view["budgets"]["QA-D3"]["attempts"] == 4
        snapshot = control.budget_snapshot("P2", ledger=led, quotas=q, config_version=CONFIG)
        assert snapshot["datasets"]["QA-D3"]["remaining_delivery"] == 0
        assert snapshot["datasets"]["QA-D3"]["remaining_candidates"] == 2
        # 候选耗尽但交付目标未满足时的缺口报告（尝试预算 2、只通过 1 个）
        short = gc.BatchPlan(
            plan_id="P2s",
            targets={"QA-D3": "qa"},
            delivery_targets={"QA-D3": 4},
            candidate_budget={"QA-D3": 2},
        )
        control.create_plan(short, ledger=led, quotas=q, config_version=CONFIG)
        send(control, "P2s", dataset="QA-D3", count=2, ledger=led, quotas=q, config_version=CONFIG)
        control.report_result(
            "P2s",
            result_id="P2s#QA-D3#1",
            dataset="QA-D3",
            state="passed",
            unit_id="QA-D3-0005",
            content_sha256=lg.make_unit("QA-D3", 5).content_sha256,
        )
        control.report_result("P2s", result_id="P2s#QA-D3#2", dataset="QA-D3", state="rejected")
        gap = control.budget_snapshot("P2s", ledger=led, quotas=q, config_version=CONFIG)
        assert gap["datasets"]["QA-D3"]["remaining_candidates"] == 0
        assert gap["datasets"]["QA-D3"]["remaining_delivery"] > 0  # 缺口不自动补派
        with pytest.raises(gc.BudgetExhausted, match="尝试预算"):
            send(
                control,
                "P2s",
                dataset="QA-D3",
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
            )
        # 任务 01 入账 2 题后，settle 把待入账转成已结算，额度归还
        led.submit(
            lg.BatchRecord(
                batch_id="B-S3",
                state="released",
                dataset="QA-D3",
                version="1.0.0",
                units=tuple(lg.seed_units("QA-D3", 1, 2)),
                review=lg.mock_review("B-S3"),
            ),
            quotas=q,
            mode="mock",
        )
        check = control.verify_units("P2", dataset="QA-D3", ledger=led)
        assert check["settled_results"] == 0 and len(check["settleable"]) == 2
        # P2s 只上报了 QA-D3-0005，台账没有接收它：结算时标为 uncredited，不占预算
        control.settle("P2s", ledger=led)  # P2s 的 QA-D3-0005 未被接收：同样标为 uncredited
        result = control.settle("P2", ledger=led)
        assert len(result["settled"]) == 2 and result["uncredited"] == []
        assert control.plan_view("P2")["budgets"]["QA-D3"]["reserved_delivery"] == 0
        assert control.verify_units("P2", dataset="QA-D3", ledger=led)["settled_results"] == 2


# ---------------------------------------------------------------- 用例 3：旧计划失效
def test_case03_stale_plan_rejected(tmp_path: Path) -> None:
    q = quotas(**{"QA-D5": 10})
    with (
        make_ledger(tmp_path, "QA-D5", "1.0.0", lg.seed_units("QA-D5", 1, 2), "B-1") as led,
        new_control(tmp_path) as control,
    ):
        plan = gc.BatchPlan(plan_id="P3", targets={"QA-D5": "qa"}, delivery_targets={"QA-D5": 3})
        control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
        # 计划创建后，其他合法入账改变了台账 → 旧计划拒绝
        led.submit(
            lg.BatchRecord(
                batch_id="B-other",
                state="released",
                dataset="QA-D5",
                version="1.1.0",
                previous_version="1.0.0",
                change_kind="expand",
                units=tuple(lg.seed_units("QA-D5", 3, 1)),
                review=lg.mock_review("B-other"),
            ),
            quotas=q,
            mode="mock",
        )
        with pytest.raises(gc.StalePlan, match="台账已变化"):
            send(
                control, "P3", dataset="QA-D5", count=1, ledger=led, quotas=q, config_version=CONFIG
            )
        # 配置版本变化同样拒绝
        plan2 = gc.BatchPlan(plan_id="P3b", targets={"QA-D5": "qa"}, delivery_targets={"QA-D5": 3})
        control.create_plan(plan2, ledger=led, quotas=q, config_version=CONFIG)
        with pytest.raises(gc.StalePlan, match="配置已变化"):
            send(
                control,
                "P3b",
                dataset="QA-D5",
                count=1,
                ledger=led,
                quotas=q,
                config_version="quotas 1.5.2",
            )
        # 重新核算后按新余额派发
        fresh = gc.BatchPlan(plan_id="P3c", targets={"QA-D5": "qa"}, delivery_targets={"QA-D5": 3})
        review = control.create_plan(fresh, ledger=led, quotas=q, config_version=CONFIG)
        assert review["targets"]["QA-D5"]["available"] == 7


# ---------------------------------------------------------------- 用例 4：重试与重启
def test_case04_retry_and_restart_do_not_double_count(tmp_path: Path) -> None:
    q = quotas(**{"QA-D6": 10})
    with (
        make_ledger(tmp_path, "QA-D6", "1.0.0", lg.seed_units("QA-D6", 1, 1), "B-1") as led,
        new_control(tmp_path) as control,
    ):
        plan = gc.BatchPlan(plan_id="P4", targets={"QA-D6": "qa"}, delivery_targets={"QA-D6": 4})
        control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
        send(control, "P4", dataset="QA-D6", count=2, ledger=led, quotas=q, config_version=CONFIG)
        # 重启：重新打开控制库与台账，重复执行同一计划
        with gc.GenerationControl(control.path) as restarted, lg.Ledger(led.path) as re_ledger:
            again = restarted.create_plan(plan, ledger=re_ledger, quotas=q, config_version=CONFIG)
            assert again["plan_id"] == "P4"
            snap = restarted.budget_snapshot(
                "P4", ledger=re_ledger, quotas=q, config_version=CONFIG
            )
            assert snap["datasets"]["QA-D6"]["inflight"] == 2
            # 同一结果重复回调：只记一次，不重复释放/占用
            first = restarted.report_result(
                "P4", result_id="P4#QA-D6#1", dataset="QA-D6", state="failed"
            )
            second = restarted.report_result(
                "P4", result_id="P4#QA-D6#1", dataset="QA-D6", state="failed"
            )
            assert first["repeated"] is False and second["repeated"] is True
            # 同一失败回调重复到达只记一次；失败回调已释放该尝试（R5），
            # 再次释放同一尝试按幂等返回，不会动到另一条在途
            repeated_release = restarted.release(
                "P4", attempt_id="P4#QA-D6#1", dataset="QA-D6", reason="failed"
            )
            assert repeated_release["repeated"] is True
            snap = restarted.budget_snapshot(
                "P4", ledger=re_ledger, quotas=q, config_version=CONFIG
            )
            assert snap["datasets"]["QA-D6"]["inflight"] == 1
            assert len(restarted.result_view("P4")) == 1


# ---------------------------------------------------------------- 用例 5：并发与预算释放
def test_case05_two_plans_compete_for_shared_balance(tmp_path: Path) -> None:
    q = quotas(**{"QA-D7": 5})
    led = make_ledger(tmp_path, "QA-D7", "1.0.0", lg.seed_units("QA-D7", 1, 3), "B-1")
    try:
        with new_control(tmp_path) as control:
            for plan_id in ("PA", "PB"):
                plan = gc.BatchPlan(
                    plan_id=plan_id, targets={"QA-D7": "qa"}, delivery_targets={"QA-D7": 2}
                )
                control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
            # A 先占用 2 个，余额只剩 0 → B 的 2 个被拒绝，不能各自按旧余额全额派发
            send(
                control, "PA", dataset="QA-D7", count=2, ledger=led, quotas=q, config_version=CONFIG
            )
            with pytest.raises(gc.BudgetExhausted, match="余额不足"):
                send(
                    control,
                    "PB",
                    dataset="QA-D7",
                    count=2,
                    ledger=led,
                    quotas=q,
                    config_version=CONFIG,
                )
            # 失败回调本身释放该尝试（R5）；重复释放幂等返回，不动其他尝试
            control.report_result("PA", result_id="PA#QA-D7#1", dataset="QA-D7", state="failed")
            repeated = control.release(
                "PA", attempt_id="PA#QA-D7#1", dataset="QA-D7", reason="failed"
            )
            assert repeated["repeated"] is True
            control.report_result("PA", result_id="PA#QA-D7#2", dataset="QA-D7", state="failed")
            snap = control.budget_snapshot("PA", ledger=led, quotas=q, config_version=CONFIG)
            assert snap["datasets"]["QA-D7"]["inflight"] == 0
            assert snap["datasets"]["QA-D7"]["remaining_delivery"] == 2
            send(
                control, "PB", dataset="QA-D7", count=2, ledger=led, quotas=q, config_version=CONFIG
            )
            # 取消 B：剩余占用释放；取消两次不重复释放
            first = control.cancel("PB", ledger=led)
            second = control.cancel("PB", ledger=led)
            # 取消只释放尚未入账的在途占用（已入账的由台账体现）
            assert first["released"] == {"QA-D7": 2} and second["repeated"] is True
            # 迟到回调：已取消计划的结果只登记，不占用预算，也不释放别人的预算
            late = control.report_result(
                "PB",
                result_id="PB#QA-D7#1",
                dataset="QA-D7",
                state="passed",
                unit_id="QA-D7-0004",
                content_sha256=_unit_sha("QA-D7-0004"),
            )
            assert late["disposition"] == "ignored_closed"
            snap = control.budget_snapshot("PB", ledger=led, quotas=q, config_version=CONFIG)
            assert snap["datasets"]["QA-D7"]["inflight"] == 0
    finally:
        led.close()


def _compete(control_path: str, plan_id: str, barrier: object, results: object) -> None:
    """子进程：两个调度器在同一时刻尝试占用同一余额。"""
    with (
        gc.GenerationControl(control_path) as control,
        lg.Ledger(str(Path(control_path).with_name("ledger.sqlite"))) as led,
    ):
        barrier.wait(timeout=10)  # type: ignore[attr-defined]
        try:
            send(
                control,
                plan_id,
                dataset="QA-D4",
                count=2,
                ledger=led,
                quotas=quotas(**{"QA-D4": 5}),
                config_version=CONFIG,
                request_id=f"req-{plan_id}-cross-process",
            )
            results.put(("ok", plan_id))  # type: ignore[attr-defined]
        except gc.ControlError as error:
            results.put((type(error).__name__, plan_id))  # type: ignore[attr-defined]


def test_case05_cross_process_no_over_allocation(tmp_path: Path) -> None:
    q = quotas(**{"QA-D4": 5})
    with (
        make_ledger(tmp_path, "QA-D4", "1.0.0", lg.seed_units("QA-D4", 1, 3), "B-1") as led,
        new_control(tmp_path) as control,
    ):
        for plan_id in ("PX", "PY"):
            control.create_plan(
                gc.BatchPlan(
                    plan_id=plan_id, targets={"QA-D4": "qa"}, delivery_targets={"QA-D4": 2}
                ),
                ledger=led,
                quotas=q,
                config_version=CONFIG,
            )
        ctx = mp.get_context("spawn")
        barrier = ctx.Barrier(2)
        results = ctx.Queue()
        procs = [
            ctx.Process(target=_compete, args=(str(control.path), plan_id, barrier, results))
            for plan_id in ("PX", "PY")
        ]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(30)
            assert proc.exitcode == 0
        outcomes = sorted(results.get(timeout=5)[0] for _ in procs)
        assert outcomes == ["BudgetExhausted", "ok"]
        with new_control(tmp_path) as control:
            snapshot = control.budget_snapshot("PX", ledger=led, quotas=q, config_version=CONFIG)
            pys = control.budget_snapshot("PY", ledger=led, quotas=q, config_version=CONFIG)
            reserved = (
                snapshot["datasets"]["QA-D4"]["inflight"] + pys["datasets"]["QA-D4"]["inflight"]
            )
            assert reserved == 2  # 余额 2 只被占用一次


# ---------------------------------------------------------------- 用例 6：运行中满额
def test_case06_full_while_running_stops_new_adding(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 4})
    with (
        make_ledger(tmp_path, "QA-D1", "1.0.0", lg.seed_units("QA-D1", 1, 2), "B-1") as led,
        new_control(tmp_path) as control,
    ):
        plan = gc.BatchPlan(plan_id="P6", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": 3})
        control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
        send(control, "P6", dataset="QA-D1", count=2, ledger=led, quotas=q, config_version=CONFIG)
        control.report_result(
            "P6",
            result_id="P6#QA-D1#1",
            dataset="QA-D1",
            state="passed",
            unit_id="QA-D1-0003",
            content_sha256=_unit_sha("QA-D1-0003"),
        )
        # 另一个合法批次让目标满额
        led.submit(
            lg.BatchRecord(
                batch_id="B-full",
                state="released",
                dataset="QA-D1",
                version="1.1.0",
                previous_version="1.0.0",
                change_kind="expand",
                units=tuple(lg.seed_units("QA-D1", 3, 2)),
                review=lg.mock_review("B-full"),
            ),
            quotas=q,
            mode="mock",
        )
        assert led.effective_counts()["QA-D1"] == 4
        with pytest.raises(gc.StalePlan):
            send(
                control, "P6", dataset="QA-D1", count=1, ledger=led, quotas=q, config_version=CONFIG
            )
        fresh_plan = gc.BatchPlan(
            plan_id="P6b", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": 3}
        )
        review = control.create_plan(fresh_plan, ledger=led, quotas=q, config_version=CONFIG)
        assert review["targets"]["QA-D1"]["available"] == 0
        with pytest.raises(gc.BudgetExhausted, match="余额不足"):
            send(
                control,
                "P6b",
                dataset="QA-D1",
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
            )
        # 已生成但未入账的结果保持“待提交”，不会被控制层改成正式数据
        pending = control.result_view("P6", dataset="QA-D1")
        assert pending[0]["disposition"] == "pending_settlement"
        assert sum(1 for row in pending if row["unit_id"] == "QA-D1-0003") == 1


# ---------------------------------------------------------------- 用例 7：PRIVATE 替换与 PUBLIC 限制
def test_case07_private_swap_when_full_and_public_rejected(tmp_path: Path) -> None:
    q = quotas(**{"SEC-D2": 4, "QA-D2": 2})
    led = make_ledger(tmp_path, "SEC-D2", "1.0.0", lg.seed_units("SEC-D2", 1, 4), "B-1")
    try:
        with new_control(tmp_path) as control:
            with pytest.raises(gc.GeneratorUnavailable):
                gc.BatchPlan(
                    plan_id="bad",
                    targets={"SEC-D2": "private_swap"},
                    delivery_targets={"SEC-D2": 1},
                    retire_unit_ids={"SEC-D2": ("SEC-D2-0001",)},
                )
            with pytest.raises((gc.InvalidInput, gc.GeneratorUnavailable), match="PUBLIC|等量换血"):
                gc.BatchPlan(
                    plan_id="bad2",
                    targets={"QA-D2": "private_swap"},
                    delivery_targets={"QA-D2": 1},
                    retire_unit_ids={"QA-D2": ("QA-D2-0001",)},
                )
            # 用 QA-D1 演示 PRIVATE 等量替换（满额 3/3）
            led.submit(
                lg.BatchRecord(
                    batch_id="QA1",
                    state="released",
                    dataset="QA-D1",
                    version="1.0.0",
                    units=tuple(lg.seed_units("QA-D1", 1, 3)),
                    review=lg.mock_review("QA1"),
                ),
                quotas=q,
                mode="mock",
            )
            plan = gc.BatchPlan(
                plan_id="P7",
                targets={"QA-D1": "private_swap"},
                delivery_targets={"QA-D1": 2},
                retire_unit_ids={"QA-D1": ("QA-D1-0001", "QA-D1-0002")},
            )
            control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
            dispatched = send(
                control, "P7", dataset="QA-D1", count=2, ledger=led, quotas=q, config_version=CONFIG
            )
            assert [d["retire_unit_id"] for d in dispatched["dispatched"]] == [
                "QA-D1-0001",
                "QA-D1-0002",
            ]
            # 生成替换候选期间，正式规模不变；替换交接仍由任务 01 原子入账完成
            assert led.effective_counts()["QA-D1"] == 3
            led.submit(
                lg.BatchRecord(
                    batch_id="SWAP",
                    state="released",
                    dataset="QA-D1",
                    version="1.0.1",
                    previous_version="1.0.0",
                    change_kind="equivalent_replacement",
                    units=tuple(lg.seed_units("QA-D1", 11, 2)),
                    retire_unit_ids=("QA-D1-0001", "QA-D1-0002"),
                    review=lg.mock_review("SWAP"),
                ),
                quotas=q,
                mode="mock",
            )
            assert led.effective_counts()["QA-D1"] == 3  # 等量，不是扩容
            assert [row["unit_id"] for row in led.retired_units("QA-D1")] == [
                "QA-D1-0001",
                "QA-D1-0002",
            ]
    finally:
        led.close()


# ---------------------------------------------------------------- 用例 8：配对与异常输入
def test_case08_pairing_and_invalid_inputs(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 10, "QA-D4": 2, "QA-D4C": 1})
    with (
        make_ledger(tmp_path, "QA-D4", "1.0.0", lg.seed_units("QA-D4", 1, 1), "B-1") as led,
        new_control(tmp_path) as control,
    ):
        # 来源集 QA-D1 先有题（D4C 的来源是 D1）
        led.submit(
            lg.BatchRecord(
                batch_id="B-D1",
                state="released",
                dataset="QA-D1",
                version="1.0.0",
                units=tuple(lg.seed_units("QA-D1", 1, 1)),
                review=lg.mock_review("B-D1"),
            ),
            quotas=q,
            mode="mock",
        )
        pair = gc.BatchPlan(
            plan_id="P8",
            targets={"QA-D4": "qa", "QA-D4C": "qa_derived"},
            delivery_targets={"QA-D4": 1, "QA-D4C": 1},
            origin={"QA-D4C": "QA-D1"},
            paired=(("QA-D4", "QA-D4C"),),
        )
        review = control.create_plan(pair, ledger=led, quotas=q, config_version=CONFIG)
        assert review["targets"]["QA-D4"]["available"] == 1
        assert review["targets"]["QA-D4C"]["available"] == 1
        assert review["targets"]["QA-D4C"]["executable"] is True
        assert review["paired"][0]["executable"] is True
        # 两侧余额不能同时满足（D4C 配额 1、已有效 1）→ 整对阻塞，不先派一侧
        tight = gc.BatchPlan(
            plan_id="P8b",
            targets={"QA-D4": "qa", "QA-D4C": "qa_derived"},
            delivery_targets={"QA-D4": 2, "QA-D4C": 2},
            paired=(("QA-D4", "QA-D4C"),),
            origin={"QA-D4C": "QA-D1"},
        )
        review_tight = control.create_plan(tight, ledger=led, quotas=q, config_version=CONFIG)
        # D4 只剩 1 个余额，D4C 只剩 1 个余额 → 两侧同时要求 2 个时明确阻塞
        assert review_tight["targets"]["QA-D4"]["available"] == 1
        assert review_tight["targets"]["QA-D4C"]["available"] == 1
        with pytest.raises(gc.BudgetExhausted):
            send(
                control,
                "P8b",
                dataset="QA-D4",
                count=2,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
            )
        # 单个 D4C 派发本身还有余额，但同计划的成对目标 D4 不足 → 整对阻塞（F9）
        solo = gc.BatchPlan(
            plan_id="P8c2",
            targets={"QA-D4": "qa", "QA-D4C": "qa_derived"},
            delivery_targets={"QA-D4": 2, "QA-D4C": 1},
            paired=(("QA-D4", "QA-D4C"),),
            origin={"QA-D4C": "QA-D1"},
        )
        solo_review = control.create_plan(solo, ledger=led, quotas=q, config_version=CONFIG)
        assert solo_review["paired"][0]["executable"] is False
        with pytest.raises(gc.BudgetExhausted):
            send(
                control,
                "P8c2",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
                attempt_origin=lambda attempt, index: {"unit_id": "QA-D1-0001"},
            )
        assert control.dispatches("P8c2") == []
        # 显式 D4/D4C 各 1 个的等量计划：D4 余额 0、D4C 余额 1 → 整对阻塞
        equal = gc.BatchPlan(
            plan_id="P8eq",
            targets={"QA-D4": "qa", "QA-D4C": "qa_derived"},
            delivery_targets={"QA-D4": 1, "QA-D4C": 1},
            paired=(("QA-D4", "QA-D4C"),),
        )
        zero = quotas(**{"QA-D1": 10, "QA-D4": 1, "QA-D4C": 1})
        review_eq = control.create_plan(equal, ledger=led, quotas=zero, config_version=CONFIG)
        assert review_eq["paired"][0]["executable"] is False
        with pytest.raises(gc.BudgetExhausted):
            send(
                control,
                "P8eq",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=zero,
                config_version=CONFIG,
                attempt_origin=lambda attempt, index: {"unit_id": "QA-D1-0001"},
            )
    with pytest.raises(gc.UnknownDataset):
        gc.BatchPlan(plan_id="x", targets={"QA-D9": "qa"}, delivery_targets={"QA-D9": 1})
    with pytest.raises(gc.GeneratorUnavailable):
        gc.BatchPlan(plan_id="x", targets={"SEC-D1": "qa"}, delivery_targets={"SEC-D1": 1})
    with pytest.raises(gc.InvalidInput, match="非负整数"):
        gc.BatchPlan(plan_id="x", targets={"QA-D1": "qa"}, delivery_targets={"QA-D1": -1})
    with pytest.raises(gc.InvalidInput, match="候选预算"):
        gc.BatchPlan(
            plan_id="x",
            targets={"QA-D1": "qa"},
            delivery_targets={"QA-D1": 1},
            candidate_budget={"QA-D1": -1},
        )
    with pytest.raises(gc.InvalidInput, match="推导来源"):
        gc.BatchPlan(
            plan_id="x",
            targets={"QA-D4C": "qa_derived"},
            delivery_targets={"QA-D4C": 1},
            origin={"QA-D4C": "QA-D4"},
        )
    with pytest.raises(gc.InvalidInput, match="等量替换"):
        gc.BatchPlan(
            plan_id="x",
            targets={"QA-D1": "private_swap"},
            delivery_targets={"QA-D1": 1},
            retire_unit_ids={"QA-D1": ("QA-D1-0001", "QA-D1-0002")},
        )


def test_case08_swap_retired_must_exist(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 3})
    with (
        make_ledger(tmp_path, "QA-D1", "1.0.0", lg.seed_units("QA-D1", 1, 2), "B-1") as led,
        new_control(tmp_path) as control,
    ):
        plan = gc.BatchPlan(
            plan_id="P8c",
            targets={"QA-D1": "private_swap"},
            delivery_targets={"QA-D1": 1},
            retire_unit_ids={"QA-D1": ("QA-D4-9999".replace("QA-D4", "QA-D1"),)},
        )
        review = control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
        assert review["targets"]["QA-D1"]["executable"] is False
        assert "退役" in review["targets"]["QA-D1"]["problems"][0]
        # 即使建计划时漏看，派发也会按台账最新有效集合拒绝
        with pytest.raises(gc.InvalidInput, match="退役"):
            send(
                control,
                "P8c",
                dataset="QA-D1",
                count=1,
                ledger=led,
                quotas=q,
                config_version=CONFIG,
            )
        assert led.effective_counts()["QA-D1"] == 2


# ---------------------------------------------------------------- 计划与台账引用
def test_plan_records_ledger_and_config_references(tmp_path: Path) -> None:
    q = quotas(**{"QA-D5": 10})
    with (
        make_ledger(tmp_path, "QA-D5", "1.0.0", lg.seed_units("QA-D5", 1, 1), "B-1") as led,
        new_control(tmp_path) as control,
    ):
        control.create_plan(
            gc.BatchPlan(plan_id="PR", targets={"QA-D5": "qa"}, delivery_targets={"QA-D5": 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        view = control.plan_view("PR")
        assert view["ledger_view"]["counts"]["QA-D5"] == 1
        assert view["ledger_view"]["mode"] == "mock"
        assert view["quotas_digest"] and view["ledger_digest"]
        assert view["config_version"] == CONFIG
        events = [row["event"] for row in control.events("PR")]
        assert events == ["plan_created"]


def test_create_plan_same_id_different_spec_rejected(tmp_path: Path) -> None:
    q = quotas(**{"QA-D5": 10})
    with (
        make_ledger(tmp_path, "QA-D5", "1.0.0", lg.seed_units("QA-D5", 1, 1), "B-1") as led,
        new_control(tmp_path) as control,
    ):
        first = gc.BatchPlan(plan_id="PS", targets={"QA-D5": "qa"}, delivery_targets={"QA-D5": 1})
        control.create_plan(first, ledger=led, quotas=q, config_version=CONFIG)
        changed = gc.BatchPlan(plan_id="PS", targets={"QA-D5": "qa"}, delivery_targets={"QA-D5": 2})
        with pytest.raises(gc.ControlError, match="内容不同"):
            control.create_plan(changed, ledger=led, quotas=q, config_version=CONFIG)
        json.dumps(control.plan_view("PS"))  # 可序列化，便于 CLI/报告直接输出
