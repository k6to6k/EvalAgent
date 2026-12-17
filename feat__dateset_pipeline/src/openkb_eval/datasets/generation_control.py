"""满额后的产出控制（任务 02，v4：按 v3 复核 V1～V6 与 v4 复核 W1～W3 返修）。

v4 复核 W1～W3：

- **W1 配对预留按真实需求**：另一侧按本次派发的对等数量累加预留（此前写死 1），
  该侧真实派发时恰好扣减，全部派发后不再保留；预留只认“仍需派发”的数量（交付目标 − 在途 − 待入账），
  计划取消/关闭、park 后同步收敛；``plan_view()`` 的 ``pair_reserved`` 与在途/待入账分开展示。
  v5 复核补充：本计划自己的预留不再计入本计划的容量扣减——两侧分批派发时同一计划能把自己的预留
  转换成真实在途（原先登记 ``own`` 占位导致两侧自锁，20 种交错顺序全部卡死）。
- **W2 原始回调身份与接收身份分离**：结算匹配到的真实指纹写入 ``results.used_sha256``，
  ``content_sha256`` 始终保留调用方原始上报值，无指纹上报在结算前后原样回调都保持幂等；
  改题号、改状态或改原始指纹仍报冲突。
- **W3 回执顺序**：派发记录显式保存 ``item_index``，同请求重放按其数值顺序恢复，
  不再从 ``attempt_id`` 字符串截取（12 条、9→10、99→100、不同计划名长度都无损）。

v3 复核 V1～V6 与更早 R1～R8 / F1～F10 的修复全部保留：

在 v2（F1～F10）的基础上的变化：

- **R1 配对不再私设预留**：配对派发前对两侧做同一时刻的可用性检查并把另一侧额度预留到事务结束，
  验证通过即释放；不写没有派发记录的 ``inflight``。两侧各自真实派发，回调/释放/结算照常。
- **R2 来源规则按目标数据集执行**：QA-D4C 无论写成 ``qa`` 还是 ``qa_derived`` 都必须带来自 QA-D1
  的有效来源题；类别组合不合法也会被拒绝。
- **R3/R4/R5 结算基于“接收事实”**：结果通过时必须带内容指纹（``content_sha256``）；``settle()``
  只认可台账**版本快照**中的接收记录——同一 ``(unit_id, content_sha256)``、首次入账版本号
  **晚于计划创建时**的版本、且该版本由计划创建之后的批次登记。这样：同一入账单元只能结算一次、
  计划创建前已有的单元不能冒充本次交付、入账后被合法退役的历史接收仍可结算。
  无法确认接收事实的结果标记 ``uncredited``，**不再占用预算**，也不再反复阻塞其他计划。
  ``release`` 只处理真正在途的尝试。
- **R6 请求身份**：``request_id`` 绑定的参数包含 dataset、count 与来源输入（``origin``）；
  重放回执与首次结构、类型完全一致。
- **R7 替换槽**：同一退役对象只有在“未回调且未释放”的派发中才被占用；失败/释放后可在尝试上限内重试。
  ``build_plan`` 的正确性判定不再把数据集名当题号。
- **R8 CLI**：``candidate_cap``、``origin``、``paired`` 等非法输入明确报错（exit 2），不放宽为默认值。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openkb_eval.datasets import ledger as lg

PLAN_STATES = ("open", "closed", "cancelled")
RESULT_STATES = ("passed", "failed", "rejected")
GENERATOR_CLASSES: tuple[str, ...] = ("qa", "qa_derived", "private_swap")
UNWIRED_DATASETS: frozenset[str] = frozenset(
    name for name in lg.DATASETS if name.startswith("SEC-")
)
PRIVATE_SWAP_DATASETS: frozenset[str] = (
    frozenset({"QA-D1", "QA-D2", "QA-D3", "QA-D4", "QA-D5", "QA-D6", "QA-D7"}) - lg.PUBLIC_DATASETS
)
# 已确认的推导关系（R2）：派生目标 → 唯一允许的来源集；按目标执行，与类别无关。
DERIVATION_SOURCES: dict[str, str] = {"QA-D4C": "QA-D1"}
# 已确认的成对交付目标：两侧必须同时可满足才派发。
PAIRED_TARGETS: tuple[frozenset[str], ...] = (frozenset({"QA-D4", "QA-D4C"}),)
MAX_DISPATCH_BATCH = 200
SCHEMA_VERSION = 5
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


# 计划创建时刻的单调计数（微秒）：台账批次时间只到秒，同一秒内先后也要能区分（R3）。
# 计数同时持久化在 meta.creation_seq，跨进程/重启也不会倒退。
def _created_stamp(connection: sqlite3.Connection) -> str:
    row = connection.execute("SELECT value FROM meta WHERE key = 'creation_seq'").fetchone()
    previous = int(row[0]) if row else 0
    current = max(time.time_ns() // 1000, previous + 1)
    connection.execute(
        "INSERT INTO meta(key, value) VALUES('creation_seq', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(current),),
    )
    return f"{current:020d}"


def _generator_problem(dataset: str, kind: str) -> str | None:
    if dataset in UNWIRED_DATASETS:
        return f"{dataset} 的生成器尚未接入（SEC 来源须走既有隔离流程），任何类别都不放行"
    if not dataset.startswith("QA-D"):
        return f"{dataset} 不是 QA 题集，没有可用的生成器"
    if kind == "qa_derived" and dataset not in DERIVATION_SOURCES:
        return f"{dataset} 没有已确认的派生来源，不能按 qa_derived 生成"
    if kind == "private_swap" and dataset not in PRIVATE_SWAP_DATASETS:
        return f"{dataset} 不是已确认可走等量换血的 PRIVATE 业务题集"
    return None


class ControlError(Exception):
    """控制层输入或状态不满足。"""


class UnknownDataset(ControlError):
    """不在 13 类之内。"""


class GeneratorUnavailable(ControlError):
    """该数据集/类别尚无接入的生成器。"""


class InvalidInput(ControlError):
    """预算、类别、来源、指纹或配对等输入不合法。"""


class StalePlan(ControlError):
    """计划的台账/配置引用已过期。"""


class PlanClosed(ControlError):
    """计划已关闭或取消。"""


class BudgetExhausted(ControlError):
    """余额或尝试预算不足。"""


class UnknownAttempt(ControlError):
    """回调/释放引用了本计划未派发过的尝试。"""


class CallbackConflict(ControlError):
    """同一 result_id 的重复回调内容不同。"""


class IdempotencyConflict(ControlError):
    """同一 request_id 的重试参数不同。"""


def _now() -> str:
    """ISO-8601 UTC，保留微秒：与台账时间戳同一精度，便于比较先后。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _sha(value: Any) -> str:
    return hashlib.sha256(_dumps(value).encode("utf-8")).hexdigest()


def _as_time(stamp: str) -> datetime:
    """解析 ISO-8601 时间（兼容旧秒级与新的微秒级时间戳）。"""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _age_seconds(stamp: str, now: str) -> float:
    return (_as_time(now) - _as_time(stamp)).total_seconds()


def _version_key(version: str) -> tuple[int, int, int]:
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


@dataclass(frozen=True)
class BatchPlan:
    """一个生成批次计划。

    ``targets``：数据集 → 类别（``qa`` / ``qa_derived`` / ``private_swap``）。
    ``origin``：来源集；QA-D4C 缺省为 QA-D1（按目标强制执行，见 R2）。
    ``paired``：成对目标，例如 ``(("QA-D4", "QA-D4C"),)``（R1）。
    """

    plan_id: str
    targets: dict[str, str]
    delivery_targets: dict[str, int]
    candidate_budget: dict[str, int] | None = None
    origin: dict[str, str] = field(default_factory=dict)
    retire_unit_ids: dict[str, tuple[str, ...]] = field(default_factory=dict)
    candidate_cap: int = 3
    paired: tuple[tuple[str, ...], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.plan_id, str) or not self.plan_id.strip():
            raise InvalidInput("plan_id 不能为空")
        if not self.targets:
            raise InvalidInput("计划至少指定一个目标数据集")
        if not isinstance(self.delivery_targets, dict):
            raise InvalidInput("delivery_targets 必须是 dataset → 整数")
        if self.origin is not None and not isinstance(self.origin, dict):
            raise InvalidInput("origin 必须是 dataset → 数据集 的对象")
        for dataset, kind in self.targets.items():
            if not isinstance(dataset, str) or dataset not in lg.DATASETS:
                raise UnknownDataset(f"未知数据集：{dataset!r}")
            if not isinstance(kind, str) or kind not in GENERATOR_CLASSES:
                raise GeneratorUnavailable(f"{dataset} 的类别 {kind!r} 尚无接入的生成器")
            problem = _generator_problem(dataset, kind)
            if problem is not None:
                raise GeneratorUnavailable(problem)
            if dataset in DERIVATION_SOURCES:
                declared = (self.origin or {}).get(dataset, DERIVATION_SOURCES[dataset])
                if declared != DERIVATION_SOURCES[dataset]:
                    raise InvalidInput(
                        f"{dataset} 的来源必须是 {DERIVATION_SOURCES[dataset]!r}"
                        f"（收到 {declared!r}）；配对对象不是推导来源"
                    )
            if kind == "private_swap":
                retired = self.retire_unit_ids.get(dataset, ())
                if not retired:
                    raise InvalidInput(f"{dataset} 的替换计划必须给出 retire_unit_ids")
                if len(set(retired)) != len(retired):
                    raise InvalidInput(f"{dataset} 的 retire_unit_ids 有重复")
            elif dataset in self.retire_unit_ids and self.retire_unit_ids[dataset]:
                raise InvalidInput(f"{dataset} 只有替换类目标才能退役既有单元")
            if dataset in self.retire_unit_ids:
                # 退役对象必须是非空字符串（存储恢复计划时按同一规则还原）
                for unit_id in self.retire_unit_ids[dataset]:
                    if not isinstance(unit_id, str) or not unit_id:
                        raise InvalidInput(f"{dataset} 的退役对象必须是非空字符串")
            delivery = self.delivery_targets.get(dataset)
            if type(delivery) is not int or delivery < 0:
                raise InvalidInput(f"{dataset} 的交付目标必须是非负整数")
            if kind == "private_swap" and delivery != len(self.retire_unit_ids[dataset]):
                raise InvalidInput(
                    f"{dataset} 等量替换的交付目标 {delivery} 与退役对象 "
                    f"{len(self.retire_unit_ids[dataset])} 不一致"
                )
        if type(self.candidate_cap) is not int or self.candidate_cap < 1:
            raise InvalidInput("candidate_cap 必须是正整数")
        for dataset, budget in (self.candidate_budget or {}).items():
            if dataset not in self.targets:
                raise InvalidInput(f"候选预算出现未声明的数据集：{dataset}")
            if type(budget) is not int or budget < 0:
                raise InvalidInput(f"{dataset} 的候选预算必须是非负整数")
        for group in self.paired:
            if len(set(group)) < 2 or any(item not in self.targets for item in group):
                raise InvalidInput(f"成对目标必须都是本计划声明的数据集：{group}")

    def candidates_for(self, dataset: str) -> int:
        if self.candidate_budget and dataset in self.candidate_budget:
            budget = self.candidate_budget[dataset]
        else:
            budget = self.delivery_targets[dataset] * self.candidate_cap
        return min(budget, self.delivery_targets[dataset] * self.candidate_cap)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    spec TEXT NOT NULL,
    spec_sha256 TEXT NOT NULL,
    ledger_digest TEXT NOT NULL,
    ledger_view TEXT NOT NULL,
    quotas_digest TEXT NOT NULL,
    balances TEXT NOT NULL,
    config_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_seq TEXT NOT NULL,
    baseline_versions TEXT NOT NULL,
    baseline_at TEXT NOT NULL,
    state TEXT NOT NULL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS plan_budgets (
    plan_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    kind TEXT NOT NULL,
    delivery INTEGER NOT NULL,
    candidates INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    reserved_delivery INTEGER NOT NULL DEFAULT 0,
    inflight INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (plan_id, dataset)
);
CREATE TABLE IF NOT EXISTS pair_reservations (
    plan_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'partner',
    count INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (plan_id, dataset, role)
);
CREATE TABLE IF NOT EXISTS dispatches (
    plan_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    request_group TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    dataset TEXT NOT NULL,
    kind TEXT NOT NULL,
    pair_group TEXT,
    origin TEXT,
    retire_unit_id TEXT,
    item_index INTEGER NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (plan_id, attempt_id),
    UNIQUE (plan_id, request_id)
);
CREATE TABLE IF NOT EXISTS results (
    result_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    state TEXT NOT NULL,
    unit_id TEXT,
    content_sha256 TEXT,
    used_sha256 TEXT,
    disposition TEXT NOT NULL,
    release_seq INTEGER,
    admission_key TEXT,
    credit_batch TEXT,
    credit_version TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS releases (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    plan_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    reason TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    event TEXT NOT NULL,
    plan_id TEXT,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_results_plan ON results(plan_id, dataset);
CREATE INDEX IF NOT EXISTS ix_dispatches_dataset ON dispatches(dataset);
"""


class LedgerSnapshot:
    """台账只读视图：余额、版本快照与接收事实都从这里取。"""

    def __init__(self, ledger: lg.Ledger, quotas: dict[str, int], *, config_version: str) -> None:
        if not isinstance(quotas, dict):
            raise InvalidInput("quotas 必须是 dataset → units 的映射")
        for name, value in quotas.items():
            if name not in lg.DATASETS:
                raise UnknownDataset(f"配额出现未知数据集：{name}")
            if type(value) is not int or value < 0:
                raise InvalidInput(f"配额 {name} 必须是非负整数")
        self.ledger = ledger
        self.quotas = dict(quotas)
        self.config_version = config_version

    def counts(self) -> dict[str, int]:
        return self.ledger.effective_counts()

    def current_units(self, dataset: str) -> dict[str, str]:
        return {
            str(row["unit_id"]): str(row["content_sha256"])
            for row in self.ledger.effective_units(dataset)
        }

    def versions(self, dataset: str) -> list[dict[str, Any]]:
        return self.ledger.versions(dataset)

    def baseline(self) -> dict[str, str | None]:
        """计划创建时各集的有效版本号（R3/R4 的接收事实基线）。"""
        result: dict[str, str | None] = {}
        for dataset in lg.DATASETS:
            versions = self.versions(dataset)
            result[dataset] = str(versions[-1]["version"]) if versions else None
        return result

    def history(self) -> list[dict[str, Any]]:
        return self.ledger.history()

    def version_units(self, dataset: str, version: str | None) -> dict[str, str]:
        if version is None:
            return {}
        return {
            str(row["unit_id"]): str(row["content_sha256"])
            for row in self.ledger.version_units(dataset, version)
        }

    def batch_units(self, batch_id: str) -> list[dict[str, Any]]:
        return self.ledger.batch_units(batch_id)

    def digest(self) -> dict[str, Any]:
        per_dataset = {}
        for dataset in lg.DATASETS:
            units = sorted(
                (str(row["unit_id"]), str(row["content_sha256"]))
                for row in self.ledger.effective_units(dataset)
            )
            per_dataset[dataset] = _sha(units)
        versions = {
            dataset: [
                [row["version"], len(self.ledger.version_units(dataset, str(row["version"])))]
                for row in self.versions(dataset)
            ]
            for dataset in lg.DATASETS
        }
        return {
            "mode": self.ledger.mode,
            "counts": self.counts(),
            "effective": per_dataset,
            "versions": _sha(versions),
        }

    def quotas_digest(self) -> str:
        return _sha({"datasets": self.quotas, "config_version": self.config_version})

    def last_version(self, dataset: str) -> tuple[str | None, datetime | None]:
        """当前版本号与登记时间（按版本号排序取最后一个）。"""
        rows = self.versions(dataset)
        if not rows:
            return None, None
        last = max(rows, key=lambda row: _version_key(str(row["version"])))
        return str(last["version"]), _as_time(str(last["created_at"]))

    def admissions_since(
        self, dataset: str, baseline_version: str | None, after: datetime | None
    ) -> list[dict[str, str]]:
        """计划创建之后的**真实接收事实**：批次明细里出现、且不在计划创建时已存在的内容指纹。

        - 只看计划创建后登记的版本（按解析后的 UTC 时间比较，兼容旧的秒级时间戳）；
        - 只取该版本批次明细（batch_units，或其继承来源批次的明细）中的单元，
          版本快照里的继承项不算新接收（V1）；
        - 同一单元被同号新内容修订时，新内容指纹属于真实接收，旧内容不算。
        """
        result: list[dict[str, str]] = []
        if after is None:
            return result
        baseline = self.version_units(dataset, baseline_version)
        for version_row in sorted(
            self.versions(dataset), key=lambda row: _version_key(str(row["version"]))
        ):
            if _as_time(str(version_row["created_at"])) <= after:
                continue
            version = str(version_row["version"])
            batch_id = str(version_row["batch_id"])
            base_version = version_row["previous_version"]
            units: dict[str, str] = dict(self.version_units(dataset, base_version))
            for unit in self.batch_units(batch_id):
                units[str(unit["unit_id"])] = str(unit["content_sha256"])
            for unit_id, content in units.items():
                if baseline.get(unit_id) == content:
                    continue  # 计划创建时已存在（含旧版本继承），不是本计划的新接收
                result.append(
                    {
                        "unit_id": unit_id,
                        "content_sha256": content,
                        "version": version,
                        "batch_id": batch_id,
                        "received_at": _as_time(str(version_row["created_at"])).isoformat(),
                    }
                )
        return result


def _pair_of(dataset: str, plan: BatchPlan) -> tuple[str, ...] | None:
    for group in plan.paired:
        if dataset in group:
            return tuple(group)
    return None


def _pair_shortfalls(
    plan: BatchPlan, group: tuple[str, ...], quotas: dict[str, int], counts: dict[str, int]
) -> list[str]:
    problems = []
    for member in group:
        need = plan.delivery_targets[member]
        available = quotas.get(member, 0) - counts.get(member, 0)
        if available < need:
            problems.append(f"{member} 余额 {available} < 成对交付目标 {need}")
    return problems


def build_plan(
    plan: BatchPlan,
    *,
    ledger: lg.Ledger,
    quotas: dict[str, int],
    config_version: str,
) -> dict[str, Any]:
    """创建计划前的首轮核算（不占用预算）。"""
    snapshot = LedgerSnapshot(ledger, quotas, config_version=config_version)
    counts = snapshot.counts()
    review: dict[str, Any] = {}
    for dataset, kind in plan.targets.items():
        problems: list[str] = []
        generator = _generator_problem(dataset, kind)
        if generator is not None:
            problems.append(generator)
        if dataset not in quotas:
            problems.append(f"{dataset} 未在配额配置中声明")
        if dataset in DERIVATION_SOURCES:
            source = DERIVATION_SOURCES[dataset]
            if not snapshot.current_units(source):
                problems.append(f"来源集 {source} 当前没有可用来源题")
            if source not in quotas:
                problems.append(f"来源集 {source} 未在配额中声明")
        if kind == "private_swap":
            settled = snapshot.current_units(dataset)
            missing = [uid for uid in plan.retire_unit_ids[dataset] if uid not in settled]
            if missing:
                problems.append(f"退役对象不在当前有效集合：{missing}")
        review[dataset] = {
            "kind": kind,
            "delivery_target": plan.delivery_targets[dataset],
            "candidate_budget": plan.candidates_for(dataset),
            "available": quotas.get(dataset, 0) - counts.get(dataset, 0),
            "executable": not problems,
            "problems": problems,
        }
    paired_review = []
    for group in plan.paired:
        shortfalls = _pair_shortfalls(plan, group, quotas, counts)
        paired_review.append(
            {"targets": list(group), "executable": not shortfalls, "problems": shortfalls}
        )
        if shortfalls:
            for member in group:
                review[member]["executable"] = False
                review[member]["problems"] = [*review[member]["problems"], *shortfalls]
    return {
        "plan_id": plan.plan_id,
        "mode": snapshot.ledger.mode,
        "ledger_digest": snapshot.digest(),
        "quotas_digest": snapshot.quotas_digest(),
        "config_version": config_version,
        "targets": review,
        "paired": paired_review,
    }


class GenerationControl:
    """计划、派发、结果回调、结算与释放的唯一写入口。"""

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5000) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(
            self.path, isolation_level=None, timeout=busy_timeout_ms / 1000
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode = WAL")
        try:
            current = self._connection.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
        except sqlite3.OperationalError:
            current = None
        if current is not None and str(current[0]) != str(SCHEMA_VERSION):
            raise ControlError(
                f"控制库 schema_version={current[0]}，只支持 {SCHEMA_VERSION}；"
                "旧控制库不能直接打开（v3 改变了结算与配对模型），请新建"
            )
        self._connection.executescript(SCHEMA_SQL)
        if current is None:
            self._connection.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),)
            )

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> GenerationControl:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        connection = self._connection
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        else:
            connection.execute("COMMIT")

    @staticmethod
    @contextmanager
    def _ledger_read(ledger: lg.Ledger) -> Iterator[None]:
        """取得控制写锁之后再读台账：只读事务给出一个一致快照（F3）。"""
        connection = ledger.open()
        if connection.in_transaction:
            yield
            return
        connection.execute("BEGIN")
        try:
            yield
        finally:
            connection.execute("COMMIT")

    def _event(
        self,
        connection: sqlite3.Connection,
        event: str,
        plan_id: str | None,
        detail: dict[str, Any],
    ) -> None:
        connection.execute(
            "INSERT INTO events(at, event, plan_id, detail) VALUES(?, ?, ?, ?)",
            (_now(), event, plan_id, _dumps(detail)),
        )

    # ------------------------------------------------------------------ 计划
    def create_plan(
        self,
        plan: BatchPlan,
        *,
        ledger: lg.Ledger,
        quotas: dict[str, int],
        config_version: str,
    ) -> dict[str, Any]:
        spec = {
            "plan_id": plan.plan_id,
            "targets": plan.targets,
            "delivery_targets": plan.delivery_targets,
            "candidate_budget": plan.candidate_budget,
            "origin": dict(plan.origin or {}),
            "retire_unit_ids": {k: list(v) for k, v in plan.retire_unit_ids.items()},
            "candidate_cap": plan.candidate_cap,
            "paired": [list(group) for group in plan.paired],
        }
        with self._tx() as connection:
            with self._ledger_read(ledger):
                snapshot = LedgerSnapshot(ledger, quotas, config_version=config_version)
                review = build_plan(
                    plan, ledger=ledger, quotas=quotas, config_version=config_version
                )
            # 台账读取结束（释放读锁）后再写控制库
            self._write_plan(connection, plan, spec, review, config_version, snapshot)
        return review

    def _write_plan(
        self,
        connection: sqlite3.Connection,
        plan: BatchPlan,
        spec: dict[str, Any],
        review: dict[str, Any],
        config_version: str,
        snapshot: LedgerSnapshot,
    ) -> None:
        # baseline_at：计划创建时刻（与台账时间同精度），用来区分“计划前已存在”的单元
        created_at = _now()
        existing = connection.execute(
            "SELECT spec_sha256 FROM plans WHERE plan_id = ?", (plan.plan_id,)
        ).fetchone()
        spec_sha = _sha(spec)
        if existing is not None:
            if str(existing["spec_sha256"]) != spec_sha:
                raise ControlError(f"计划 {plan.plan_id} 已存在且内容不同")
            return
        connection.execute(
            "INSERT INTO plans(plan_id, spec, spec_sha256, ledger_digest, ledger_view,"
            " quotas_digest, balances, config_version, created_at, created_seq,"
            " baseline_versions, baseline_at, state)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')",
            (
                plan.plan_id,
                _dumps(spec),
                spec_sha,
                _sha(review["ledger_digest"]),
                _dumps(review["ledger_digest"]),
                str(review["quotas_digest"]),
                _dumps(review["ledger_digest"]["counts"]),
                config_version,
                created_at,
                _created_stamp(connection),
                _dumps(snapshot.baseline()),
                created_at,
            ),
        )
        for dataset, kind in plan.targets.items():
            connection.execute(
                "INSERT INTO plan_budgets(plan_id, dataset, kind, delivery, candidates)"
                " VALUES(?, ?, ?, ?, ?)",
                (
                    plan.plan_id,
                    dataset,
                    kind,
                    plan.delivery_targets[dataset],
                    plan.candidates_for(dataset),
                ),
            )
        self._event(connection, "plan_created", plan.plan_id, review)

    def plan_spec(self, plan_id: str) -> dict[str, Any]:
        row = self._connection.execute(
            "SELECT spec FROM plans WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        if row is None:
            raise ControlError(f"计划不存在：{plan_id}")
        return dict(json.loads(str(row["spec"])))

    def plan_view(self, plan_id: str) -> dict[str, Any]:
        row = self._connection.execute(
            "SELECT * FROM plans WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        if row is None:
            raise ControlError(f"计划不存在：{plan_id}")
        held = {
            str(row["dataset"]): int(row["count"])
            for row in self._connection.execute(
                "SELECT dataset, SUM(count) AS count FROM pair_reservations"
                " WHERE plan_id = ? GROUP BY dataset",
                (plan_id,),
            )
        }
        budgets = {
            str(item["dataset"]): {
                "kind": item["kind"],
                "delivery": int(item["delivery"]),
                "candidates": int(item["candidates"]),
                "attempts": int(item["attempts"]),
                "remaining_attempts": max(int(item["candidates"]) - int(item["attempts"]), 0),
                "reserved_delivery": int(item["reserved_delivery"]),
                "inflight": int(item["inflight"]),
                # W1：配对为另一侧预留、尚未转换成真实派发的数量（与在途/待入账分开展示）
                "pair_reserved": held.get(str(item["dataset"]), 0),
            }
            for item in self._connection.execute(
                "SELECT * FROM plan_budgets WHERE plan_id = ? ORDER BY dataset", (plan_id,)
            )
        }
        return {
            "plan_id": plan_id,
            "state": row["state"],
            "created_at": row["created_at"],
            "closed_at": row["closed_at"],
            "config_version": row["config_version"],
            "spec": json.loads(str(row["spec"])),
            "ledger_digest": _sha(json.loads(str(row["ledger_view"]))),
            "ledger_view": json.loads(str(row["ledger_view"])),
            "baseline_versions": json.loads(str(row["baseline_versions"])),
            "baseline_at": row["baseline_at"],
            "quotas_digest": row["quotas_digest"],
            "budgets": budgets,
            "results": self.result_view(plan_id),
        }

    # ------------------------------------------------------------------ 占用核算
    def _occupied_other(self, connection: sqlite3.Connection, plan_id: str, dataset: str) -> int:
        """其他未关闭计划的真实占用：已派发未回调 + 已通过待入账 + 其配对为另一侧预留的数量（W1）。"""
        pending = int(
            connection.execute(
                "SELECT COUNT(*) FROM results r JOIN plans p ON p.plan_id = r.plan_id"
                " WHERE r.dataset = ? AND p.plan_id != ? AND r.disposition = 'pending_settlement'",
                (dataset, plan_id),
            ).fetchone()[0]
        )
        reserved = int(
            connection.execute(
                "SELECT COALESCE(SUM(r.count), 0) FROM pair_reservations r"
                " JOIN plans p ON p.plan_id = r.plan_id"
                " WHERE r.dataset = ? AND r.plan_id != ? AND p.state = 'open'"
                " AND r.role = 'partner'",
                (dataset, plan_id),
            ).fetchone()[0]
        )
        open_dispatches = int(
            connection.execute(
                "SELECT COUNT(*) FROM dispatches d JOIN plans p ON p.plan_id = d.plan_id"
                " WHERE d.dataset = ? AND p.plan_id != ? AND p.state = 'open'"
                " AND NOT EXISTS (SELECT 1 FROM results r WHERE r.result_id = d.attempt_id)"
                " AND NOT EXISTS (SELECT 1 FROM releases e"
                "   WHERE e.plan_id = d.plan_id AND e.attempt_id = d.attempt_id)",
                (dataset, plan_id),
            ).fetchone()[0]
        )
        return pending + open_dispatches + reserved

    def _check_capacity(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        dataset: str,
        need: int,
        quotas: dict[str, int],
        counts: dict[str, int],
        budget: sqlite3.Row,
        extra_occupied: int = 0,
    ) -> None:
        pending = int(budget["reserved_delivery"])
        inflight = int(budget["inflight"])
        target = int(budget["delivery"])
        if pending + inflight + need > target:
            raise BudgetExhausted(
                f"{dataset} 剩余交付目标 {target - pending - inflight}，本次需要 {need}"
            )
        # W1：本计划自己的配对预留不算他人占用——合法配对派发要能把预留转换成真实在途；
        # 同时预占留给非成对派发的空位（先占后扣），避免被本计划的非成对派发吃掉
        others = self._occupied_other(connection, plan_id, dataset) + extra_occupied
        available = quotas.get(dataset, 0) - counts.get(dataset, 0) - others - pending - inflight
        if available < need:
            raise BudgetExhausted(
                f"{dataset} 余额不足：配额 {quotas.get(dataset, 0)} − 有效 {counts.get(dataset, 0)}"
                f" − 其他在途/待入账 {others} − 本计划待入账 {pending} − 本计划在途 {inflight}"
                f" = {available}，本次需要 {need}"
            )

    # ------------------------------------------------------------------ 配对预留（W1，方案 A 修正版）
    @staticmethod
    def _pair_progress(
        connection: sqlite3.Connection, plan_id: str, dataset: str
    ) -> tuple[int, int]:
        """该集的有效（未释放、未挂起）派发数与该集已被取消/挂起的派发数。"""
        row = connection.execute(
            "SELECT COALESCE(SUM(CASE WHEN r.disposition = 'uncredited' THEN 1 ELSE 0 END), 0)"
            " AS dropped, COALESCE(SUM(CASE WHEN r.disposition = 'uncredited' THEN 0 ELSE 1 END), 0)"
            " AS alive FROM dispatches d"
            " LEFT JOIN results r ON r.result_id = d.attempt_id"
            " WHERE d.plan_id = ? AND d.dataset = ?"
            " AND NOT EXISTS (SELECT 1 FROM releases e"
            "   WHERE e.plan_id = d.plan_id AND e.attempt_id = d.attempt_id)",
            (plan_id, dataset),
        ).fetchone()
        return int(row["alive"]), int(row["dropped"])

    def _pair_remaining(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        dataset: str,
        targets: dict[str, int] | None = None,
    ) -> int:
        """该集仍需派发的数量：交付目标 − 有效在途 − 待入账。"""
        budget = connection.execute(
            "SELECT * FROM plan_budgets WHERE plan_id = ? AND dataset = ?", (plan_id, dataset)
        ).fetchone()
        delivery = int(budget["delivery"]) if budget is not None else 0
        if targets is not None:
            delivery = min(delivery, int(targets.get(dataset, delivery)))
        pending = int(budget["reserved_delivery"]) if budget is not None else 0
        inflight = int(budget["inflight"]) if budget is not None else 0
        return max(delivery - inflight - pending, 0)

    def _pair_room(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        dataset: str,
        quotas: dict[str, int],
        counts: dict[str, int],
    ) -> int:
        """该集可用空位：配额 − 有效 − 其他计划占用（含其预留）。

        本计划自己的在途/待入账不计入：与对侧是同一笔成对需求，由 _pair_reserve 的
        “派发后完整状态”统一处理（IR = max(本集, 同组其他集)），避免自锁或重复扣减。
        """
        others = self._occupied_other(connection, plan_id, dataset)
        return max(quotas.get(dataset, 0) - counts.get(dataset, 0) - others, 0)

    @staticmethod
    def _reserved(connection: sqlite3.Connection, plan_id: str, dataset: str) -> int:
        return int(
            connection.execute(
                "SELECT COALESCE(SUM(count), 0) FROM pair_reservations"
                " WHERE plan_id = ? AND dataset = ?",
                (plan_id, dataset),
            ).fetchone()[0]
        )

    def _pair_targets(
        self, connection: sqlite3.Connection, plan_id: str, group: tuple[str, ...]
    ) -> dict[str, int]:
        """等量配对的目标：取组内各侧交付目标的最小值（当前模拟用例即两侧等量）。"""
        targets: dict[str, int] = {}
        for member in group:
            budget = connection.execute(
                "SELECT delivery FROM plan_budgets WHERE plan_id = ? AND dataset = ?",
                (plan_id, member),
            ).fetchone()
            targets[member] = int(budget["delivery"]) if budget is not None else 0
        if targets:
            equal = min(targets.values())
            targets = {member: equal for member in group}
        return targets

    def _pair_set_reserved(
        self, connection: sqlite3.Connection, plan_id: str, dataset: str, value: int
    ) -> None:
        if value > 0:
            connection.execute(
                "INSERT INTO pair_reservations(plan_id, dataset, role, count, created_at)"
                " VALUES(?, ?, 'partner', ?, ?)"
                " ON CONFLICT(plan_id, dataset, role) DO UPDATE SET count = excluded.count,"
                " created_at = excluded.created_at",
                (plan_id, dataset, value, _now()),
            )
        else:
            connection.execute(
                "DELETE FROM pair_reservations WHERE plan_id = ? AND dataset = ?",
                (plan_id, dataset),
            )

    def _pair_required(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        group: tuple[str, ...],
        *,
        inflight_delta: dict[str, int] | None = None,
    ) -> tuple[dict[str, int], dict[str, int]]:
        """按“派发后的完整进度”给出两侧**必需**的预留与实际缺口（不做任何裁剪）。

        ``G = 有效在途 + 待入账 + Δ``；``R_required[d] = max(G[对侧] − G[d], 0)``；
        缺口 = ``R_required − 本侧交付目标之外的剩余``（>0 表示本侧已无可兑现的对等需求）。
        """
        delta = inflight_delta or {}
        targets = self._pair_targets(connection, plan_id, group)
        progress: dict[str, int] = {}
        headroom: dict[str, int] = {}
        for member in group:
            budget = connection.execute(
                "SELECT * FROM plan_budgets WHERE plan_id = ? AND dataset = ?",
                (plan_id, member),
            ).fetchone()
            progress[member] = (
                int(budget["inflight"]) + int(budget["reserved_delivery"]) + delta.get(member, 0)
            )
            delivery = min(int(budget["delivery"]), int(targets.get(member, 0)))
            headroom[member] = max(delivery - progress[member], 0)
        required: dict[str, int] = {}
        excess: dict[str, int] = {}
        for member in group:
            need = max(
                max(progress[other] for other in group if other != member) - progress[member], 0
            )
            required[member] = need
            excess[member] = max(need - headroom[member], 0)
        return required, excess

    def _pair_reserve(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        group: tuple[str, ...],
        *,
        inflight_delta: dict[str, int] | None = None,
        quotas: dict[str, int],
        counts: dict[str, int],
    ) -> dict[str, int]:
        """两侧必需预留（F2）：不裁剪；能否落地由 dispatch 的整体校验决定。"""
        required, _ = self._pair_required(connection, plan_id, group, inflight_delta=inflight_delta)
        return required

    def _pair_apply(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        plan: BatchPlan | None,
        *,
        quotas: dict[str, int],
        counts: dict[str, int],
        inflight_delta: dict[str, int] | None = None,
    ) -> None:
        """把必需预留精确写回（覆盖写，不叠加；0 即删除）。"""
        if plan is None:
            return
        for group in plan.paired:
            values = self._pair_reserve(
                connection,
                plan_id,
                tuple(group),
                inflight_delta=inflight_delta,
                quotas=quotas,
                counts=counts,
            )
            for member, value in values.items():
                self._pair_set_reserved(connection, plan_id, member, value)

    def _pair_resync_delivery(self, connection: sqlite3.Connection, plan_id: str) -> None:
        """生命周期事件后按本计划两侧的有效进度重建预留（F3）。

        只看本计划自己的在途/待入账，不涉及其他计划的预留；失败、挂起、释放后的派发
        已从有效进度中消失，预留随之收缩，否则会继续挡住其他计划。
        """
        row = connection.execute("SELECT spec FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
        if row is None:
            return
        plan = _as_plan(plan_id, dict(json.loads(str(row["spec"]))))
        for group in plan.paired:
            values = self._pair_reserve(connection, plan_id, tuple(group), quotas={}, counts={})
            for member, value in values.items():
                self._pair_set_reserved(connection, plan_id, member, value)

    # ------------------------------------------------------------------ 派发
    def dispatch(
        self,
        plan_id: str,
        *,
        dataset: str,
        count: int,
        ledger: lg.Ledger,
        quotas: dict[str, int],
        config_version: str,
        request_id: str | None = None,
        attempt_origin: Callable[[str, int], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """派发 ``count`` 个生成任务；``request_id`` 必填（回执丢失后的幂等重试，R6）。"""
        if type(count) is not int or not 1 <= count <= MAX_DISPATCH_BATCH:
            raise InvalidInput(f"派发数量必须是 1～{MAX_DISPATCH_BATCH} 之间的正整数")
        if not isinstance(request_id, str) or not request_id.strip():
            raise InvalidInput("派发必须提供 request_id（用于回执丢失后的幂等重试）")
        # R6：来源输入属于请求身份——在进入事务前先取本次调用的来源参数并校验格式
        call_origin = self._collect_origin(
            dataset, count, request_id, attempt_origin, plan_id=plan_id, plan=None
        )
        with self._tx() as connection:
            with self._ledger_read(ledger):
                snapshot = LedgerSnapshot(ledger, quotas, config_version=config_version)
                digest = snapshot.digest()
                counts = snapshot.counts()
                units = {ds: snapshot.current_units(ds) for ds in lg.DATASETS}
            plan_row = connection.execute(
                "SELECT * FROM plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            if plan_row is None:
                raise ControlError(f"计划不存在：{plan_id}")
            spec = dict(json.loads(str(plan_row["spec"])))
            plan_obj = _as_plan(plan_id, spec)
            call_origin = self._collect_origin(
                dataset, count, request_id, attempt_origin, plan_id=plan_id, plan=plan_obj
            )
            previous = connection.execute(
                "SELECT * FROM dispatches WHERE plan_id = ? AND request_group = ?",
                (plan_id, request_id),
            ).fetchone()
            if previous is not None:
                # R6：dataset/count/来源输入都是请求身份的一部分（包括派发后才有的确定性来源展开）
                stored = [
                    json.loads(str(row["origin"] or "{}"))
                    for row in connection.execute(
                        "SELECT origin FROM dispatches WHERE plan_id = ? AND request_group = ?"
                        " ORDER BY attempt_id",
                        (plan_id, request_id),
                    )
                ]
                # 首次是“来源输入”还是“确定性展开”都以本次调用可算出来的为准：
                # 若首次派发已有来源记录，就要求本次来源与之完全一致；否则用本次调用参数计算。
                if stored and any(stored):
                    request_sha = _sha(
                        {"dataset": dataset, "count": count, "origin": self._origin_key(stored)}
                    )
                    current_sha = _sha(
                        {
                            "dataset": dataset,
                            "count": count,
                            "origin": self._origin_key(call_origin),
                        }
                    )
                    if current_sha != request_sha:
                        raise IdempotencyConflict(
                            f"request_id {request_id} 的来源输入与首次派发不一致"
                        )
                else:
                    request_sha = _sha(
                        {
                            "dataset": dataset,
                            "count": count,
                            "origin": self._origin_key(call_origin),
                        }
                    )
                if str(previous["request_sha256"]) != request_sha:
                    raise IdempotencyConflict(f"request_id {request_id} 已用于不同参数的派发")
                # W3：同请求内按显式数值序号恢复原始顺序（1…12、9→10、99→100），
                # 不再从 attempt_id 字符串截取，也不受计划名长短影响
                attempts = [
                    _render_attempt(connection, row)
                    for row in connection.execute(
                        "SELECT * FROM dispatches WHERE plan_id = ? AND request_group = ?"
                        " ORDER BY item_index, attempt_id",
                        (plan_id, request_id),
                    )
                ]
                return {
                    "plan_id": plan_id,
                    "dataset": dataset,
                    "request_id": request_id,
                    "replayed": True,
                    "dispatched": attempts,
                }
            if plan_row["state"] != "open":
                raise PlanClosed(f"计划 {plan_id} 已{plan_row['state']}")
            budget = connection.execute(
                "SELECT * FROM plan_budgets WHERE plan_id = ? AND dataset = ?",
                (plan_id, dataset),
            ).fetchone()
            if budget is None:
                raise InvalidInput(f"计划 {plan_id} 没有 {dataset} 的派发目标")
            if str(plan_row["ledger_digest"]) != _sha(digest):
                raise StalePlan(f"台账已变化（{dataset}），计划 {plan_id} 需重新核算")
            if str(plan_row["quotas_digest"]) != snapshot.quotas_digest():
                raise StalePlan(f"配置已变化（{config_version}），计划 {plan_id} 需重新核算")
            kind = str(budget["kind"])
            self._pair_apply(connection, plan_id, plan_obj, quotas=quotas, counts=counts)
            attempts_used = int(budget["attempts"])
            if attempts_used + count > int(budget["candidates"]):
                raise BudgetExhausted(
                    f"{dataset} 尝试预算已用 {attempts_used}/{budget['candidates']}"
                )
            # R2：来源规则按目标数据集执行（与类别无关）
            origins: list[dict[str, Any]] = []
            if dataset in DERIVATION_SOURCES:
                if attempt_origin is None:
                    raise InvalidInput(
                        f"{dataset} 必须提供来自 {DERIVATION_SOURCES[dataset]} 的来源题"
                    )
                for index in range(count):
                    ref = dict(attempt_origin(f"{plan_id}#{dataset}#pending{index}", index))
                    self._check_origin(dataset, ref, units)
                    origins.append(ref)
            group = _pair_of(dataset, plan_obj)
            planned: dict[str, int] = {}
            if group is not None:
                # R1/W1（方案 A）：在同一份受保护视图里先算“派发后的 I、P、R”，再检查两侧。
                # 名额不足整笔拒绝；不裁剪其他计划已持有的预留。
                problems = _pair_shortfalls(plan_obj, group, quotas, counts)
                # F2：先算“派发后完整进度”下两侧**必需**的预留（不裁剪），再对每一侧
                # 统一检查 C + 其他计划(I+P+R) + 本计划(I'+P'+R_required) ≤ Q。
                # 任一侧不满足 → 整笔拒绝：不派题、不消耗尝试、不改动任何已有预留。
                planned, excess = self._pair_required(
                    connection, plan_id, tuple(group), inflight_delta={dataset: count}
                )
                progress: dict[str, int] = {}
                for member in group:
                    row = connection.execute(
                        "SELECT inflight, reserved_delivery FROM plan_budgets"
                        " WHERE plan_id = ? AND dataset = ?",
                        (plan_id, member),
                    ).fetchone()
                    progress[member] = int(row["inflight"]) + int(row["reserved_delivery"])
                    if member == dataset:
                        progress[member] += count
                    if excess.get(member, 0) > 0:
                        problems.append(
                            f"配对成对目标 {member} 需保留 {planned[member]}，"
                            f"但本侧仅剩 {planned[member] - excess[member]} 个交付名额"
                        )
                for member in group:
                    others = self._occupied_other(connection, plan_id, member)
                    total = (
                        int(counts.get(member, 0))
                        + others
                        + progress[member]
                        + planned.get(member, 0)
                    )
                    if total > quotas.get(member, 0):
                        problems.append(
                            f"配对成对目标 {member} 派发后占用 {total} 超过配额 "
                            f"{quotas.get(member, 0)}"
                        )
                if problems:
                    raise BudgetExhausted("配对目标不能同时满足：" + "；".join(problems))
            mapping: list[str] = []
            if kind == "private_swap":
                # V4：退役槽只在“明确释放”后归还（失败回调也需 release；通过待入账继续持有）
                if int(budget["reserved_delivery"]) + int(budget["inflight"]) + count > int(
                    budget["delivery"]
                ):
                    raise BudgetExhausted(
                        f"{dataset} 替换候选已占交付目标 "
                        f"{int(budget['inflight']) + int(budget['reserved_delivery'])}"
                        f"/{budget['delivery']}，本次需要 {count}"
                    )
                busy_slots = {
                    str(row["retire_unit_id"])
                    for row in connection.execute(
                        "SELECT d.retire_unit_id FROM dispatches d"
                        " WHERE d.plan_id = ? AND d.dataset = ? AND d.retire_unit_id IS NOT NULL"
                        " AND NOT EXISTS (SELECT 1 FROM releases e"
                        "   WHERE e.plan_id = d.plan_id AND e.attempt_id = d.attempt_id)",
                        (plan_id, dataset),
                    )
                }
                retired = list(spec["retire_unit_ids"][dataset])
                available_slots = [uid for uid in retired if uid not in busy_slots]
                missing = [uid for uid in available_slots if uid not in units[dataset]]
                if missing:
                    raise InvalidInput(f"{dataset} 的退役对象不在当前有效集合：{missing}")
                if len(available_slots) < count:
                    raise InvalidInput(f"{dataset} 可用的退役对象只剩 {len(available_slots)} 个")
                mapping = available_slots[:count]
            else:
                self._check_capacity(connection, plan_id, dataset, count, quotas, counts, budget)
            dispatches = []
            seq_start = int(
                connection.execute(
                    "SELECT COALESCE(MAX(CAST(SUBSTR(attempt_id, LENGTH(?) + 2) AS INTEGER)), 0)"
                    " FROM dispatches WHERE plan_id = ? AND dataset = ?",
                    (f"{plan_id}#{dataset}", plan_id, dataset),
                ).fetchone()[0]
            )
            request_sha = _sha(
                {
                    "dataset": dataset,
                    "count": count,
                    "origin": self._origin_key(origins or call_origin),
                }
            )
            for index in range(count):
                attempt_id = f"{plan_id}#{dataset}#{seq_start + index + 1}"
                origin_ref = origins[index] if origins else {}
                connection.execute(
                    "INSERT INTO dispatches(plan_id, attempt_id, request_id, request_group,"
                    " request_sha256, dataset, kind, pair_group, origin, retire_unit_id,"
                    " item_index, at)"
                    " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        plan_id,
                        attempt_id,
                        f"{request_id}:{index + 1}",
                        request_id,
                        request_sha,
                        dataset,
                        kind,
                        _dumps(list(group)) if group else None,
                        _dumps(origin_ref),
                        mapping[index] if mapping else None,
                        index,
                        _now(),
                    ),
                )
                dispatches.append(
                    {
                        "attempt_id": attempt_id,
                        "dataset": dataset,
                        "kind": kind,
                        "pair_group": list(group) if group else None,
                        "origin": origin_ref,
                        "retire_unit_id": mapping[index] if mapping else None,
                    }
                )
            connection.execute(
                "UPDATE plan_budgets SET inflight = inflight + ?, attempts = attempts + ?"
                " WHERE plan_id = ? AND dataset = ?",
                (count, count, plan_id, dataset),
            )
            # W1（方案 A）：行已写好，按“派发后的完整状态”精确重写本计划两侧预留
            # （覆盖写，不叠加；只动本计划自己的行）
            self._pair_apply(connection, plan_id, plan_obj, quotas=quotas, counts=counts)
            self._event(
                connection,
                "dispatched",
                plan_id,
                {
                    "dataset": dataset,
                    "count": count,
                    "request_id": request_id,
                    "attempts": dispatches,
                },
            )
        return {
            "plan_id": plan_id,
            "dataset": dataset,
            "request_id": request_id,
            "replayed": False,
            "dispatched": dispatches,
        }

    @staticmethod
    def _collect_origin(
        dataset: str,
        count: int,
        request_id: str,
        attempt_origin: Callable[[str, int], dict[str, Any]] | None,
        *,
        plan_id: str,
        plan: BatchPlan | None,
    ) -> list[dict[str, Any]]:
        """本次请求的来源参数（确定性），作为请求身份的一部分（R6）。"""
        del plan
        if dataset not in DERIVATION_SOURCES or attempt_origin is None:
            return []
        return [
            dict(attempt_origin(f"{plan_id}#{dataset}#pending{index}", index))
            for index in range(count)
        ]

    @staticmethod
    def _origin_key(origins: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """来源参数只保留任务含义相关的字段（来源题与指纹），并按来源题排序。

        V6：同一请求内的来源顺序属于回执顺序，不影响请求身份；序号字段不参与比较。
        """
        keys = [
            {key: value for key, value in origin.items() if key not in ("attempt", "index")}
            for origin in origins
            if origin
        ]
        return sorted(keys, key=lambda item: str(item.get("unit_id", "")))

    @staticmethod
    def _planned_origin(
        plan_obj: BatchPlan, dataset: str, attempt_origin: Callable[..., object] | None
    ) -> Any:
        if dataset not in DERIVATION_SOURCES:
            return None
        return DERIVATION_SOURCES[dataset] if attempt_origin is not None else None

    @staticmethod
    def _check_origin(
        dataset: str, origin_ref: dict[str, Any], units: dict[str, dict[str, str]]
    ) -> None:
        """R2：来源必须存在、属于声明来源集、指纹一致或未提供。"""
        source = DERIVATION_SOURCES[dataset]
        unit_id = origin_ref.get("unit_id")
        if not isinstance(unit_id, str) or not unit_id:
            raise InvalidInput(f"{dataset} 的派生任务必须带来源题 unit_id")
        if not unit_id.startswith(source + "-"):
            raise InvalidInput(
                f"{dataset} 的来源必须是 {source} 的题（收到 {unit_id}）；"
                "D4 是配对对象，不是 D4C 的推导来源"
            )
        if unit_id not in units.get(source, {}):
            raise InvalidInput(f"{dataset} 的来源题 {unit_id} 不在 {source} 当前有效集合中")
        claim = origin_ref.get("content_sha256")
        if claim is not None and claim != units[source][unit_id]:
            raise InvalidInput(f"{source} 来源题 {unit_id} 的内容指纹与台账不一致")

    # ------------------------------------------------------------------ 回调 / 释放 / 结算 / 取消
    def report_result(
        self,
        plan_id: str,
        *,
        result_id: str,
        dataset: str,
        state: str,
        unit_id: str | None = None,
        content_sha256: str | None = None,
    ) -> dict[str, Any]:
        """登记结果。``passed`` 必须给出候选 ``unit_id``；``content_sha256`` 可选，
        给出时用于与任务 01 的接收记录核对（R3：没有指纹的接收记录不会被结算）。"""
        if state not in RESULT_STATES:
            raise InvalidInput(f"结果状态只支持 {list(RESULT_STATES)}")
        if state == "passed":
            if not isinstance(unit_id, str) or not unit_id:
                raise InvalidInput("通过的结果必须给出候选 unit_id")
            if content_sha256 is not None and (
                not isinstance(content_sha256, str) or SHA256_RE.fullmatch(content_sha256) is None
            ):
                raise InvalidInput("候选内容指纹 content_sha256 必须是小写 64 位 SHA256")
        with self._tx() as connection:
            plan_row = connection.execute(
                "SELECT state FROM plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            if plan_row is None:
                raise ControlError(f"计划不存在：{plan_id}")
            attempt = connection.execute(
                "SELECT * FROM dispatches WHERE plan_id = ? AND attempt_id = ?",
                (plan_id, result_id),
            ).fetchone()
            if attempt is None:
                raise UnknownAttempt(f"结果 {result_id} 不是计划 {plan_id} 派发过的尝试")
            if str(attempt["dataset"]) != dataset:
                raise InvalidInput(
                    f"结果 {result_id} 的派发数据集是 {attempt['dataset']}，不是 {dataset}"
                )
            existing = connection.execute(
                "SELECT * FROM results WHERE result_id = ?", (result_id,)
            ).fetchone()
            if existing is not None and str(existing["disposition"]) == "handled":
                return {
                    "result_id": result_id,
                    "disposition": "late_after_release",
                    "repeated": True,
                }
            if (
                existing is not None
                and str(existing["disposition"]) == "released"
                and (existing["state"] or "") == "inflight"
            ):
                # 释放占位：真实结果到达时保留序号，只更新结果内容（迟到结果不复活占用）
                connection.execute(
                    "UPDATE results SET state = ?, unit_id = ?, content_sha256 = ?,"
                    " disposition = 'handled', at = ? WHERE result_id = ?",
                    (state, unit_id, content_sha256, _now(), result_id),
                )
                return {
                    "result_id": result_id,
                    "disposition": "late_after_release",
                    "repeated": False,
                }
            if existing is not None:
                # W2：幂等比较只用调用方原始上报的身份；结算匹配到的真实指纹记在 used_sha256，
                # 不参与比较（否则原样回调会被误判为改参）。
                reported = existing["content_sha256"] or None
                same = (
                    str(existing["state"]) == state
                    and str(existing["dataset"]) == dataset
                    and (existing["unit_id"] or None) == (unit_id or None)
                    and reported == (content_sha256 or None)
                )
                if same:
                    return {
                        "result_id": result_id,
                        "disposition": existing["disposition"],
                        "repeated": True,
                    }
                raise CallbackConflict(f"结果 {result_id} 已登记，重放内容不同")
            released = connection.execute(
                "SELECT 1 FROM releases WHERE plan_id = ? AND attempt_id = ?",
                (plan_id, result_id),
            ).fetchone()
            if released is not None:
                connection.execute(
                    "INSERT INTO results(result_id, plan_id, dataset, state, unit_id,"
                    " content_sha256, used_sha256, disposition, at) VALUES(?, ?, ?, ?, ?, ?, ?,"
                    " 'late_after_release', ?)",
                    (result_id, plan_id, dataset, state, unit_id, content_sha256, None, _now()),
                )
                self._event(
                    connection,
                    "late_result_ignored",
                    plan_id,
                    {"result_id": result_id, "state": state},
                )
                return {
                    "result_id": result_id,
                    "disposition": "late_after_release",
                    "repeated": False,
                }
            plan_state = str(plan_row["state"])
            if plan_state != "open":
                disposition = "ignored_closed"
            elif state == "passed":
                disposition = "pending_settlement"
            else:
                disposition = "released"
            connection.execute(
                "INSERT INTO results(result_id, plan_id, dataset, state, unit_id, content_sha256,"
                " used_sha256, disposition, at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result_id,
                    plan_id,
                    dataset,
                    state,
                    unit_id,
                    content_sha256,
                    None,
                    disposition,
                    _now(),
                ),
            )
            if disposition == "pending_settlement":
                connection.execute(
                    "UPDATE plan_budgets SET inflight = MAX(inflight - 1, 0),"
                    " reserved_delivery = reserved_delivery + 1"
                    " WHERE plan_id = ? AND dataset = ?",
                    (plan_id, dataset),
                )
            elif disposition == "released":
                # 失败/拒绝：结果为终态，该次尝试的在途占用按真实尝试释放（R5）
                self._release_in_tx(
                    connection, plan_id, dataset, attempt_id=result_id, reason=f"result:{state}"
                )
                self._event(
                    connection,
                    "result_discarded",
                    plan_id,
                    {"result_id": result_id, "state": state},
                )
            self._event(
                connection,
                "result_reported",
                plan_id,
                {"result_id": result_id, "state": state, "disposition": disposition},
            )
        return {"result_id": result_id, "disposition": disposition, "repeated": False}

    @staticmethod
    def _next_release(connection: sqlite3.Connection) -> int:
        row = connection.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM releases").fetchone()
        return int(row[0])

    @staticmethod
    def _repair_placeholders(connection: sqlite3.Connection, plan_id: str, dataset: str) -> None:
        """释放占位若已被真实结果认领，就移除占位行，避免占用计数与真实尝试状态不一致。"""
        placeholders = connection.execute(
            "SELECT result_id, release_seq FROM results WHERE plan_id = ? AND dataset = ?"
            " AND disposition = 'released' AND state = 'inflight'",
            (plan_id, dataset),
        ).fetchall()
        for placeholder in placeholders:
            hit = connection.execute(
                "SELECT 1 FROM results WHERE result_id = ? AND disposition != 'released'",
                (str(placeholder["result_id"]),),
            ).fetchone()
            if hit is not None:
                connection.execute(
                    "DELETE FROM results WHERE result_id = ? AND disposition = 'released'",
                    (str(placeholder["result_id"]),),
                )

    def _release_in_tx(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        dataset: str,
        *,
        attempt_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """只释放仍实际持有在途的尝试（R5/V3）。

        - 已结算 / 待入账 / 已挂起 / 已释放 → 拒绝或幂等，绝不减少汇总；
        - 未回调在途、或已回调失败/拒绝且尚未释放 → 释放该尝试；
        - 退出时在途占用 = 未回调且未释放的尝试数（与真实尝试一一对应）。
        """
        attempt = connection.execute(
            "SELECT dataset FROM dispatches WHERE plan_id = ? AND attempt_id = ?",
            (plan_id, attempt_id),
        ).fetchone()
        if attempt is None:
            raise UnknownAttempt(f"释放的尝试 {attempt_id} 不是计划 {plan_id} 派发过的")
        if str(attempt["dataset"]) != dataset:
            raise InvalidInput(f"尝试 {attempt_id} 属于 {attempt['dataset']}，不是 {dataset}")
        state_row = connection.execute(
            "SELECT state, disposition FROM results WHERE result_id = ?", (attempt_id,)
        ).fetchone()
        if state_row is not None:
            disposition = str(state_row["disposition"])
            if disposition == "pending_settlement":
                raise InvalidInput(f"尝试 {attempt_id} 已通过待入账，应使用 settle 结算")
            if disposition == "settled":
                raise InvalidInput(f"尝试 {attempt_id} 已结算，不能再释放")
            if disposition == "uncredited":
                raise InvalidInput(f"尝试 {attempt_id} 已挂起，不再持有在途，不能释放")
            if disposition == "ignored_closed":
                raise PlanClosed(f"尝试 {attempt_id} 所属计划已关闭")
        released = connection.execute(
            "SELECT 1 FROM releases WHERE plan_id = ? AND attempt_id = ?", (plan_id, attempt_id)
        ).fetchone()
        if released is not None:
            return {
                "plan_id": plan_id,
                "attempt_id": attempt_id,
                "released": False,
                "repeated": True,
            }
        sequence = self._next_release(connection)
        connection.execute(
            "INSERT INTO releases(seq, event_id, plan_id, attempt_id, dataset, reason, at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?)",
            (sequence, attempt_id, plan_id, attempt_id, dataset, reason, _now()),
        )
        self._repair_placeholders(connection, plan_id, dataset)
        connection.execute(
            "UPDATE plan_budgets SET inflight = ("
            " SELECT COUNT(*) FROM dispatches d WHERE d.plan_id = ? AND d.dataset = ?"
            " AND NOT EXISTS (SELECT 1 FROM results r WHERE r.result_id = d.attempt_id)"
            " AND NOT EXISTS (SELECT 1 FROM releases e"
            "   WHERE e.plan_id = d.plan_id AND e.attempt_id = d.attempt_id))"
            " WHERE plan_id = ? AND dataset = ?",
            (plan_id, dataset, plan_id, dataset),
        )
        # F3：在途已重算完成后再按两侧有效进度重建本计划预留
        self._pair_resync_delivery(connection, plan_id)
        return {"plan_id": plan_id, "attempt_id": attempt_id, "released": True, "repeated": False}

    def release(
        self,
        plan_id: str,
        *,
        attempt_id: str | None = None,
        event_id: str | None = None,
        dataset: str,
        reason: str = "failed",
    ) -> dict[str, Any]:
        key = attempt_id or event_id
        if not isinstance(key, str) or not key:
            raise InvalidInput("释放必须给出 attempt_id（派发返回的 attempt_id）")
        with self._tx() as connection:
            plan_row = connection.execute(
                "SELECT state FROM plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            if plan_row is None:
                raise ControlError(f"计划不存在：{plan_id}")
            if str(plan_row["state"]) != "open":
                raise PlanClosed(f"计划 {plan_id} 已{plan_row['state']}")
            result = self._release_in_tx(
                connection, plan_id, dataset, attempt_id=key, reason=reason
            )
            self._event(connection, "released", plan_id, {"attempt_id": key, "reason": reason})
        return result

    def settle(
        self, plan_id: str, *, ledger: lg.Ledger, dataset: str | None = None
    ) -> dict[str, Any]:
        """按真实接收事实结算（R3/R4/V1/V2）。

        - 接收事实 = 计划创建后批次明细里真正新增/修订的 (unit_id, content_sha256)，
          版本快照中的继承项不算（V1）；
        - 每个接收事实有统一身份 ``(dataset, unit_id, 真实指纹)``，跨计划、跨有无指纹共享（V2）；
        - 无指纹的结果只有在“计划后该单元只有唯一新内容”时才匹配到那条事实；
        - 尚未出现接收事实的结果保持待入账，由 ``park`` 在窗口后挂起。
        """
        with self._tx() as connection, self._ledger_read(ledger):
            plan_row = connection.execute(
                "SELECT * FROM plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            if plan_row is None:
                raise ControlError(f"计划不存在：{plan_id}")
            baseline = json.loads(str(plan_row["baseline_versions"]))
            baseline_at = _as_time(str(plan_row["baseline_at"]))
            snapshot = LedgerSnapshot(ledger, {}, config_version="")
            sql = "SELECT * FROM results WHERE plan_id = ? AND disposition = 'pending_settlement'"
            args: list[Any] = [plan_id]
            if dataset is not None:
                sql += " AND dataset = ?"
                args.append(dataset)
            rows = connection.execute(sql + " ORDER BY at, result_id", args).fetchall()
            admissions: dict[str, list[dict[str, str]]] = {}
            credited: set[str] = {
                str(row["admission_key"])
                for row in connection.execute(
                    "SELECT admission_key FROM results WHERE disposition = 'settled'"
                    " AND admission_key IS NOT NULL"
                )
            }
            settled: list[dict[str, str]] = []
            uncredited: list[str] = []
            for row in rows:
                name = str(row["dataset"])
                if name not in admissions:
                    admissions[name] = snapshot.admissions_since(
                        name, baseline.get(name), baseline_at
                    )
                match = self._match_admission(
                    admissions, name, row["unit_id"], row["content_sha256"]
                )
                if match is None:
                    continue  # 接收事实尚未出现：留给 park 窗口
                unit_id = match["unit_id"]
                entry = f"{name}|{unit_id}|{match['content_sha256']}"
                if entry in credited:
                    disposition = "uncredited"
                else:
                    disposition = "settled"
                    credited.add(entry)
                    # W2：匹配到的真实指纹只记在 used_sha256 与 admission_key 上，
                    # content_sha256 始终保留调用方原始上报值（未上报就保持为空）
                    connection.execute(
                        "UPDATE results SET disposition = 'settled', admission_key = ?,"
                        " used_sha256 = ?, credit_version = ?, credit_batch = ?"
                        " WHERE result_id = ?",
                        (
                            entry,
                            match["content_sha256"],
                            match["version"],
                            match["batch_id"],
                            str(row["result_id"]),
                        ),
                    )
                    connection.execute(
                        "UPDATE plan_budgets SET reserved_delivery = MAX(reserved_delivery - 1, 0)"
                        " WHERE plan_id = ? AND dataset = ?",
                        (plan_id, name),
                    )
                    settled.append(
                        {
                            "result_id": str(row["result_id"]),
                            "version": match["version"],
                            "batch_id": match["batch_id"],
                            "admission_key": entry,
                        }
                    )
                if disposition == "uncredited":
                    # 同一接收已由别的结果结算过：留痕释放，不重复计功（V2）
                    connection.execute(
                        "UPDATE results SET disposition = 'uncredited' WHERE result_id = ?",
                        (str(row["result_id"]),),
                    )
                    connection.execute(
                        "UPDATE plan_budgets SET reserved_delivery = MAX(reserved_delivery - 1, 0)"
                        " WHERE plan_id = ? AND dataset = ?",
                        (plan_id, name),
                    )
                    uncredited.append(str(row["result_id"]))
            self._event(
                connection, "settled", plan_id, {"settled": settled, "uncredited": uncredited}
            )
        return {
            "plan_id": plan_id,
            "settled": [item["result_id"] for item in settled],
            "uncredited": uncredited,
            "details": settled,
        }

    @staticmethod
    def _match_admission(
        admissions: dict[str, list[dict[str, str]]],
        dataset: str,
        unit_id: Any,
        content_sha256: Any,
    ) -> dict[str, str] | None:
        """把结果匹配到一条真实接收事实；匹配不到（即接收尚未发生或存在歧义）返回 None。"""
        if unit_id is None:
            return None
        same_unit = [
            item for item in admissions.get(dataset, []) if item["unit_id"] == str(unit_id)
        ]
        if content_sha256 is not None:
            for item in same_unit:
                if item["content_sha256"] == str(content_sha256):
                    return item
            return None
        contents = {item["content_sha256"] for item in same_unit}
        if len(contents) == 1:
            return same_unit[0]
        return None

    def cancel(self, plan_id: str, *, ledger: lg.Ledger) -> dict[str, Any]:
        """取消：能按接收事实结算的先结算，其余未入账的释放并迁移状态，回执与实际一致。"""
        settled = self.settle(plan_id, ledger=ledger)
        with self._tx() as connection, self._ledger_read(ledger):
            plan_row = connection.execute(
                "SELECT state FROM plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            if plan_row is None:
                raise ControlError(f"计划不存在：{plan_id}")
            if str(plan_row["state"]) == "cancelled":
                return {
                    "plan_id": plan_id,
                    "cancelled": False,
                    "repeated": True,
                    "settled": settled["settled"],
                    "released": {},
                }
            budgets = connection.execute(
                "SELECT dataset, inflight, reserved_delivery FROM plan_budgets WHERE plan_id = ?",
                (plan_id,),
            ).fetchall()
            released = {
                str(b["dataset"]): int(b["inflight"]) + int(b["reserved_delivery"]) for b in budgets
            }
            connection.execute(
                "UPDATE plan_budgets SET inflight = 0, reserved_delivery = 0 WHERE plan_id = ?",
                (plan_id,),
            )
            connection.execute(
                "UPDATE results SET disposition = 'ignored_closed'"
                " WHERE plan_id = ? AND disposition = 'pending_settlement'",
                (plan_id,),
            )
            # W1：取消后本计划的配对预留立即释放，不再挡住其他计划
            connection.execute("DELETE FROM pair_reservations WHERE plan_id = ?", (plan_id,))
            connection.execute(
                "UPDATE plans SET state = 'cancelled', closed_at = ? WHERE plan_id = ?",
                (_now(), plan_id),
            )
            self._event(connection, "plan_cancelled", plan_id, {"released": released})
        return {
            "plan_id": plan_id,
            "cancelled": True,
            "repeated": False,
            "released": released,
            "settled": settled["settled"],
        }

    def close_plan(self, plan_id: str) -> dict[str, Any]:
        with self._tx() as connection:
            row = connection.execute(
                "SELECT state FROM plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            if row is None:
                raise ControlError(f"计划不存在：{plan_id}")
            if row["state"] != "open":
                return {"plan_id": plan_id, "closed": False}
            # W1：关闭后不再有意向派发，配对预留全部释放，其他计划立即可用
            connection.execute("DELETE FROM pair_reservations WHERE plan_id = ?", (plan_id,))
            connection.execute("DELETE FROM pair_reservations WHERE plan_id = ?", (plan_id,))
            connection.execute(
                "UPDATE plans SET state = 'closed', closed_at = ? WHERE plan_id = ?",
                (_now(), plan_id),
            )
            self._event(connection, "plan_closed", plan_id, {})
        return {"plan_id": plan_id, "closed": True}

    # ------------------------------------------------------------------ 查询
    def result_view(self, plan_id: str, *, dataset: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM results WHERE plan_id = ?"
        args: list[Any] = [plan_id]
        if dataset is not None:
            sql += " AND dataset = ?"
            args.append(dataset)
        sql += " ORDER BY at, result_id"
        return [dict(row) for row in self._connection.execute(sql, args)]

    def dispatches(self, plan_id: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM dispatches WHERE plan_id = ? ORDER BY attempt_id", (plan_id,)
        ).fetchall()
        return [_render_attempt(self._connection, row) for row in rows]

    def events(self, plan_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT seq, at, event, plan_id, detail FROM events"
        args: tuple[Any, ...] = ()
        if plan_id is not None:
            sql += " WHERE plan_id = ?"
            args = (plan_id,)
        sql += " ORDER BY seq"
        return [dict(row) for row in self._connection.execute(sql, args)]

    def park(
        self,
        plan_id: str,
        *,
        min_age_seconds: int = 600,
        ledger: lg.Ledger | None = None,
        quotas: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """把长时间无法确认接收事实的待入账结果挂起（R3/V3）：释放交付与在途占用。

        台账不记录批次提交顺序，无法立刻区分“未入账”与“已入账但被后续版本掩盖”；
        因此不立即判定为未经接收，而是留出一段等待窗口，由 ``settle()`` 在窗口内完成结算。
        挂起后的结果不再持有任何占用，重复调用不会重复释放。
        传 ``ledger`` 与 ``quotas`` 时按真实空位重算成对预留，否则只按交付目标收敛。
        """
        with self._tx() as connection:
            cutoff = _now()
            plan_row = connection.execute(
                "SELECT spec FROM plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            if plan_row is None:
                raise ControlError(f"计划不存在：{plan_id}")
            rows = connection.execute(
                "SELECT result_id, dataset, at FROM results WHERE plan_id = ?"
                " AND disposition = 'pending_settlement' AND state = 'passed'",
                (plan_id,),
            ).fetchall()
            parked: list[str] = []
            for row in rows:
                if _age_seconds(str(row["at"]), cutoff) < min_age_seconds:
                    continue
                result_id = str(row["result_id"])
                dataset_name = str(row["dataset"])
                connection.execute(
                    "UPDATE results SET disposition = 'uncredited' WHERE result_id = ?",
                    (result_id,),
                )
                # 挂起即不再持有交付与在途占用
                connection.execute(
                    "INSERT OR IGNORE INTO releases(seq, event_id, plan_id, attempt_id, dataset,"
                    " reason, at) VALUES(?, ?, ?, ?, ?, 'parked', ?)",
                    (
                        self._next_release(connection) + len(parked),
                        result_id,
                        plan_id,
                        result_id,
                        dataset_name,
                        cutoff,
                    ),
                )
                parked.append(result_id)
            for dataset_name in {str(row["dataset"]) for row in rows}:
                self._recount(connection, plan_id, dataset_name)
            # W1：交付需求减少后，配对预留按现有状态收敛（已全部派发的一侧不再保留）
            plan_obj = _as_plan(plan_id, dict(json.loads(str(plan_row["spec"]))))
            if ledger is not None and quotas is not None:
                with self._ledger_read(ledger):
                    counts = LedgerSnapshot(ledger, quotas, config_version="").counts()
                self._pair_apply(connection, plan_id, plan_obj, quotas=quotas, counts=counts)
            else:
                # F4：默认分支也必须按本计划有效进度重算（挂起后的需求不再保留预留）
                self._pair_resync_delivery(connection, plan_id)
            self._event(connection, "parked", plan_id, {"parked": parked})
        return {"plan_id": plan_id, "parked": parked}

    @staticmethod
    def _recount(connection: sqlite3.Connection, plan_id: str, dataset: str) -> None:
        """在途与待入账一律按真实记录重算，保证汇总与明细一致。"""
        inflight = int(
            connection.execute(
                "SELECT COUNT(*) FROM dispatches d WHERE d.plan_id = ? AND d.dataset = ?"
                " AND NOT EXISTS (SELECT 1 FROM results r WHERE r.result_id = d.attempt_id)"
                " AND NOT EXISTS (SELECT 1 FROM releases e"
                "   WHERE e.plan_id = d.plan_id AND e.attempt_id = d.attempt_id)",
                (plan_id, dataset),
            ).fetchone()[0]
        )
        reserved = int(
            connection.execute(
                "SELECT COUNT(*) FROM results WHERE plan_id = ? AND dataset = ?"
                " AND disposition = 'pending_settlement'",
                (plan_id, dataset),
            ).fetchone()[0]
        )
        connection.execute(
            "UPDATE plan_budgets SET inflight = ?, reserved_delivery = ?"
            " WHERE plan_id = ? AND dataset = ?",
            (inflight, reserved, plan_id, dataset),
        )

    def verify_units(self, plan_id: str, *, dataset: str, ledger: lg.Ledger) -> dict[str, Any]:
        """结果与台账一致性：已结算、待结算、可结算（接收事实已出现）、无法确认。"""
        snapshot = LedgerSnapshot(ledger, {}, config_version="")
        plan_row = self._connection.execute(
            "SELECT baseline_versions, baseline_at FROM plans WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        if plan_row is None:
            raise ControlError(f"计划不存在：{plan_id}")
        baseline = json.loads(str(plan_row["baseline_versions"]))
        admissions = snapshot.admissions_since(
            dataset, baseline.get(dataset), _as_time(str(plan_row["baseline_at"]))
        )
        settled_results = 0
        settleable: list[str] = []
        uncredited: list[str] = []
        pending = 0
        for row in self.result_view(plan_id, dataset=dataset):
            if row["state"] != "passed":
                continue
            if row["disposition"] == "settled":
                settled_results += 1
            elif row["disposition"] == "uncredited":
                uncredited.append(str(row["result_id"]))
            elif row["disposition"] == "pending_settlement":
                pending += 1
                match = self._match_admission(
                    {dataset: admissions}, dataset, row["unit_id"], row["content_sha256"]
                )
                if match is not None:
                    settleable.append(str(row["result_id"]))
        return {
            "plan_id": plan_id,
            "dataset": dataset,
            "settled_results": settled_results,
            "pending": pending,
            "settleable": settleable,
            "uncredited": uncredited,
        }

    def budget_snapshot(
        self,
        plan_id: str,
        *,
        ledger: lg.Ledger,
        quotas: dict[str, int],
        config_version: str,
    ) -> dict[str, Any]:
        del config_version
        view = self.plan_view(plan_id)
        counts = ledger.effective_counts()
        result: dict[str, Any] = {"plan_id": plan_id, "state": view["state"], "datasets": {}}
        for name, budget in view["budgets"].items():
            others = self._occupied_other(self._connection, plan_id, name)
            quota = quotas.get(name, 0)
            pending = budget["reserved_delivery"]
            inflight = budget["inflight"]
            available = quota - counts.get(name, 0) - others - pending - inflight
            result["datasets"][name] = {
                **budget,
                "quota": quota,
                "effective": counts.get(name, 0),
                "other_occupancy": others,
                "available": available,
                "remaining_delivery": min(
                    budget["delivery"] - pending - inflight, max(available, 0)
                ),
                "remaining_candidates": budget["remaining_attempts"],
            }
        return result


def _render_attempt(connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """R6/V6：首次与重放使用同一渲染；origin 是对象、pair_group 是数组，顺序按派发序号。

    派发记录里 pair_group 存 JSON 数组字符串，origin 存对象；重放时不会按字符串排序拆分。
    """
    del connection
    return {
        "attempt_id": str(row["attempt_id"]),
        "dataset": str(row["dataset"]),
        "kind": str(row["kind"]),
        "pair_group": json.loads(str(row["pair_group"])) if row["pair_group"] else None,
        "origin": json.loads(str(row["origin"] or "{}")),
        "retire_unit_id": str(row["retire_unit_id"]) if row["retire_unit_id"] else None,
    }


def _as_plan(plan_id: str, spec: dict[str, Any]) -> BatchPlan:
    return BatchPlan(
        plan_id=plan_id,
        targets=dict(spec["targets"]),
        delivery_targets=dict(spec["delivery_targets"]),
        candidate_budget=spec.get("candidate_budget"),
        origin=dict(spec.get("origin") or {}),
        retire_unit_ids={k: tuple(v) for k, v in (spec.get("retire_unit_ids") or {}).items()},
        candidate_cap=int(spec.get("candidate_cap", 3)),
        paired=tuple(tuple(group) for group in (spec.get("paired") or ())),
    )
