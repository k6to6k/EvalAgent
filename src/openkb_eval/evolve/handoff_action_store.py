"""模拟交接用的 Action Store，与 SQLite v1.2 共用调用者的连接。

扩展表保存正式 DDL 尚无的轮次步骤联接、原始探针证据和 Mock 清理凭证。
文件路径与内容摘要一起保存，数据库事务由模拟运行时控制。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openkb_eval.agent_core.models import EvidenceRef, EvidenceSource, RecipeStep
from openkb_eval.agent_core.tool_result import ToolOutput
from openkb_eval.evolve.context import RunContext, utcnow
from openkb_eval.evolve.stages.action import StepObservation

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS handoff_step_result (
        id INTEGER PRIMARY KEY,
        recipe_id INTEGER NOT NULL REFERENCES eval_recipe(id) ON DELETE CASCADE,
        step_id INTEGER NOT NULL,
        tool TEXT NOT NULL,
        result_json TEXT NOT NULL,
        diagnostic_id TEXT,
        task_id TEXT,
        batch_id TEXT,
        related_run_id INTEGER REFERENCES run(id) ON DELETE SET NULL,
        UNIQUE (recipe_id, step_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS handoff_metric_observation (
        step_result_id INTEGER PRIMARY KEY REFERENCES handoff_step_result(id) ON DELETE CASCADE,
        idempotency_key TEXT,
        provider_task_status TEXT,
        metric_run_id TEXT,
        receipt_json TEXT,
        detail_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS handoff_probe_attempt (
        step_result_id INTEGER NOT NULL REFERENCES handoff_step_result(id) ON DELETE CASCADE,
        attempt INTEGER NOT NULL CHECK (attempt > 0),
        probe_call_id INTEGER UNIQUE REFERENCES probe_call(id) ON DELETE CASCADE,
        call_id TEXT,
        http_status INTEGER,
        status TEXT NOT NULL CHECK (status IN ('ok','retry','error','timeout')),
        error_code TEXT,
        error_message TEXT,
        trace_id TEXT,
        latency_ms INTEGER NOT NULL,
        called_at TEXT NOT NULL,
        PRIMARY KEY (step_result_id, attempt)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS handoff_evidence (
        evidence_code TEXT PRIMARY KEY NOT NULL,
        local_evidence_id TEXT NOT NULL,
        step_result_id INTEGER NOT NULL UNIQUE
            REFERENCES handoff_step_result(id) ON DELETE CASCADE,
        evidence_id INTEGER UNIQUE REFERENCES evidence(id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        payload_ref TEXT NOT NULL,
        payload_digest TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS handoff_cleanup_record (
        cleanup_ref TEXT PRIMARY KEY NOT NULL,
        loop_id INTEGER NOT NULL REFERENCES evolution_loop(id) ON DELETE CASCADE,
        recipe_id INTEGER NOT NULL REFERENCES eval_recipe(id) ON DELETE CASCADE,
        run_id INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
        injected_at TEXT NOT NULL,
        closed INTEGER NOT NULL DEFAULT 0 CHECK (closed IN (0,1)),
        residual INTEGER NOT NULL DEFAULT 1 CHECK (residual IN (0,1)),
        cleanup_attempts INTEGER NOT NULL DEFAULT 0,
        closed_at TEXT,
        CHECK ((closed = 1 AND residual = 0 AND closed_at IS NOT NULL)
            OR (closed = 0 AND residual = 1 AND closed_at IS NULL))
    )
    """,
)

# v1.2 的 probe_call 枚举不含 capability。
_FORMAL_PROBES = {"query", "retrieve", "inject", "rollback", "audit"}
_METRIC_OBSERVATION_FIELDS = (
    "metric_id", "provider_metric_id", "adapter_id", "tested_system", "track", "unit",
    "status", "provider_status", "value",
    "reason", "provider_reason", "coverage", "qualification", "record_kind",
    "provider_record_kind", "provider_qualification",
    "sample", "confidence_interval", "datasets", "provenance", "diagnostics", "evidence_refs",
    "scoring_evidence_refs", "phase", "http_status", "provider_error_code",
    "provider_request_id", "schema", "field", "schema_rule", "metric_request", "result_ref",
)


@dataclass(frozen=True)
class ActionScope:
    """正式诊断 Loop、已持久化的计划、供探针使用的平台批次。"""

    loop_id: int
    recipe_id: int
    platform_run_id: int


def _text(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def _evidence_type(step: RecipeStep, evidence: EvidenceRef, output: ToolOutput) -> str | None:
    if evidence.source is EvidenceSource.METRIC_RESULT:
        return "metric"
    if evidence.source is EvidenceSource.CHANGE_LOG:
        return "changelog"
    if step.tool == "probe.audit":
        scopes = output.payload.get("scopes")
        if output.payload.get("changelog") is not None or (
            isinstance(scopes, dict) and scopes.get("changelog") is not None
        ):
            return "changelog"
    # PROBE_RAW 的 query/retrieve/audit/capability 原始观测同样作为可回查证据入库，
    # 归入 v1.3 的 compare 类（与 handoff_proposal_store 口径一致）。此前这里漏了，
    # 导致这些证据 evidence_id 恒为空、不进 report_evidence，报告根因与建议被整体置空。
    if step.tool in ("probe.capability", "probe.query", "probe.retrieve", "probe.audit"):
        return "compare"
    return None


class HandoffActionStore:
    """记录步骤、每次探针往返及可校验的证据正文。

    既服务 Mock 运行，也服务真实运行：是否接受某一步不按「整轮是否 Mock」判断，
    而是按**这一步的证据来源**判断——真实运行不得使用 ``mock://`` / ``placeholder://``
    定位，Mock 运行则不得混入真实定位，两边各自守住自己的边界。
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        payload_dir: str | Path,
        scope: Callable[[RunContext], ActionScope],
        *,
        metric_run_id: Callable[[RunContext, ToolOutput], int | None] | None = None,
        is_mock: bool | None = None,
        metric_observer: (
            Callable[[RunContext, ActionScope, RecipeStep, ToolOutput], None] | None
        ) = None,
    ) -> None:
        self.connection = connection
        self.payload_dir = Path(payload_dir).resolve()
        self._scope = scope
        self._metric_run_id = metric_run_id
        # None = 按整轮性质推断（兼容既有 Mock 调用点）；显式给出时以调用方为准。
        self._is_mock_override = is_mock
        #: 指标结果落 v1.3 的投影入口（dataset/run_dataset/run_metric/case_result）。
        self._metric_observer = metric_observer
        self._new_payloads: set[Path] = set()
        self.write_error: Exception | None = None

    def _expected_mock(self, ctx: RunContext) -> bool:
        return ctx.is_mock if self._is_mock_override is None else self._is_mock_override

    def create_schema(self) -> None:
        """仅初始化模拟扩展表，连接和提交归调用者。"""
        for statement in _SCHEMA:
            self.connection.execute(statement)

    def __call__(self, ctx: RunContext, step: RecipeStep, observation: StepObservation) -> None:
        try:
            self._save_step(ctx, step, observation)
        except Exception as exc:
            # Runner 将普通异常记录为阶段失败。事务所有者据此区分持久化失败。
            self.write_error = exc
            raise

    def _save_step(self, ctx: RunContext, step: RecipeStep, observation: StepObservation) -> None:
        # 按证据来源判定，而非整轮 Mock 性质：真实运行同样要落正式表。
        if observation.result.is_mock != self._expected_mock(ctx):
            raise ValueError(
                "步骤的证据来源与本次运行不一致："
                f"运行={self._expected_mock(ctx)}，步骤={observation.result.is_mock}"
            )
        scope = self._scope(ctx)
        recipe = self.connection.execute(
            "SELECT loop_id, round, validation_status FROM eval_recipe WHERE id = ?",
            (scope.recipe_id,),
        ).fetchone()
        if recipe is None or tuple(recipe) != (scope.loop_id, ctx.round, "PASSED"):
            raise ValueError("步骤须关联本轮已通过校验的计划")
        output = observation.output
        metadata = observation.error_detail or {}
        if output is not None and isinstance(output.payload, dict):
            metadata = output.payload
        related_run_id = scope.platform_run_id if observation.attempts else None
        if (
            step.tool == "metric.run" and output is not None
            and _text(metadata, "batch_id") is not None and self._metric_run_id is not None
        ):
            related_run_id = self._metric_run_id(ctx, output)
        cursor = self.connection.execute(
            """INSERT INTO handoff_step_result
               (recipe_id, step_id, tool, result_json, diagnostic_id, task_id, batch_id,
                related_run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                scope.recipe_id, step.step_id, step.tool, observation.result.model_dump_json(),
                _text(metadata, "diagnostic_id"), _text(metadata, "task_id"),
                _text(metadata, "batch_id"), related_run_id,
            ),
        )
        step_row_id = cursor.lastrowid
        assert step_row_id is not None
        if step.tool == "metric.run":
            self._save_metric_observation(step_row_id, metadata)
            if output is not None and output.ok and self._metric_observer is not None:
                self._metric_observer(ctx, scope, step, output)
        self._save_attempts(scope, step_row_id, step, observation)
        if observation.evidence is not None and output is not None:
            self._save_evidence(
                ctx, step_row_id, step, observation.evidence, output, related_run_id,
            )

    def _save_metric_observation(self, step_row_id: int, metadata: dict[str, Any]) -> None:
        receipt = metadata.get("request_receipt")
        detail = {key: metadata[key] for key in _METRIC_OBSERVATION_FIELDS if key in metadata}
        self.connection.execute(
            """INSERT INTO handoff_metric_observation
               (step_result_id, idempotency_key, provider_task_status, metric_run_id,
                receipt_json, detail_json) VALUES (?, ?, ?, ?, ?, ?)""",
            (
                step_row_id, _text(metadata, "idempotency_key"),
                _text(metadata, "provider_task_status"), _text(metadata, "metric_run_id"),
                json.dumps(receipt, ensure_ascii=False) if isinstance(receipt, dict) else None,
                json.dumps(detail, ensure_ascii=False, allow_nan=False),
            ),
        )

    def _save_attempts(
        self, scope: ActionScope, step_row_id: int, step: RecipeStep, observation: StepObservation,
    ) -> None:
        probe = step.tool.removeprefix("probe.")
        for number, attempt in enumerate(observation.attempts, start=1):
            probe_call_id = None
            called_at = attempt.started_at.isoformat()
            if probe in _FORMAL_PROBES:
                cursor = self.connection.execute(
                    """INSERT INTO probe_call
                       (run_id, probe, case_code, latency_ms, status, error_code, error_message,
                        retry_count, trace_id, called_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        scope.platform_run_id, probe, _text(step.params, "case_code"),
                        attempt.duration_ms, attempt.status, attempt.error_code,
                        attempt.error_message, number - 1, attempt.trace_id, called_at,
                    ),
                )
                probe_call_id = cursor.lastrowid
            self.connection.execute(
                """INSERT INTO handoff_probe_attempt
                   (step_result_id, attempt, probe_call_id, call_id, http_status, status,
                    error_code, error_message, trace_id, latency_ms, called_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    step_row_id, number, probe_call_id, attempt.call_id, attempt.http_status,
                    attempt.status, attempt.error_code, attempt.error_message, attempt.trace_id,
                    attempt.duration_ms, called_at,
                ),
            )

    def _save_evidence(
        self,
        ctx: RunContext,
        step_row_id: int,
        step: RecipeStep,
        evidence: EvidenceRef,
        output: ToolOutput,
        related_run_id: int | None,
    ) -> None:
        code = f"{ctx.run_id}-r{ctx.round}-{evidence.evidence_id}"
        payload = json.dumps(
            {
                "evidence": evidence.model_dump(mode="json"),
                "payload": output.payload,
                "tool": step.tool,
            },
            ensure_ascii=False, sort_keys=True, allow_nan=False,
        ).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        self.payload_dir.mkdir(parents=True, exist_ok=True)
        path = self.payload_dir / f"{hashlib.sha256(code.encode()).hexdigest()}.json"
        try:
            with path.open("xb") as file:
                self._new_payloads.add(path)
                file.write(payload)
        except FileExistsError:
            if path.resolve().parent != self.payload_dir or path.read_bytes() != payload:
                raise ValueError(f"证据文件与既有正文冲突，evidence_code={code}") from None
        ref = str(path)
        evidence_row_id = None
        kind = _evidence_type(step, evidence, output)
        if kind is not None:
            cursor = self.connection.execute(
                """INSERT INTO evidence
                   (evidence_code, evidence_type, title, detail, payload_ref, payload_digest,
                    related_run_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    code, kind, step.purpose, evidence.summary, ref, digest, related_run_id,
                    utcnow().isoformat(),
                ),
            )
            evidence_row_id = cursor.lastrowid
        self.connection.execute(
            """INSERT INTO handoff_evidence
               (evidence_code, local_evidence_id, step_result_id, evidence_id, source,
                payload_ref, payload_digest)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                code, evidence.evidence_id, step_row_id, evidence_row_id, evidence.source.value,
                ref, digest,
            ),
        )

    def evidence_codes(self, ctx: RunContext) -> dict[str, str]:
        """跨轮证据引用映射：当前轮 ``EV-xx`` + 历史轮 ``r{round}-EV-xx`` → evidence_code。

        A2-1-05：归因/提案可能引用历史轮证据（``r1-EV-01``）；这里按 ``eval_recipe.round``
        给历史轮加前缀，跨轮相同 EV 编号不会串联，且能回查对应 evidence_code。
        """
        scope = self._scope(ctx)
        rows = self.connection.execute(
            """SELECT e.local_evidence_id, e.evidence_code, r.round
               FROM handoff_evidence e
               JOIN handoff_step_result s ON s.id = e.step_result_id
               JOIN eval_recipe r ON r.id = s.recipe_id
               WHERE r.loop_id = ? ORDER BY r.round, s.step_id""",
            (scope.loop_id,),
        ).fetchall()
        codes: dict[str, str] = {}
        for local_id, code, round_no in rows:
            key = local_id if round_no == ctx.round else f"r{round_no}-{local_id}"
            codes[key] = code
        return codes

    def read_payload(self, evidence_code: str) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT payload_ref, payload_digest FROM handoff_evidence WHERE evidence_code = ?",
            (evidence_code,),
        ).fetchone()
        if row is None:
            raise KeyError(evidence_code)
        path = Path(row[0]).resolve(strict=True)
        if path.parent != self.payload_dir:
            raise ValueError("证据引用超出模拟 payload_dir")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != row[1]:
            raise ValueError(f"证据摘要校验失败，evidence_code={evidence_code}")
        content = json.loads(data)
        if not isinstance(content, dict):
            raise ValueError("证据文件正文必须为对象")
        return content

    def commit_payloads(self) -> None:
        """数据库提交成功后结束本次文件跟踪。"""
        self._new_payloads.clear()
        self.write_error = None

    def rollback_payloads(self) -> None:
        """数据库回滚后只清理本次新建的文件。"""
        for path in self._new_payloads.copy():
            path.unlink(missing_ok=True)
            self._new_payloads.remove(path)
        self.write_error = None

    def open_cleanup(self, scope: ActionScope, receipt_code: str) -> None:
        """登记已收到的合成凭证。凭证重放不会重新打开已清理记录。"""
        if not receipt_code.strip():
            raise ValueError("Mock cleanup 凭证须为非空字符串")
        self.connection.execute(
            """INSERT INTO handoff_cleanup_record
               (cleanup_ref, loop_id, recipe_id, run_id, injected_at)
               VALUES (?, ?, ?, ?, ?) ON CONFLICT(cleanup_ref) DO NOTHING""",
            (
                receipt_code, scope.loop_id, scope.recipe_id, scope.platform_run_id,
                utcnow().isoformat(),
            ),
        )
        self._cleanup_closed(scope, receipt_code)

    def complete_cleanup(self, scope: ActionScope, receipt_code: str, *, succeeded: bool) -> None:
        """合成清理失败后保留凭证，成功后关闭。"""
        if self._cleanup_closed(scope, receipt_code):
            return
        self.connection.execute(
            """UPDATE handoff_cleanup_record
               SET closed = ?, residual = ?, closed_at = ?, cleanup_attempts = cleanup_attempts + 1
               WHERE cleanup_ref = ? AND closed = 0""",
            (int(succeeded), int(not succeeded), utcnow().isoformat() if succeeded else None,
             receipt_code),
        )

    def _cleanup_closed(self, scope: ActionScope, receipt_code: str) -> bool:
        row = self.connection.execute(
            "SELECT loop_id, recipe_id, run_id, closed FROM handoff_cleanup_record"
            " WHERE cleanup_ref = ?",
            (receipt_code,),
        ).fetchone()
        if row is None:
            raise KeyError(receipt_code)
        if tuple(row)[:3] != (scope.loop_id, scope.recipe_id, scope.platform_run_id):
            raise ValueError("Mock cleanup 凭证归属其他步骤上下文")
        return bool(row[3])


__all__ = ["ActionScope", "HandoffActionStore"]
