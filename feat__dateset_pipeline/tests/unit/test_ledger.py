"""跨批次累计台账（任务 01）八组验收用例 + 独立复核 F1～F7 回归。

全部为**模拟**数据：审核证据由 ``ledger.mock_review`` 构造，账本一律 ``mode="mock"``，
不代表任何真实 S3/S4 审核，也不写入任何正式账本。断言以明细重算为准，不看模块自己打印的汇总。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest

from openkb_eval.datasets import ledger as lg

ROOT = Path(__file__).resolve().parents[2]
QUOTAS_PATH = ROOT / "examples" / "ledger" / "quotas_sample.json"


def released(
    batch_id: str, dataset: str, version: str, units: list[lg.UnitEntry], **kwargs: object
) -> lg.BatchRecord:
    params: dict[str, object] = {"review": lg.mock_review(batch_id), "reason": "task01 mock"}
    params.update(kwargs)
    return lg.BatchRecord(
        batch_id=batch_id,
        state="released",
        dataset=dataset,
        version=version,
        units=tuple(units),
        **params,  # type: ignore[arg-type]
    )


def new_ledger(tmp_path: Path, name: str = "ledger.sqlite") -> lg.Ledger:
    return lg.Ledger(tmp_path / name)


def quotas(**overrides: int) -> dict[str, int]:
    base = {name: 1000 for name in lg.DATASETS}
    base.update(overrides)
    return base


def effective_ids(led: lg.Ledger, dataset: str) -> list[str]:
    return [str(unit["unit_id"]) for unit in led.effective_units(dataset)]


# ---------------------------------------------------------------- 用例 1：重复执行
def test_case01_same_batch_same_fingerprint_counts_once(tmp_path: Path) -> None:
    units = lg.seed_units("SEC-D2", 1, 3)
    record = released("B-2026-11-10", "SEC-D2", "1.0.0", units)
    with new_ledger(tmp_path) as led:
        first = led.submit(record, quotas=quotas(), mode="mock")
        second = led.submit(record, quotas=quotas(), mode="mock")
        # 关闭再打开（模拟进程重启）后再次提交
        restart = lg.Ledger(led.path)
        third = restart.submit(record, quotas=quotas(), mode="mock")
        restart.close()
        assert first.applied and not second.applied and not third.applied
        assert second.reason == third.reason == "same_batch_same_fingerprint"
        assert len(led.effective_units("SEC-D2")) == 3
        assert led.batch_record("B-2026-11-10") is not None
        # 重放返回首次入账的回执，不产生第二份证据
        assert second.receipt["replayed"] is True
        assert second.receipt["batch_sha256"] == first.batch_sha256
        assert second.receipt["review"]["reference"] == first.receipt["review"]["reference"]


# ---------------------------------------------------------------- 用例 2：同批冲突
def test_case02_same_batch_different_content_conflicts(tmp_path: Path) -> None:
    units = lg.seed_units("SEC-D2", 1, 2)
    with new_ledger(tmp_path) as led:
        led.submit(released("B-1", "SEC-D2", "1.0.0", units), quotas=quotas(), mode="mock")
        changed = [units[0], lg.make_unit("SEC-D2", 2, content="被改过的第二个单元")]
        with pytest.raises(lg.LedgerConflict):
            led.submit(released("B-1", "SEC-D2", "1.0.0", changed), quotas=quotas(), mode="mock")
        assert effective_ids(led, "SEC-D2") == ["SEC-D2-0001", "SEC-D2-0002"]
        assert led.effective_units("SEC-D2")[0]["content_sha256"] == units[0].content_sha256
        assert led.batch_record("B-1")["state"] == "released"  # 原记录不变


# ---------------------------------------------------------------- 用例 3：有效规模与历史隔离
def test_case03_effective_vs_history(tmp_path: Path) -> None:
    with new_ledger(tmp_path) as led:
        led.submit(
            released("B-A", "SEC-D1", "1.0.0", lg.seed_units("SEC-D1", 1, 4)),
            quotas=quotas(),
            mode="mock",
        )
        led.submit(
            released("B-B", "SEC-D3", "1.0.0", lg.seed_units("SEC-D3", 1, 2)),
            quotas=quotas(),
            mode="mock",
        )
        led.submit(
            lg.BatchRecord(
                batch_id="B-DRAFT",
                state="draft",
                dataset="SEC-D1",
                version="1.0.0",
                units=tuple(lg.seed_units("SEC-D1", 101, 3)),
            ),
            mode="mock",
        )
        led.submit(
            lg.BatchRecord(batch_id="B-FAILED", state="failed", dataset="SEC-D3", version="1.0.0"),
            mode="mock",
        )
        counts = led.effective_counts()
        assert counts["SEC-D1"] == 4 and counts["SEC-D3"] == 2
        assert counts["QA-D1"] == 0
        assert led.effective_total() == 6
        history = led.history()
        assert {row["batch_id"] for row in history} == {"B-A", "B-B", "B-DRAFT", "B-FAILED"}
        assert led.effective_total() != len(history)  # 历史条数不等于有效单元数


# ---------------------------------------------------------------- 用例 4：编号重复
def test_case04_duplicate_unit_ids_rejected(tmp_path: Path) -> None:
    with new_ledger(tmp_path) as led:
        led.submit(
            released("B-1", "SEC-D1", "1.0.0", lg.seed_units("SEC-D1", 1, 3)),
            quotas=quotas(),
            mode="mock",
        )
        before = led.effective_units("SEC-D1")

        duplicate = {
            "batch_id": "B-batch-dup",
            "state": "released",
            "dataset": "SEC-D1",
            "version": "1.0.0",
            "review": lg.mock_review("B-batch-dup"),
            "units": [
                {"unit_id": "SEC-D1-0005", "dataset": "SEC-D1", "content_sha256": "b" * 64},
                {"unit_id": "SEC-D1-0005", "dataset": "SEC-D1", "content_sha256": "c" * 64},
            ],
        }
        with pytest.raises(lg.InvalidEntry):
            lg.load_batch(duplicate)

        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released("B-cross", "SEC-D1", "1.0.0", [lg.make_unit("SEC-D1", 1)]),
                quotas=quotas(),
                mode="mock",
            )

        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "B-next",
                    "SEC-D1",
                    "1.1.0",
                    [lg.make_unit("SEC-D1", 2)],
                    previous_version="1.0.0",
                    change_kind="expand",
                ),
                quotas=quotas(),
                mode="mock",
            )

        assert led.effective_units("SEC-D1") == before
        rejected = [json.loads(row["detail"]) for row in led.audit_events("rejected")]
        assert len(rejected) == 2


# ---------------------------------------------------------------- 用例 5：失败恢复
def test_case05_failure_rolls_back_whole_batch(tmp_path: Path) -> None:
    with new_ledger(tmp_path) as led:
        led.submit(
            released("B-1", "SEC-D2", "1.0.0", lg.seed_units("SEC-D2", 1, 2)),
            quotas=quotas(),
            mode="mock",
        )
        before_units = led.effective_units("SEC-D2")
        before_history = led.history()

        class Boom(RuntimeError):
            pass

        original_audit = lg.Ledger._audit

        def failing_audit(
            self: lg.Ledger,
            connection: sqlite3.Connection,
            event: str,
            batch_id: str | None,
            detail: dict[str, object],
        ) -> None:
            if event == "submitted":
                raise Boom("模拟写入中途失败")
            original_audit(self, connection, event, batch_id, detail)

        led._audit = failing_audit.__get__(led)  # type: ignore[method-assign]
        with pytest.raises(Boom):
            led.submit(
                released(
                    "B-2",
                    "SEC-D2",
                    "1.1.0",
                    lg.seed_units("SEC-D2", 3, 2),
                    previous_version="1.0.0",
                    change_kind="expand",
                ),
                quotas=quotas(),
                mode="mock",
            )
        led._audit = original_audit.__get__(led)  # type: ignore[method-assign]

        assert led.batch_record("B-2") is None
        assert led.effective_units("SEC-D2") == before_units
        assert led.history() == before_history
        # 重试一次，只计一次
        result = led.submit(
            released(
                "B-2",
                "SEC-D2",
                "1.1.0",
                lg.seed_units("SEC-D2", 3, 2),
                previous_version="1.0.0",
                change_kind="expand",
            ),
            quotas=quotas(),
            mode="mock",
        )
        assert result.applied
        assert len(led.effective_units("SEC-D2")) == 4


# ---------------------------------------------------------------- 用例 6：并发和上限
def test_case06_concurrency_never_exceeds_quota(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    lg.Ledger(path).close()  # 先建库，避免并发建表竞争
    limit = 26
    results: list[str] = []
    errors: list[str] = []
    barrier = threading.Barrier(4)

    def worker(index: int) -> None:
        try:
            with lg.Ledger(path) as led:
                barrier.wait(timeout=10)
                # 0/1 用同一组编号，2/3 用另一组：并发入账时同组内只能有一笔成功，且总数不超过配额。
                start = 1 if index < 2 else 11
                record = released(
                    f"B-C{index}", "SEC-D4", "1.0.0", lg.seed_units("SEC-D4", start, 10)
                )
                led.submit(record, quotas=quotas(**{"SEC-D4": limit}), mode="mock")
                results.append("ok")
        except (lg.QuotaExceeded, lg.LedgerConflict) as error:
            errors.append(str(error))

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    with lg.Ledger(path) as led:
        units = led.effective_units("SEC-D4")
        assert len(units) == len({unit["unit_id"] for unit in units})
        assert len(units) <= limit
        assert 0 < len(units) < 40  # 至少一笔入账、被拒绝的不能部分写入
        assert len(results) + len(errors) == 4
        assert errors, "并发新增超过配额时必须至少拒绝一笔，不能全部成功"


# ---------------------------------------------------------------- 用例 7：版本继承与修订
def test_case07_version_inheritance_and_gold_revision(tmp_path: Path) -> None:
    with new_ledger(tmp_path) as led:
        led.submit(
            released("B-1", "QA-D1", "1.0.0", lg.seed_units("QA-D1", 1, 5)),
            quotas=quotas(),
            mode="mock",
        )
        # 继承：新版本不改动既有题，只是扩容
        led.submit(
            released(
                "B-2",
                "QA-D1",
                "1.1.0",
                lg.seed_units("QA-D1", 6, 2),
                previous_version="1.0.0",
                change_kind="expand",
            ),
            quotas=quotas(),
            mode="mock",
        )
        assert led.current_version("QA-D1") == "1.1.0"
        assert len(led.effective_units("QA-D1")) == 7  # 继承不清零：旧 5 个仍在有效规模里
        assert len(led.effective_units("QA-D1", "B-2")) == 2  # 可按入账批次区分来源
        assert len(led.effective_units("QA-D1", version="1.0.0")) == 5  # 历史版本快照
        # 金标准修订：旧单元退役、同编号以新内容重新入账，计入新版本
        revised = lg.make_unit("QA-D1", 1, content="金标准修订后")
        led.submit(
            released(
                "B-3",
                "QA-D1",
                "2.0.0",
                [revised],
                previous_version="1.1.0",
                change_kind="gold_revision",
                retire_unit_ids=("QA-D1-0001",),
            ),
            quotas=quotas(),
            mode="mock",
        )
        units = led.effective_units("QA-D1")
        assert "QA-D1-0001" in effective_ids(led, "QA-D1")
        revised_row = next(unit for unit in units if unit["unit_id"] == "QA-D1-0001")
        assert revised_row["content_sha256"] == revised.content_sha256
        assert led.retired_units("QA-D1")[0]["unit_id"] == "QA-D1-0001"
        assert led.retired_units("QA-D1")[0]["batch_id"] == "B-3"
        assert len(units) == 7  # 修订后仍是 7 个：一个退役、一个按新内容重新入账
        # 已登记版本是冻结的：补充 reason 不算改内容（历史附注），但改上一版本或变更类型必须拒绝。
        led.register_version(lg.VersionRecord("QA-D1", "1.0.0", reason="补充说明"))
        with pytest.raises(lg.LedgerConflict):
            led.register_version(
                lg.VersionRecord("QA-D1", "1.0.0", change_kind="expand", reason="偷偷改变更类型")
            )
        with pytest.raises(lg.LedgerConflict):
            led.register_version(
                lg.VersionRecord(
                    "QA-D1",
                    "1.1.0",
                    previous_version="0.9.0",
                    change_kind="expand",
                    reason="改继承关系",
                )
            )


# ---------------------------------------------------------------- 用例 8：满额后等量替换
def test_case08_equivalent_replacement_after_full(tmp_path: Path) -> None:
    with new_ledger(tmp_path) as led:
        full = quotas(**{"SEC-D1": 100})
        led.submit(
            released("B-init", "SEC-D1", "1.0.0", lg.seed_units("SEC-D1", 1, 100)),
            quotas=full,
            mode="mock",
        )
        assert len(led.effective_units("SEC-D1")) == 100

        with pytest.raises(lg.QuotaExceeded):
            led.submit(
                released(
                    "B-add",
                    "SEC-D1",
                    "1.1.0",
                    [lg.make_unit("SEC-D1", 101)],
                    previous_version="1.0.0",
                    change_kind="expand",
                ),
                quotas=full,
                mode="mock",
            )

        replacement = [lg.make_unit("SEC-D1", 101), lg.make_unit("SEC-D1", 102)]
        result = led.submit(
            released(
                "B-replace",
                "SEC-D1",
                "1.0.1",
                replacement,
                previous_version="1.0.0",
                change_kind="equivalent_replacement",
                retire_unit_ids=("SEC-D1-0001", "SEC-D1-0002"),
            ),
            quotas=full,
            mode="mock",
        )
        assert result.applied
        assert len(led.effective_units("SEC-D1")) == 100  # 不变成 104
        assert len(led.retired_units("SEC-D1")) == 2
        # 历史：首版、被拒绝的超额新增（审计里，不入批次表）、等量替换 → 实际入账 2 条
        assert {row["batch_id"] for row in led.history("SEC-D1")} == {"B-init", "B-replace"}


def test_case08_failed_replacement_keeps_original_set(tmp_path: Path) -> None:
    with new_ledger(tmp_path) as led:
        full = quotas(**{"SEC-D1": 3})
        led.submit(
            released("B-init", "SEC-D1", "1.0.0", lg.seed_units("SEC-D1", 1, 3)),
            quotas=full,
            mode="mock",
        )
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "B-bad",
                    "SEC-D1",
                    "1.0.1",
                    [lg.make_unit("SEC-D1", 9)],
                    previous_version="1.0.0",
                    change_kind="equivalent_replacement",
                    retire_unit_ids=("SEC-D1-0003", "SEC-D1-0404"),
                ),
                quotas=full,
                mode="mock",
            )
        assert effective_ids(led, "SEC-D1") == ["SEC-D1-0001", "SEC-D1-0002", "SEC-D1-0003"]
        assert led.retired_units("SEC-D1") == []


# ---------------------------------------------------------------- 审核证据与配置
def test_released_requires_verified_review(tmp_path: Path) -> None:
    good = lg.mock_review("B-norev")
    with new_ledger(tmp_path) as led:
        payload = {
            "batch_id": "B-norev",
            "state": "released",
            "dataset": "SEC-D5",
            "version": "1.0.0",
            "change_kind": "expand",
            "review": good,
            "units": [{"unit_id": "SEC-D5-0001", "dataset": "SEC-D5", "content_sha256": "a" * 64}],
        }
        no_time = {key: value for key, value in good.items() if key != "verified_at"}
        bad_reviews = [
            {},
            {"release_authorized": True},
            {"verified": False, "strategy": "x"},
            {"verified": True},
            {**good, "reference": "not-a-real-approved-strategy/v999"},
            {**good, "strategy": "official-policy/v1"},  # 正式策略不能写进模拟账
            no_time,
        ]
        for review in bad_reviews:
            with pytest.raises(lg.InvalidEntry):
                led.submit(
                    lg.load_batch({**payload, "review": review}), quotas=quotas(), mode="mock"
                )
        assert led.effective_counts()["SEC-D5"] == 0


def test_sample_quotas_sum_to_2300() -> None:
    payload = json.loads(QUOTAS_PATH.read_text(encoding="utf-8"))
    loaded = lg.load_quotas(payload)
    assert len(loaded) == 13
    assert sum(loaded.values()) == 2300
    assert loaded["SEC-D3"] == 50 and loaded["SEC-D4"] == 200


def test_real_database_file_is_self_contained(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    with lg.Ledger(path) as led:
        led.submit(
            released("B-1", "SEC-D2", "1.0.0", lg.seed_units("SEC-D2", 1, 2)),
            quotas=quotas(),
            mode="mock",
        )
    copied = tmp_path / "copy.sqlite"
    copied.write_bytes(path.read_bytes())
    with lg.Ledger(copied) as led:
        assert len(led.effective_units("SEC-D2")) == 2
        assert led.mode == "mock"


# ================================================================ 复核 F1～F7 回归
def test_f1_forged_official_review_rejected_and_modes_isolated(tmp_path: Path) -> None:
    """F1：自报 verified + 任意 strategy 进不了正式账本；模拟与正式账本互相隔离。"""
    forged = {
        "verified": True,
        "strategy": "not-a-real-approved-strategy/v999",
        "reference": "FORGED-REVIEW:" + "a" * 64,
        "verified_at": "2026-10-31T00:00:00Z",
    }
    units = lg.seed_units("SEC-D1", 1, 1)
    with new_ledger(tmp_path) as led:
        with pytest.raises(lg.InvalidEntry):
            led.submit(
                released("FORGED-REVIEW", "SEC-D1", "1.0.0", units, review=forged),
                quotas=quotas(),
                mode="official",
            )
        assert led.effective_total() == 0
        assert led.mode is None  # 被拒绝的提交不会绑定账本身份
        led.submit(
            released("MOCK-REVIEW", "SEC-D1", "1.0.0", units),
            quotas=quotas(),
            mode="mock",
        )
        assert led.effective_total() == 1
        # 同一账本再收正式批次：被模式隔离拒绝
        with pytest.raises(lg.LedgerScopeError):
            led.submit(
                released("FORGED-REVIEW", "SEC-D1", "1.0.0", units),
                quotas=quotas(),
                mode="official",
            )
        assert led.effective_total() == 1
        bound = [row["event"] for row in led.audit_events("ledger_mode_bound")]
        assert bound == ["ledger_mode_bound"]
    # 全新账本以正式模式写入时，没有生效审核策略也会被拒绝，账本不绑定模式
    with new_ledger(tmp_path, "official.sqlite") as official:
        with pytest.raises(lg.InvalidEntry):
            official.submit(
                released("FIRST", "SEC-D1", "1.0.0", units),
                quotas=quotas(),
                mode="official",
            )
        assert official.mode is None


def test_f2_missing_quota_does_not_bypass_cap(tmp_path: Path) -> None:
    """F2：会增加有效规模的批次省略配额不会被悄悄放行。"""
    with new_ledger(tmp_path) as led:
        led.submit(
            released("CAP-INITIAL", "SEC-D1", "1.0.0", lg.seed_units("SEC-D1", 1, 1)),
            quotas={"SEC-D1": 1},
            mode="mock",
        )

        def expand(batch_id: str) -> lg.BatchRecord:
            return released(
                batch_id,
                "SEC-D1",
                "1.1.0",
                lg.seed_units("SEC-D1", 2, 1),
                previous_version="1.0.0",
                change_kind="expand",
            )

        with pytest.raises(lg.QuotaExceeded):
            led.submit(expand("CAP-SECOND"), quotas={"SEC-D1": 1}, mode="mock")
        with pytest.raises(lg.QuotaExceeded):
            led.submit(expand("CAP-SECOND"), quotas=None, mode="mock")
        with pytest.raises(lg.QuotaExceeded):
            led.submit(expand("CAP-SECOND"), quotas={"SEC-D2": 10}, mode="mock")
        assert led.effective_counts()["SEC-D1"] == 1


def test_f3_historical_version_snapshots(tmp_path: Path) -> None:
    """F3：--version 恢复目标版本当时的有效单元与证据，不受后续退役/修订影响。"""
    quotas_map = lg.load_quotas(json.loads(QUOTAS_PATH.read_text(encoding="utf-8")))
    with new_ledger(tmp_path) as led:
        for name in (
            "01_首版_正式入账.json",
            "03_扩容_多2个.json",
            "04_等量替换_退役2新增2.json",
        ):
            payload = json.loads((ROOT / "examples" / "ledger" / name).read_text("utf-8"))
            led.submit(lg.load_batch(payload), quotas=quotas_map, mode="mock")
        assert len(led.effective_units("SEC-D1")) == 6
        v100 = led.effective_units("SEC-D1", version="1.0.0")
        v110 = led.effective_units("SEC-D1", version="1.1.0")
        v111 = led.effective_units("SEC-D1", version="1.1.1")
        assert [row["unit_id"] for row in v100] == [
            "SEC-D1-0001",
            "SEC-D1-0002",
            "SEC-D1-0003",
            "SEC-D1-0004",
        ]
        assert len(v110) == 6
        assert len(v111) == 6
        assert "SEC-D1-0001" not in {row["unit_id"] for row in v111}
        assert json.loads(v100[0]["review"])["strategy"] == "mock-policy/v1"
        assert v100[0]["content_sha256"] == lg.make_unit("SEC-D1", 1).content_sha256
        # 未入账的版本号返回空，不冒充当前集合
        assert led.effective_units("SEC-D1", version="9.9.9") == []
        assert [row["version"] for row in led.versions("SEC-D1")] == ["1.0.0", "1.1.0", "1.1.1"]


def test_f4_second_gold_revision_accepted_and_history_kept(tmp_path: Path) -> None:
    """F4：同一题可多次金标准修订，旧内容、旧证据、每次退役都保留。"""
    with new_ledger(tmp_path) as led:
        led.submit(
            released("G1", "QA-D1", "1.0.0", [lg.make_unit("QA-D1", 1, content="original")]),
            quotas=quotas(),
            mode="mock",
        )
        led.submit(
            released(
                "G2",
                "QA-D1",
                "2.0.0",
                [lg.make_unit("QA-D1", 1, content="revision-1")],
                previous_version="1.0.0",
                change_kind="gold_revision",
                retire_unit_ids=("QA-D1-0001",),
            ),
            quotas=quotas(),
            mode="mock",
        )
        led.submit(
            released(
                "G3",
                "QA-D1",
                "3.0.0",
                [lg.make_unit("QA-D1", 1, content="revision-2")],
                previous_version="2.0.0",
                change_kind="gold_revision",
                retire_unit_ids=("QA-D1-0001",),
            ),
            quotas=quotas(),
            mode="mock",
        )
        current = led.effective_units("QA-D1")
        assert len(current) == 1
        assert (
            current[0]["content_sha256"]
            == lg.make_unit("QA-D1", 1, content="revision-2").content_sha256
        )
        assert led.current_version("QA-D1") == "3.0.0"
        retirements = led.retirement_history("QA-D1", "QA-D1-0001")
        assert [row["batch_id"] for row in retirements] == ["G2", "G3"]
        assert [row["content_sha256"] for row in retirements] == [
            lg.make_unit("QA-D1", 1, content="original").content_sha256,
            lg.make_unit("QA-D1", 1, content="revision-1").content_sha256,
        ]
        assert all(json.loads(row["review"])["strategy"] == "mock-policy/v1" for row in retirements)
        assert [row["unit_id"] for row in led.version_units("QA-D1", "2.0.0")] == ["QA-D1-0001"]
        assert (
            led.version_units("QA-D1", "2.0.0")[0]["content_sha256"]
            == lg.make_unit("QA-D1", 1, content="revision-1").content_sha256
        )
        # 第三代修订后重复重入同内容仍被拒绝
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "G4",
                    "QA-D1",
                    "4.0.0",
                    [lg.make_unit("QA-D1", 1, content="revision-2")],
                    previous_version="3.0.0",
                    change_kind="gold_revision",
                    retire_unit_ids=("QA-D1-0001",),
                ),
                quotas=quotas(),
                mode="mock",
            )


def test_f5_change_kind_rules_enforced(tmp_path: Path) -> None:
    # 版本递增按“上一版本→新版本”计算：1.0.0→2.0.0 为 major，2.0.0→2.1.0 为 minor，2.1.0→2.1.1 为 patch。
    """F5：PUBLIC 不走换血通道、替换必须等量、金标准必须 major。"""
    with new_ledger(tmp_path) as led:
        led.submit(
            released("P1", "QA-D2", "1.0.0", [lg.make_unit("QA-D2", 1)]),
            quotas=quotas(),
            mode="mock",
        )
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "P2",
                    "QA-D2",
                    "1.0.1",
                    [lg.make_unit("QA-D2", 2)],
                    previous_version="1.0.0",
                    change_kind="equivalent_replacement",
                    retire_unit_ids=("QA-D2-0001",),
                ),
                quotas=quotas(),
                mode="mock",
            )
        assert led.effective_counts()["QA-D2"] == 1

    with new_ledger(tmp_path, "unequal.sqlite") as led:
        led.submit(
            released("U1", "SEC-D1", "1.0.0", [lg.make_unit("SEC-D1", 1)]),
            quotas=quotas(),
            mode="mock",
        )
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "U2",
                    "SEC-D1",
                    "1.0.1",
                    lg.seed_units("SEC-D1", 2, 2),
                    previous_version="1.0.0",
                    change_kind="equivalent_replacement",
                    retire_unit_ids=("SEC-D1-0001",),
                ),
                quotas=quotas(),
                mode="mock",
            )
        assert led.effective_counts()["SEC-D1"] == 1

    with new_ledger(tmp_path, "revision-semver.sqlite") as led:
        led.submit(
            released("R1", "QA-D1", "1.0.0", [lg.make_unit("QA-D1", 1)]),
            quotas=quotas(),
            mode="mock",
        )
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "R2",
                    "QA-D1",
                    "1.0.1",
                    [lg.make_unit("QA-D1", 1, content="changed gold")],
                    previous_version="1.0.0",
                    change_kind="gold_revision",
                    retire_unit_ids=("QA-D1-0001",),
                ),
                quotas=quotas(),
                mode="mock",
            )
        assert led.current_version("QA-D1") == "1.0.0"

    with new_ledger(tmp_path, "semver.sqlite") as led:
        led.submit(
            released("S1", "QA-D1", "1.0.0", [lg.make_unit("QA-D1", 1)]),
            quotas=quotas(),
            mode="mock",
        )
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "S3",
                    "QA-D1",
                    "1.0.1",
                    [lg.make_unit("QA-D1", 2)],
                    previous_version="1.0.0",
                    change_kind="expand",
                ),
                quotas=quotas(),
                mode="mock",
            )
        assert led.effective_counts()["QA-D1"] == 1
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "S4",
                    "QA-D1",
                    "1.1.0",
                    [lg.make_unit("QA-D1", 2)],
                    previous_version="1.0.0",
                    change_kind="retire",
                    retire_unit_ids=("QA-D1-0001",),
                ),
                quotas=quotas(),
                mode="mock",
            )
        assert led.effective_counts()["QA-D1"] == 1


def test_f6_missing_content_fingerprint_rejected(tmp_path: Path) -> None:
    """F6：缺键、null、数字、非 SHA256 字符串都拒绝，不改写成 'None' 入账。"""
    base = {
        "batch_id": "NO-CONTENT-HASH",
        "state": "released",
        "dataset": "SEC-D1",
        "version": "1.0.0",
        "change_kind": "expand",
        "review": lg.mock_review("NO-CONTENT-HASH"),
        "units": [{"unit_id": "SEC-D1-0001", "dataset": "SEC-D1", "content_sha256": "0" * 64}],
    }
    with new_ledger(tmp_path) as led:
        missing = json.loads(json.dumps(base))
        del missing["units"][0]["content_sha256"]
        rejects = [
            missing,
            {**base, "units": [{**base["units"][0], "content_sha256": None}]},
            {**base, "units": [{**base["units"][0], "content_sha256": 123}]},
            {**base, "units": [{**base["units"][0], "content_sha256": "not-a-hash"}]},
            {**base, "units": [{**base["units"][0], "content_sha256": "A" * 64}]},
        ]
        for payload in rejects:
            with pytest.raises(lg.InvalidEntry):
                led.submit(lg.load_batch(payload), quotas=quotas(), mode="mock")
        with sqlite3.connect(led.path) as connection:
            rows = connection.execute("SELECT content_sha256 FROM unit_states").fetchall()
        assert rows == []


def test_f7_summary_is_a_consistent_snapshot(tmp_path: Path) -> None:
    """F7：并发写入时，一次汇总只来自一个已提交快照，不会拼出从未存在过的总数。"""
    path = tmp_path / "mixed_snapshot.sqlite"
    shared_quotas = quotas()
    with lg.Ledger(path) as reader, lg.Ledger(path) as writer:

        def make(
            batch_id: str, dataset: str, units: list[lg.UnitEntry], **kwargs: object
        ) -> lg.BatchRecord:
            params: dict[str, object] = {"review": lg.mock_review(batch_id)}
            params.update(kwargs)
            return lg.BatchRecord(
                batch_id=batch_id,
                state="released",
                dataset=dataset,
                version=str(params.pop("version", "1.0.0")),
                units=tuple(units),
                **params,  # type: ignore[arg-type]
            )

        writer.submit(
            make("initial-B", "QA-D3", lg.seed_units("QA-D3", 1, 1)),
            quotas=shared_quotas,
            mode="mock",
        )
        before = reader.effective_total()
        commits: list[int] = []
        triggered = False

        def trace(sql: str) -> None:
            nonlocal triggered
            # 在读取方执行第一条聚合时，由另一个连接完成两次真实提交：1 → 2 → 1。
            if not triggered and "unit_states" in sql and "COUNT(*)" in sql:
                triggered = True
                writer.submit(
                    make("add-A", "QA-D1", lg.seed_units("QA-D1", 1, 1)),
                    quotas=shared_quotas,
                    mode="mock",
                )
                commits.append(writer.effective_total())
                writer.submit(
                    make(
                        "retire-B",
                        "QA-D3",
                        [],
                        version="1.0.1",
                        previous_version="1.0.0",
                        change_kind="retire",
                        retire_unit_ids=("QA-D3-0001",),
                    ),
                    quotas=shared_quotas,
                    mode="mock",
                )
                commits.append(writer.effective_total())

        reader._connection.set_trace_callback(trace)
        mixed = reader.effective_counts()
        reader._connection.set_trace_callback(None)
        after = reader.effective_total()
        assert triggered
        assert commits == [2, 1]
        assert before == 1 and after == 1
        # 读取方看到的汇总必须等于其中某个真实已提交状态，不能是 0 这种从未存在的值。
        assert sum(mixed.values()) in (before, *commits)


def test_replay_revalidated_and_duplicate_returns_stored_receipt(tmp_path: Path) -> None:
    """补充观察：重放先校验；只改审核证据不算重试；同指纹重放返回首次证据。"""
    original = {
        "batch_id": "REPLAY",
        "state": "released",
        "dataset": "SEC-D1",
        "version": "1.0.0",
        "change_kind": "expand",
        "review": lg.mock_review("REPLAY"),
        "units": [{"unit_id": "SEC-D1-0001", "dataset": "SEC-D1", "content_sha256": "0" * 64}],
    }
    with new_ledger(tmp_path) as led:
        first = led.submit(lg.load_batch(original), quotas=quotas(), mode="mock")
        assert first.applied
        tampered = {**original, "unit_count": 99, "review": {"verified": False, "strategy": ""}}
        with pytest.raises(lg.InvalidEntry):
            led.submit(lg.load_batch(tampered), quotas=quotas(), mode="mock")
        review_only = {
            **original,
            "review": {**lg.mock_review("REPLAY"), "note": "另一份模拟证据"},
        }
        with pytest.raises(lg.LedgerConflict):
            led.submit(lg.load_batch(review_only), quotas=quotas(), mode="mock")
        again = led.submit(lg.load_batch(original), quotas=quotas(), mode="mock")
        assert again.reason == "same_batch_same_fingerprint"
        assert again.receipt["review"] == first.receipt["review"]
        assert again.receipt["replayed"] is True
        assert led.effective_total() == 1


def test_old_schema_ledger_refused(tmp_path: Path) -> None:
    """v1 账本（schema_version=1）不能被直接当正式账打开。"""
    path = tmp_path / "v1.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    with pytest.raises(lg.LedgerError):
        lg.Ledger(path)


# ================================================================ 二次复核剩余分支（R1/R2）回归
def test_r1_same_version_second_batch_rejected_and_snapshot_kept(tmp_path: Path) -> None:
    """R1 反例 A：同一版本第二个批次被拒绝，1.0.0 快照保持首批完整成员。"""
    with new_ledger(tmp_path) as led:
        led.submit(
            released("S1", "SEC-D1", "1.0.0", lg.seed_units("SEC-D1", 1, 2)),
            quotas=quotas(),
            mode="mock",
        )
        before = led.version_units("SEC-D1", "1.0.0")
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released("S2", "SEC-D1", "1.0.0", [lg.make_unit("SEC-D1", 3)]),
                quotas=quotas(),
                mode="mock",
            )
        after = led.version_units("SEC-D1", "1.0.0")
        assert [row["unit_id"] for row in after] == ["SEC-D1-0001", "SEC-D1-0002"]
        assert after == before
        assert effective_ids(led, "SEC-D1") == ["SEC-D1-0001", "SEC-D1-0002"]  # 无半批写入


def test_r1_historical_version_cannot_be_written_again(tmp_path: Path) -> None:
    """R1 反例 B：已有 1.1.0 时再向历史版本 1.0.0 写入被拒绝，旧快照不变。"""
    with new_ledger(tmp_path) as led:
        led.submit(
            released("O1", "SEC-D1", "1.0.0", lg.seed_units("SEC-D1", 1, 2)),
            quotas=quotas(),
            mode="mock",
        )
        led.submit(
            released(
                "O2",
                "SEC-D1",
                "1.1.0",
                [lg.make_unit("SEC-D1", 3)],
                previous_version="1.0.0",
                change_kind="expand",
            ),
            quotas=quotas(),
            mode="mock",
        )
        old_before = led.version_units("SEC-D1", "1.0.0")
        latest_before = led.version_units("SEC-D1", "1.1.0")
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released("O3", "SEC-D1", "1.0.0", [lg.make_unit("SEC-D1", 4)]),
                quotas=quotas(),
                mode="mock",
            )
        assert led.version_units("SEC-D1", "1.0.0") == old_before
        assert led.version_units("SEC-D1", "1.1.0") == latest_before
        assert led.current_version("SEC-D1") == "1.1.0"
        assert led.effective_counts()["SEC-D1"] == 3  # 下游没有凭空多出 0004


def test_r2_omitted_change_kind_cannot_bypass_public_replacement(tmp_path: Path) -> None:
    """R2 反例 C：PUBLIC 省略 change_kind 的替换被拒绝；已发布版本后续批次必须声明类型。"""
    with new_ledger(tmp_path) as led:
        led.submit(
            released("K0", "QA-D2", "1.0.0", [lg.make_unit("QA-D2", 1)]),
            quotas=quotas(),
            mode="mock",
        )
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "K1",
                    "QA-D2",
                    "1.0.1",
                    [lg.make_unit("QA-D2", 2)],
                    previous_version="1.0.0",
                    retire_unit_ids=("QA-D2-0001",),
                ),
                quotas=quotas(),
                mode="mock",
            )
        # PRIVATE 上省略类型同样不能放行：必须显式说明本次变更
        led.submit(
            released("K2", "SEC-D1", "1.0.0", [lg.make_unit("SEC-D1", 1)]),
            quotas=quotas(),
            mode="mock",
        )
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "K2b",
                    "SEC-D1",
                    "1.1.0",
                    [lg.make_unit("SEC-D1", 2)],
                    previous_version="1.0.0",
                ),
                quotas=quotas(),
                mode="mock",
            )
        assert effective_ids(led, "QA-D2") == ["QA-D2-0001"]
        assert effective_ids(led, "SEC-D1") == ["SEC-D1-0001"]
        assert led.current_version("SEC-D1") == "1.0.0"


def test_r2_expand_with_any_retirement_rejected(tmp_path: Path) -> None:
    """R2 反例 D：标为 expand 但携带退役（编号不重叠）也必须拒绝。"""
    with new_ledger(tmp_path) as led:
        led.submit(
            released("X0", "SEC-D1", "1.0.0", [lg.make_unit("SEC-D1", 1)]),
            quotas=quotas(),
            mode="mock",
        )
        with pytest.raises(lg.LedgerConflict):
            led.submit(
                released(
                    "X1",
                    "SEC-D1",
                    "1.1.0",
                    lg.seed_units("SEC-D1", 2, 2),
                    previous_version="1.0.0",
                    change_kind="expand",
                    retire_unit_ids=("SEC-D1-0001",),
                ),
                quotas=quotas(),
                mode="mock",
            )
        assert led.retired_units("SEC-D1") == []
        assert effective_ids(led, "SEC-D1") == ["SEC-D1-0001"]
        assert led.current_version("SEC-D1") == "1.0.0"
