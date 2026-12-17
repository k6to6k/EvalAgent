"""任务 02 二次复核 F1～F10 回归（逐条对应复核报告的反例构造）。

全部为模拟数据；台账 ``mode="mock"``，控制库与台账都在 tmp_path 内。
"""

from __future__ import annotations

import io
import json
import multiprocessing as mp
import sqlite3
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from openkb_eval.datasets import generation_control as gc
from openkb_eval.datasets import generation_control_cli as cli
from openkb_eval.datasets import ledger as lg


def _unit_sha(unit_id: str) -> str:
    """候选内容指纹：模拟生成器返回与题号一致的指纹。"""
    import hashlib

    return hashlib.sha256(f"candidate:{unit_id}".encode()).hexdigest()


CONFIG = "review/mock-v1"
DS = "QA-D1"


def quotas(**overrides: int) -> dict[str, int]:
    base = {name: 1000 for name in lg.DATASETS}
    base.update(overrides)
    return base


def seed(
    led: lg.Ledger,
    dataset: str,
    version: str,
    units: list[lg.UnitEntry],
    bid: str,
    q: dict[str, int] | None = None,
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
        quotas=q or quotas(),
        mode="mock",
    )


class Caller:
    """带自增 request_id 的派发调用器（模拟调度器每次新请求）。"""

    def __init__(self) -> None:
        self.count = 0

    def __call__(
        self,
        control: gc.GenerationControl,
        plan: str,
        *,
        dataset: str,
        count: int,
        ledger: lg.Ledger,
        quotas: dict[str, int],
        attempt_origin=None,
    ) -> dict:
        self.count += 1
        return control.dispatch(
            plan,
            dataset=dataset,
            count=count,
            ledger=ledger,
            quotas=quotas,
            config_version=CONFIG,
            request_id=f"req-{self.count}",
            attempt_origin=attempt_origin,
        )


# ---------------------------------------------------------------- F1：尝试预算是硬上限
def test_f1_candidate_attempts_are_a_hard_cap(tmp_path: Path) -> None:
    q = quotas(**{DS: 100})
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        control.create_plan(
            gc.BatchPlan(
                plan_id="CAP",
                targets={DS: "qa"},
                delivery_targets={DS: 10},
                candidate_budget={DS: 2},
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        sent = []
        for _ in range(5):
            try:
                result = plan_calls(control, "CAP", dataset=DS, count=1, ledger=led, quotas=q)
            except gc.BudgetExhausted:
                break
            sent.append(result["dispatched"][0]["attempt_id"])
            control.report_result("CAP", result_id=sent[-1], dataset=DS, state="failed")
            control.release("CAP", attempt_id=sent[-1], dataset=DS, reason="failed")
        assert len(sent) == 2  # 连续失败也只允许 2 次尝试，失败不返还
        budget = control.plan_view("CAP")["budgets"][DS]
        assert budget["attempts"] == 2 and budget["remaining_attempts"] == 0
        assert budget["inflight"] == 0


def test_f1_inflight_not_double_counted_against_attempts(tmp_path: Path) -> None:
    q = quotas(**{DS: 100})
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        control.create_plan(
            gc.BatchPlan(
                plan_id="DOUBLE",
                targets={DS: "qa"},
                delivery_targets={DS: 3},
                candidate_budget={DS: 3},
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        plan_calls(control, "DOUBLE", dataset=DS, count=2, ledger=led, quotas=q)
        # 尝试预算 3：已用 2，还可派 1；此前实现会把在途重复计入候选导致误拒
        plan_calls(control, "DOUBLE", dataset=DS, count=1, ledger=led, quotas=q)
        budget = control.plan_view("DOUBLE")["budgets"][DS]
        assert budget["attempts"] == 3 and budget["inflight"] == 3


# ---------------------------------------------------------------- F2：本计划待入账计入余额
def test_f2_own_pending_is_deducted_from_capacity(tmp_path: Path) -> None:
    q = quotas(**{DS: 3})
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, DS, "1.0.0", lg.seed_units(DS, 1, 1), "SEED", q)
        control.create_plan(
            gc.BatchPlan(
                plan_id="OWN",
                targets={DS: "qa"},
                delivery_targets={DS: 4},
                candidate_budget={DS: 12},
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        sent = plan_calls(control, "OWN", dataset=DS, count=2, ledger=led, quotas=q)
        for item in sent["dispatched"]:
            number = 2 if item["attempt_id"].endswith("1") else 3
            control.report_result(
                "OWN",
                result_id=item["attempt_id"],
                dataset=DS,
                state="passed",
                unit_id=f"{DS}-{number:04d}",
                content_sha256=_unit_sha(f"{DS}-{number:04d}"),
            )
        # 有效 1 + 待入账 2 = 3 = 配额 → 再派 2 个必须拒绝
        with pytest.raises(gc.BudgetExhausted, match="余额不足"):
            plan_calls(control, "OWN", dataset=DS, count=2, ledger=led, quotas=q)
        assert led.effective_counts()[DS] == 1
        snapshot = control.budget_snapshot("OWN", ledger=led, quotas=q, config_version=CONFIG)
        assert snapshot["datasets"][DS]["available"] == 0


# ---------------------------------------------------------------- F3：锁内一致台账视图
def _queued_dispatch(
    control_path: str, ledger_path: str, plan_id: str, go: object, begin: object, results: object
) -> None:
    with (
        gc.GenerationControl(control_path, busy_timeout_ms=15000) as control,
        lg.Ledger(ledger_path) as led,
    ):

        def trace(sql: str) -> None:
            if sql.strip().upper() == "BEGIN IMMEDIATE":
                begin.set()  # type: ignore[attr-defined]

        control._connection.set_trace_callback(trace)
        go.wait(15)  # type: ignore[attr-defined]
        try:
            sent = control.dispatch(
                plan_id,
                dataset=DS,
                count=2,
                ledger=led,
                quotas=quotas(**{DS: 5}),
                config_version=CONFIG,
                request_id="queued",
            )
            results.put(("dispatched", [x["attempt_id"] for x in sent["dispatched"]]))  # type: ignore[attr-defined]
        except gc.ControlError as error:
            results.put((type(error).__name__, str(error)))  # type: ignore[attr-defined]


def test_f3_ledger_read_after_control_lock(tmp_path: Path) -> None:
    q = quotas(**{DS: 5})
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        seed(led, DS, "1.0.0", lg.seed_units(DS, 1, 3), "SEED", q)
        control.create_plan(
            gc.BatchPlan(plan_id="P", targets={DS: "qa"}, delivery_targets={DS: 2}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
    ctx = mp.get_context("spawn")
    go, begin, results = ctx.Event(), ctx.Event(), ctx.Queue()
    child = ctx.Process(
        target=_queued_dispatch, args=(str(control_path), str(ledger_path), "P", go, begin, results)
    )
    child.start()
    try:
        with gc.GenerationControl(control_path) as blocker, lg.Ledger(ledger_path) as writer:
            blocker._connection.execute("BEGIN IMMEDIATE")
            go.set()
            assert begin.wait(15)
            time.sleep(0.15)  # 子进程在等控制库写锁
            # 等锁期间由另一个合法连接把 QA-D1 补到 5/5
            seed(
                writer,
                DS,
                "1.1.0",
                lg.seed_units(DS, 4, 2),
                "FILL",
                q,
                previous_version="1.0.0",
                change_kind="expand",
            )
            assert writer.effective_counts()[DS] == 5
            blocker._connection.execute("COMMIT")
    finally:
        child.join(30)
    assert child.exitcode == 0
    outcome = results.get(timeout=5)
    # 锁内重新读取台账：要么判定计划过期、要么余额不足，二者都不能按旧余额派发
    assert outcome[0] in {"StalePlan", "BudgetExhausted"}, outcome
    with gc.GenerationControl(control_path) as control:
        assert control.plan_view("P")["budgets"][DS]["inflight"] == 0


# ---------------------------------------------------------------- F4：回调与释放绑定真实派发
def test_f4_unknown_and_conflicting_callbacks_rejected(tmp_path: Path) -> None:
    q = quotas(**{DS: 2})
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        control.create_plan(
            gc.BatchPlan(
                plan_id="UNKNOWN",
                targets={DS: "qa"},
                delivery_targets={DS: 2},
                candidate_budget={DS: 6},
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        plan_calls(control, "UNKNOWN", dataset=DS, count=2, ledger=led, quotas=q)
        with pytest.raises(gc.UnknownAttempt):
            control.report_result(
                "UNKNOWN", result_id="never-dispatched", dataset=DS, state="failed"
            )
        with pytest.raises(gc.UnknownAttempt):
            control.release("UNKNOWN", attempt_id="never-dispatched", dataset=DS)
        # 伪造回调没有释放任何额度：未完成派发仍是 2，余额也不够再派
        assert len(control.dispatches("UNKNOWN")) == 2
        with pytest.raises(gc.BudgetExhausted):
            plan_calls(control, "UNKNOWN", dataset=DS, count=1, ledger=led, quotas=q)
        # 同一 result_id 改状态/改单元 = 冲突重放，不覆盖原记录
        control.report_result(
            "UNKNOWN",
            result_id="UNKNOWN#QA-D1#1",
            dataset=DS,
            state="passed",
            unit_id="QA-D1-0001",
            content_sha256=_unit_sha("QA-D1-0001"),
        )
        with pytest.raises(gc.CallbackConflict):
            control.report_result(
                "UNKNOWN",
                result_id="UNKNOWN#QA-D1#1",
                dataset=DS,
                state="failed",
                unit_id="QA-D1-0002",
            )


def test_f4_released_attempt_late_pass_cannot_reserve(tmp_path: Path) -> None:
    q = quotas(**{DS: 1})
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        for plan_id in ("RA", "RB"):
            control.create_plan(
                gc.BatchPlan(plan_id=plan_id, targets={DS: "qa"}, delivery_targets={DS: 1}),
                ledger=led,
                quotas=q,
                config_version=CONFIG,
            )
        attempt = plan_calls(control, "RA", dataset=DS, count=1, ledger=led, quotas=q)[
            "dispatched"
        ][0]["attempt_id"]
        control.release("RA", attempt_id=attempt, dataset=DS, reason="cancelled")
        plan_calls(control, "RB", dataset=DS, count=1, ledger=led, quotas=q)
        late = control.report_result(
            "RA",
            result_id=attempt,
            dataset=DS,
            state="passed",
            unit_id="QA-D1-0001",
            content_sha256=_unit_sha("QA-D1-0001"),
        )
        assert late["disposition"] == "late_after_release"
        snapshot = control.budget_snapshot("RB", ledger=led, quotas=q, config_version=CONFIG)
        assert snapshot["datasets"][DS]["other_occupancy"] == 0
        assert control.plan_view("RA")["budgets"][DS]["reserved_delivery"] == 0
        assert control.release("RB", attempt_id="RB#QA-D1#1", dataset=DS)["repeated"] is False


# ---------------------------------------------------------------- F5：结算转换与取消回执
def test_f5_settle_after_ledger_ingest_releases_capacity(tmp_path: Path) -> None:
    q = quotas(**{DS: 3})
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, DS, "1.0.0", lg.seed_units(DS, 1, 1), "SEED", q)
        control.create_plan(
            gc.BatchPlan(plan_id="SA", targets={DS: "qa"}, delivery_targets={DS: 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        attempt = plan_calls(control, "SA", dataset=DS, count=1, ledger=led, quotas=q)[
            "dispatched"
        ][0]["attempt_id"]
        control.report_result(
            "SA",
            result_id=attempt,
            dataset=DS,
            state="passed",
            unit_id="QA-D1-0002",
            content_sha256=lg.make_unit(DS, 2).content_sha256,
        )
        seed(
            led,
            DS,
            "1.1.0",
            lg.seed_units(DS, 2, 1),
            "INGEST",
            q,
            previous_version="1.0.0",
            change_kind="expand",
        )
        assert control.verify_units("SA", dataset=DS, ledger=led)["settleable"] == [attempt]
        settled = control.settle("SA", ledger=led)
        assert settled["settled"] == [attempt]
        assert control.plan_view("SA")["budgets"][DS]["reserved_delivery"] == 0
        assert led.effective_counts()[DS] == 2
        # 结算后额度归还：另一个计划还能再派 1 个（配额 3 − 有效 2）
        control.create_plan(
            gc.BatchPlan(plan_id="SB", targets={DS: "qa"}, delivery_targets={DS: 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        plan_calls(control, "SB", dataset=DS, count=1, ledger=led, quotas=q)


def test_f5_cancel_receipt_matches_actual_release(tmp_path: Path) -> None:
    q = quotas(**{DS: 1})
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        for plan_id in ("CA", "CB"):
            control.create_plan(
                gc.BatchPlan(plan_id=plan_id, targets={DS: "qa"}, delivery_targets={DS: 1}),
                ledger=led,
                quotas=q,
                config_version=CONFIG,
            )
        attempt = plan_calls(control, "CA", dataset=DS, count=1, ledger=led, quotas=q)[
            "dispatched"
        ][0]["attempt_id"]
        control.report_result(
            "CA",
            result_id=attempt,
            dataset=DS,
            state="passed",
            unit_id="QA-D1-0001",
            content_sha256=_unit_sha("QA-D1-0001"),
        )
        cancelled = control.cancel("CA", ledger=led)
        # 台账没���接收这条结果：取消时释放其待入账占用，回执与实际释放一致
        assert cancelled["released"] == {DS: 1}
        assert control.result_view("CA")[0]["disposition"] == "ignored_closed"
        # 回执说释放 1，另一方实际就能派 1 个
        plan_calls(control, "CB", dataset=DS, count=1, ledger=led, quotas=q)
        assert control.plan_view("CA")["state"] == "cancelled"


# ---------------------------------------------------------------- F6：满额 PRIVATE 替换
def test_f6_full_private_swap_is_allowed(tmp_path: Path) -> None:
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        q = quotas(**{DS: 3})
        seed(led, DS, "1.0.0", lg.seed_units(DS, 1, 3), "SEED", q)
        control.create_plan(
            gc.BatchPlan(
                plan_id="SWAP",
                targets={DS: "private_swap"},
                delivery_targets={DS: 2},
                retire_unit_ids={DS: (f"{DS}-0001", f"{DS}-0002")},
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        result = plan_calls(control, "SWAP", dataset=DS, count=2, ledger=led, quotas=q)
        assert [item["retire_unit_id"] for item in result["dispatched"]] == [
            "QA-D1-0001",
            "QA-D1-0002",
        ]
        assert led.effective_counts()[DS] == 3  # 正式规模仍由任务 01 原子替换
        # V4：已派出的替换候选仍占交付目标与退役槽，再派 1 个会被拒绝
        with pytest.raises((gc.InvalidInput, gc.BudgetExhausted)):
            plan_calls(control, "SWAP", dataset=DS, count=1, ledger=led, quotas=q)


# ---------------------------------------------------------------- F7：来源存在性与推导关系
def test_f7_source_must_exist_and_be_the_derivation_source(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 10, "QA-D2": 10, "QA-D4": 10, "QA-D4C": 10})
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, "QA-D2", "1.0.0", lg.seed_units("QA-D2", 1, 1), "SEED", q)
        plan = gc.BatchPlan(
            plan_id="NO-SOURCE",
            targets={"QA-D4C": "qa_derived"},
            delivery_targets={"QA-D4C": 1},
            origin={"QA-D4C": "QA-D1"},
        )
        review = control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
        assert review["targets"]["QA-D4C"]["executable"] is False
        # 计划说不可执行，派发也必须拒绝：来源题不存在
        with pytest.raises(gc.InvalidInput, match="不在 QA-D1"):
            plan_calls(
                control,
                "NO-SOURCE",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=q,
                attempt_origin=lambda _a, _i: {"unit_id": "QA-D1-9999"},
            )
        with pytest.raises(gc.InvalidInput, match="来源必须是 QA-D1"):
            plan_calls(
                control,
                "NO-SOURCE",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=q,
                attempt_origin=lambda _a, _i: {"unit_id": "QA-D2-0001"},
            )
        # QA-D4C 的来源写 QA-D4（配对对象）在建计划时即拒绝
        with pytest.raises(gc.InvalidInput, match="推导来源"):
            gc.BatchPlan(
                plan_id="WRONG-ORIGIN",
                targets={"QA-D4C": "qa_derived"},
                delivery_targets={"QA-D4C": 1},
                origin={"QA-D4C": "QA-D4"},
            )
        seed(led, "QA-D1", "1.0.0", lg.seed_units("QA-D1", 1, 1), "D1", q)
        control.create_plan(
            gc.BatchPlan(
                plan_id="OK-SOURCE",
                targets={"QA-D4C": "qa_derived"},
                delivery_targets={"QA-D4C": 1},
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        sent = plan_calls(
            control,
            "OK-SOURCE",
            dataset="QA-D4C",
            count=1,
            ledger=led,
            quotas=q,
            attempt_origin=lambda _a, _i: {"unit_id": "QA-D1-0001"},
        )
        assert sent["dispatched"][0]["origin"]["unit_id"] == "QA-D1-0001"


# ---------------------------------------------------------------- F8：未接入生成器不可换类别绕过
@pytest.mark.parametrize("kind", ["qa", "qa_derived", "private_swap"])
def test_f8_sec_any_kind_is_unavailable(kind: str) -> None:
    kwargs: dict[str, object] = {}
    if kind == "qa_derived":
        kwargs["origin"] = {"SEC-D1": "QA-D1"}
    if kind == "private_swap":
        kwargs["retire_unit_ids"] = {"SEC-D1": ("SEC-D1-0001",)}
    with pytest.raises(gc.GeneratorUnavailable, match="尚未接入"):
        gc.BatchPlan(
            plan_id="SEC",
            targets={"SEC-D1": kind},
            delivery_targets={"SEC-D1": 1},
            **kwargs,  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------- F9：配对联合检查
def test_f9_paired_targets_block_together(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 1, "QA-D4": 0, "QA-D4C": 1})
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, "QA-D1", "1.0.0", lg.seed_units("QA-D1", 1, 1), "SEED", q)
        plan = gc.BatchPlan(
            plan_id="PAIR",
            targets={"QA-D4": "qa", "QA-D4C": "qa_derived"},
            delivery_targets={"QA-D4": 1, "QA-D4C": 1},
            origin={"QA-D4C": "QA-D1"},
            paired=(("QA-D4", "QA-D4C"),),
        )
        review = control.create_plan(plan, ledger=led, quotas=q, config_version=CONFIG)
        assert review["paired"][0]["executable"] is False
        # D4C 自己还有 1 个余额，但配对侧 D4 无余额 → 整对阻塞，不先派一侧
        with pytest.raises(gc.BudgetExhausted):
            plan_calls(
                control,
                "PAIR",
                dataset="QA-D4C",
                count=1,
                ledger=led,
                quotas=q,
                attempt_origin=lambda _a, _i: {"unit_id": "QA-D1-0001"},
            )
        assert control.dispatches("PAIR") == []


def test_f9_paired_targets_reserve_both_sides(tmp_path: Path) -> None:
    q = quotas(**{"QA-D1": 5, "QA-D4": 2, "QA-D4C": 2})
    plan_calls = Caller()
    with (
        lg.Ledger(tmp_path / "ledger.sqlite") as led,
        gc.GenerationControl(tmp_path / "c.sqlite") as control,
    ):
        seed(led, "QA-D1", "1.0.0", lg.seed_units("QA-D1", 1, 1), "SEED", q)
        control.create_plan(
            gc.BatchPlan(
                plan_id="PAIR-OK",
                targets={"QA-D4": "qa", "QA-D4C": "qa_derived"},
                delivery_targets={"QA-D4": 1, "QA-D4C": 1},
                origin={"QA-D4C": "QA-D1"},
                paired=(("QA-D4", "QA-D4C"),),
            ),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        plan_calls(
            control,
            "PAIR-OK",
            dataset="QA-D4C",
            count=1,
            ledger=led,
            quotas=q,
            attempt_origin=lambda _a, _i: {"unit_id": "QA-D1-0001"},
        )
        # R1：配对只做双侧可用性检查，不写没有派发记录的预留；另一侧随后自行派发
        budgets = control.plan_view("PAIR-OK")["budgets"]
        assert budgets["QA-D4"]["inflight"] == 0 and budgets["QA-D4C"]["inflight"] == 1
        plan_calls(control, "PAIR-OK", dataset="QA-D4", count=1, ledger=led, quotas=q)
        budgets = control.plan_view("PAIR-OK")["budgets"]
        assert budgets["QA-D4"]["inflight"] == 1 and budgets["QA-D4C"]["inflight"] == 1


# ---------------------------------------------------------------- F10：CLI 各子命令真实可用
def _cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:  # argparse 的必填参数错误
            code = int(exc.code or 0)
    return code, out.getvalue(), err.getvalue()


def test_f10_cli_cancel_works(tmp_path: Path) -> None:
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    q = quotas(**{DS: 2})
    (tmp_path / "q.json").write_text(json.dumps({"datasets": {DS: {"units": 2}}}), encoding="utf-8")
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        control.create_plan(
            gc.BatchPlan(plan_id="CANCEL-CLI", targets={DS: "qa"}, delivery_targets={DS: 1}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
    code, out, err = _cli(
        [
            "cancel",
            "--control",
            str(control_path),
            "--plan-id",
            "CANCEL-CLI",
            "--ledger",
            str(ledger_path),
        ]
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload["cancelled"] is True
    with gc.GenerationControl(control_path) as control:
        assert control.plan_view("CANCEL-CLI")["state"] == "cancelled"


def test_f10_cli_dispatch_requires_request_id_and_replays(tmp_path: Path) -> None:
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    (tmp_path / "q.json").write_text(json.dumps({"datasets": {DS: {"units": 5}}}), encoding="utf-8")
    (tmp_path / "plan.json").write_text(
        json.dumps({"plan_id": "CLI", "targets": {DS: "qa"}, "delivery_targets": {DS: 2}}),
        encoding="utf-8",
    )
    lg.Ledger(ledger_path).close()
    base = [
        "--ledger",
        str(ledger_path),
        "--control",
        str(control_path),
        "--quotas",
        str(tmp_path / "q.json"),
        "--config-version",
        CONFIG,
    ]
    assert _cli(["plan", *base, "--plan", str(tmp_path / "plan.json")])[0] == 0
    code, out, err = _cli(["dispatch", *base, "--plan-id", "CLI", "--dataset", DS, "--count", "1"])
    assert code == 2 and "--request-id" in err  # 缺请求标识：明确拒绝
    args = [
        "dispatch",
        *base,
        "--plan-id",
        "CLI",
        "--dataset",
        DS,
        "--count",
        "1",
        "--request-id",
        "cli-req-1",
    ]
    code, out, err = _cli(args)
    assert code == 0, err
    first = json.loads(out)
    code, out, err = _cli(args)
    assert code == 0 and json.loads(out)["replayed"] is True
    with gc.GenerationControl(control_path) as control:
        assert len(control.dispatches("CLI")) == len(first["dispatched"]) == 1


# ---------------------------------------------------------------- 派发回执丢失后的恢复
def test_lost_dispatch_receipt_replays_without_duplicate(tmp_path: Path) -> None:
    ledger_path, control_path = tmp_path / "ledger.sqlite", tmp_path / "c.sqlite"
    q = quotas(**{DS: 5})
    with lg.Ledger(ledger_path) as led, gc.GenerationControl(control_path) as control:
        control.create_plan(
            gc.BatchPlan(plan_id="LOST", targets={DS: "qa"}, delivery_targets={DS: 3}),
            ledger=led,
            quotas=q,
            config_version=CONFIG,
        )
        first = control.dispatch(
            "LOST",
            dataset=DS,
            count=1,
            ledger=led,
            quotas=q,
            config_version=CONFIG,
            request_id="lost-receipt-1",
        )
        # 模拟进程在回执到达前退出：只拿不到回执，提交已生效；重启后同 request_id 重试
        with gc.GenerationControl(control_path) as restarted, lg.Ledger(ledger_path) as ledger2:
            retry = restarted.dispatch(
                "LOST",
                dataset=DS,
                count=1,
                ledger=ledger2,
                quotas=q,
                config_version=CONFIG,
                request_id="lost-receipt-1",
            )
            assert retry["replayed"] is True
            assert retry["dispatched"] == [
                {
                    "attempt_id": first["dispatched"][0]["attempt_id"],
                    "dataset": DS,
                    "kind": "qa",
                    "pair_group": None,
                    "origin": {},
                    "retire_unit_id": None,
                }
            ]
            assert len(restarted.dispatches("LOST")) == 1
            budget = restarted.plan_view("LOST")["budgets"][DS]
            assert budget["inflight"] == 1 and budget["attempts"] == 1
            with pytest.raises(gc.IdempotencyConflict):
                restarted.dispatch(
                    "LOST",
                    dataset=DS,
                    count=2,
                    ledger=ledger2,
                    quotas=q,
                    config_version=CONFIG,
                    request_id="lost-receipt-1",
                )


def test_control_schema_v1_refused(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    with pytest.raises(gc.ControlError):
        gc.GenerationControl(path)
