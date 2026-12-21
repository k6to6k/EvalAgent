"""交接模拟的 v1.2 提案存储，沿用既有进化阶段和生命周期决策。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from openkb_eval.agent_core.models import AttributionStatus, ProposalStatus, ProposalType, RiskLevel, RollbackStatus
from openkb_eval.evolve.context import RunContext, utcnow
from openkb_eval.evolve.risk_policy import (
    FLOOR_REASON_CODES,
    approval_floor_change_reason,
    approval_requirement,
    effective_risk,
    evaluate,
    required_signatures as policy_signatures,
    snapshot as risk_snapshot,
)
from openkb_eval.evolve.proposal_store import (
    EvolutionArchive,
    ProposalEnqueueResult,
    ProposalEventResult,
    ProposalLifecycleEvent,
    ProposalPersistenceError,
    ProposalRecord,
    ProposalSubmission,
    _prepare,
    _queue_event,
    _record,
)
from openkb_eval.evolve.proposal_verification import _cycles

_TARGET_TYPES = {
    ProposalType.TARGET_DATA: "dataset",
    ProposalType.RETRIEVAL_CONFIG: "config",
    ProposalType.EXTRACTION_CONFIG: "config",
    ProposalType.PROMPT_CONFIG: "prompt",
}
_FORMAL_STATUS = {"PENDING": "pending", "APPROVED": "approved", "REJECTED": "rejected"}
_RUNNER_STATUS = {value: key for key, value in _FORMAL_STATUS.items()} | {
    "partially_approved": "PENDING",
}
_FORMAL_ROLLBACK = {
    RollbackStatus.NOT_REQUIRED: "NOT_REQUIRED",
    RollbackStatus.PENDING: "PENDING",
    RollbackStatus.IN_PROGRESS: "PENDING",
    RollbackStatus.SUCCEEDED: "ROLLED_BACK",
    RollbackStatus.FAILED: "FAILED",
}

#: 会签门槛历史表。仅记录待审批提案被「调高门槛/同步快照」的真实变化，
#: 保留被覆盖前的原风险快照与策略版本；已批准/终态历史不在此改写。
_FLOOR_HISTORY_TABLE = "handoff_proposal_approval_floor_history"
_FLOOR_HISTORY_COLUMNS = (
    "history_id", "proposal_ref", "approval_event_ref", "request_id", "actor",
    "reason_code", "reason", "old_snapshot_present", "old_snapshot_source",
    "old_snapshot_json", "old_snapshot_sha256",
    "old_declared", "old_classified", "old_effective", "old_matched_rule",
    "old_policy_version", "old_required_signatures", "old_required_approvals",
    "new_snapshot_json", "new_snapshot_sha256",
    "new_declared", "new_classified", "new_effective", "new_matched_rule",
    "new_policy_version", "new_required_signatures", "new_required_approvals",
    "occurred_at",
)
#: 直接调用 ``_raise_pending_approval_floor`` 而无法提供审批事件时，事件依据
#: 只能明确标注为人工对账（系统身份），不得伪装成真实审批事件；真实审批路径
#: 始终传入 ``event``，审计行绑定并可回查 ``approval_event_ref``。
_MANUAL_FLOOR_EVENT_PREFIX = "manual-floor-reconcile:"


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def proposal_drafts(ctx: RunContext) -> tuple[ProposalSubmission, ...]:
    """从归因交接构造快照，是否入队由 EvolutionStage 原有校验决定。"""
    report, output = ctx.action_report, ctx.attribution_output
    if report is None or output is None:
        return ()
    attribution = output.attribution
    if (
        attribution.status is not AttributionStatus.SUFFICIENT_EVIDENCE
        or attribution.needs_further_probe
    ):
        return ()
    proposal_counts = Counter(proposal.proposal_id for proposal in output.change_proposals)
    evidence_counts = Counter(item.evidence_id for item in report.evidence)
    evidence = {
        item.evidence_id: item.model_copy(update={"summary": "", "supports": ""})
        for item in report.evidence if evidence_counts[item.evidence_id] == 1
    }
    return tuple(
        ProposalSubmission(
            run_id=ctx.run_id,
            round=ctx.round,
            target_id=ctx.target_id,
            recipe_id=report.recipe_id,
            is_mock=ctx.is_mock,
            proposal=proposal,
            evidence=tuple(evidence[ref] for ref in proposal.evidence_chain),
        )
        for proposal in output.change_proposals
        if proposal_counts[proposal.proposal_id] == 1
        and all(ref in evidence for ref in proposal.evidence_chain)
    )


class FormalProposalStore:
    """在宿主共享连接上写正式表及模拟联接表，由宿主管理提交。"""

    _SCHEMA = (
        """CREATE TABLE IF NOT EXISTS handoff_proposal_draft (
            proposal_ref TEXT PRIMARY KEY,
            loop_id INTEGER REFERENCES evolution_loop(id) ON DELETE SET NULL,
            attribution_id INTEGER REFERENCES attribution_record(id) ON DELETE SET NULL,
            run_id TEXT NOT NULL,
            round INTEGER NOT NULL CHECK (round >= 1),
            payload TEXT NOT NULL,
            evidence_codes_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS handoff_proposal_queue (
            proposal_id INTEGER PRIMARY KEY REFERENCES change_request(id) ON DELETE CASCADE,
            proposal_ref TEXT NOT NULL UNIQUE REFERENCES handoff_proposal_draft(proposal_ref),
            event_ref TEXT NOT NULL UNIQUE,
            occurred_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS handoff_proposal_event_detail (
            event_id INTEGER PRIMARY KEY REFERENCES proposal_lifecycle_event(id) ON DELETE CASCADE,
            detail_json TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS handoff_proposal_risk (
            proposal_ref TEXT PRIMARY KEY REFERENCES handoff_proposal_draft(proposal_ref),
            decision_json TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS handoff_proposal_approval_floor_history (
            history_id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposal_ref TEXT NOT NULL REFERENCES handoff_proposal_draft(proposal_ref),
            approval_event_ref TEXT NOT NULL,
            request_id TEXT NOT NULL,
            actor TEXT NOT NULL,
            reason_code TEXT NOT NULL,
            reason TEXT NOT NULL,
            old_snapshot_present INTEGER NOT NULL
                CHECK (old_snapshot_present IN (0, 1)),
            old_snapshot_source TEXT NOT NULL
                CHECK (old_snapshot_source IN ('handoff_proposal_risk', 'change_request')),
            old_snapshot_json TEXT,
            old_snapshot_sha256 TEXT,
            old_declared TEXT NOT NULL,
            old_classified TEXT NOT NULL,
            old_effective TEXT NOT NULL,
            old_matched_rule TEXT NOT NULL,
            old_policy_version TEXT NOT NULL,
            old_required_signatures INTEGER NOT NULL CHECK (old_required_signatures >= 0),
            old_required_approvals INTEGER NOT NULL CHECK (old_required_approvals >= 0),
            new_snapshot_json TEXT NOT NULL,
            new_snapshot_sha256 TEXT NOT NULL,
            new_declared TEXT NOT NULL,
            new_classified TEXT NOT NULL,
            new_effective TEXT NOT NULL,
            new_matched_rule TEXT NOT NULL,
            new_policy_version TEXT NOT NULL,
            new_required_signatures INTEGER NOT NULL CHECK (new_required_signatures >= 0),
            new_required_approvals INTEGER NOT NULL CHECK (new_required_approvals >= 0),
            occurred_at TEXT NOT NULL,
            UNIQUE(proposal_ref, approval_event_ref)
        )""",
    )
    _EVENT_SELECT = """
        SELECT e.event_code, q.proposal_ref, e.occurred_at, e.event_type, e.actor,
               e.prior_status, e.resulting_status, d.detail_json
          FROM proposal_lifecycle_event AS e
          JOIN handoff_proposal_queue AS q ON q.proposal_id = e.proposal_id
          LEFT JOIN handoff_proposal_event_detail AS d ON d.event_id = e.id
    """

    #: 入队时写入 ``change_request.required_approvals`` 的会签门槛；
    #: ``None`` 表示按风险默认（高风险 2、其余 1），显式给值时取与风险的较大者。
    required_signatures: int | None = None

    def __init__(
        self, connection: sqlite3.Connection, *, required_signatures: int | None = None,
        payload_root: str | Path | None = None,
    ) -> None:
        self.connection = connection
        self._payload_root = Path(payload_root).resolve() if payload_root is not None else None
        if self._payload_root is None:
            # Legacy direct callers (closeout/mock fixtures) historically kept
            # payloads under <database directory>/payloads.  Production hosts
            # pass payload_root explicitly; an out-of-root copy still fails.
            db_file = next((row[2] for row in connection.execute("PRAGMA database_list")
                            if row[1] == "main" and row[2]), "")
            if db_file:
                self._payload_root = (Path(db_file).parent / "payloads").resolve()
        if required_signatures is not None:
            self.required_signatures = required_signatures
        for statement in self._SCHEMA:
            connection.execute(statement)

    @property
    def durable(self) -> bool:
        return any(name == "main" and bool(path) for _, name, path in self.connection.execute(
            "PRAGMA database_list"
        ))

    @contextmanager
    def _write(self, error_message: str) -> Iterator[None]:
        conn = self.connection
        opened = not conn.in_transaction
        try:
            if opened:
                conn.execute("BEGIN IMMEDIATE")
            conn.execute("SAVEPOINT handoff_proposal")
            try:
                yield
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK TO handoff_proposal")
                    conn.execute("RELEASE handoff_proposal")
                raise
            else:
                conn.execute("RELEASE handoff_proposal")
        except BaseException as exc:
            if opened and conn.in_transaction:
                conn.execute("ROLLBACK")
            if isinstance(exc, sqlite3.Error):
                raise ProposalPersistenceError(error_message) from exc
            raise

    def save_drafts(
        self,
        loop_id: int,
        attribution_id: int,
        submissions: Sequence[ProposalSubmission],
        *,
        evidence_codes: Mapping[str, str] | None = None,
    ) -> None:
        """归因固定正文。正式表的 pending 由原进化阶段放行时才可见。"""
        if not submissions:
            return
        conn = self.connection
        with self._write("归因提案正文写入失败"):
            attribution = conn.execute(
                "SELECT round FROM attribution_record WHERE id = ? AND loop_id = ? "
                "AND status = 'SUFFICIENT_EVIDENCE'",
                (attribution_id, loop_id),
            ).fetchone()
            for submission in submissions:
                if attribution is None or attribution[0] != submission.round:
                    raise ProposalPersistenceError("提案正文与归因轮次不一致")
                self._validate_run_ownership(conn, loop_id=loop_id, submission=submission)
                codes = (
                    [evidence_codes.get(ref) for ref in submission.proposal.evidence_chain]
                    if evidence_codes is not None else submission.proposal.evidence_chain
                )
                if evidence_codes is not None:
                    self._validate_mapping(submission, codes)
                # Probe raw evidence lives in handoff_evidence because the formal
                # evidence table only accepts metric/changelog/timing/compare.
                # When a proposal cites such a current-round action artifact,
                # materialize the formal index row from the verified payload so
                # change_request.evidence_chain_json remains resolvable after restart.
                if evidence_codes is not None:
                    for ref, code in zip(submission.proposal.evidence_chain, codes, strict=True):
                        self._ensure_action_evidence(
                            conn, loop_id=loop_id, round_no=submission.round, code=code,
                            local_id=ref,
                        )
                if any(conn.execute(
                    "SELECT 1 FROM evidence WHERE evidence_code = ?", (code,),
                ).fetchone() is None for code in codes):
                    raise ProposalPersistenceError("提案引用的行动证据未写入正式表")
                proposal_ref, payload = _prepare(submission)
                body = (loop_id, attribution_id, payload, _json(codes))
                existing = conn.execute(
                    "SELECT loop_id, attribution_id, payload, evidence_codes_json "
                    "FROM handoff_proposal_draft WHERE proposal_ref = ?", (proposal_ref,),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO handoff_proposal_draft "
                        "(proposal_ref, loop_id, attribution_id, payload, evidence_codes_json, "
                        "run_id, round, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (proposal_ref, *body, submission.run_id, submission.round,
                         utcnow().isoformat()),
                    )
                elif tuple(existing) != body:
                    raise ProposalPersistenceError("同一来源键已有不同提案正文、证据或归因")

    @staticmethod
    def _validate_mapping(submission: ProposalSubmission, codes: Sequence[object]) -> None:
        """Reject missing/duplicate aliases and codes shared by two local aliases."""
        chain = list(submission.proposal.evidence_chain)
        local_ids = {item.evidence_id for item in submission.evidence}
        if any(not isinstance(code, str) or not code.strip() for code in codes):
            raise ProposalPersistenceError("提案证据编号映射缺失或无效")
        if len(codes) != len(chain) or len(set(codes)) != len(codes):
            raise ProposalPersistenceError("提案证据引用存在重复或缺失映射")
        if any(ref not in local_ids for ref in chain):
            raise ProposalPersistenceError("提案证据别名缺少本轮行动证据")

    @staticmethod
    def _has_action_tables(conn: sqlite3.Connection) -> bool:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('handoff_evidence', 'handoff_step_result', 'eval_recipe')"
            )
        }
        return len(tables) == 3

    def _validate_run_ownership(
        self, conn: sqlite3.Connection, *, loop_id: int, submission: ProposalSubmission,
    ) -> None:
        """A submission's run_id must match the persisted loop/RUN link (no prefix guessing)."""
        if not self._has_action_tables(conn):
            return
        try:
            row = conn.execute(
                "SELECT run_id FROM handoff_run_link WHERE loop_id = ?", (loop_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            return
        if row is None or row[0] != submission.run_id:
            raise ProposalPersistenceError("提案提交的 run_id 与持久化 RUN/loop 归属不一致")

    def _read_action_evidence(
        self, conn: sqlite3.Connection, *, loop_id: int, round_no: int, code: object,
        local_id: object,
    ) -> dict[str, object]:
        """Validate ownership, alias, controlled payload and digest of one code."""
        if not isinstance(code, str) or not code.strip() or not isinstance(local_id, str):
            raise ProposalPersistenceError("提案引用的行动证据未写入正式表")
        if not self._has_action_tables(conn):
            raise ProposalPersistenceError("提案引用的行动证据未写入正式表")
        row = conn.execute(
            """SELECT e.payload_ref, e.payload_digest, e.source, e.local_evidence_id,
                      e.evidence_id, s.related_run_id, s.tool, r.loop_id, r.round
               FROM handoff_evidence e
               JOIN handoff_step_result s ON s.id = e.step_result_id
               JOIN eval_recipe r ON r.id = s.recipe_id
               WHERE e.evidence_code = ?""",
            (code,),
        ).fetchone()
        if row is None or row[7] != loop_id or row[8] != round_no:
            raise ProposalPersistenceError("提案引用的行动证据未写入正式表")
        payload_ref, payload_digest, source, row_local, linked_id, related_run_id, tool = row[:7]
        if row_local != local_id:
            raise ProposalPersistenceError("提案证据别名与行动证据归属不一致")
        try:
            if self._payload_root is None:
                raise ValueError("controlled evidence root not configured")
            resolved = Path(str(payload_ref)).resolve()
            if not resolved.is_relative_to(self._payload_root):
                raise ValueError("evidence payload outside controlled root")
            raw = resolved.read_bytes()
            if hashlib.sha256(raw).hexdigest() != payload_digest:
                raise ValueError("evidence payload digest mismatch")
            archive = json.loads(raw)
            if not isinstance(archive, dict):
                raise ValueError("evidence payload is not an object")
            meta = archive.get("evidence")
            if not isinstance(meta, dict) or meta.get("evidence_id") != local_id:
                raise ValueError("evidence payload alias mismatch")
            source = meta.get("source") or source
            title = str(meta.get("supports") or meta.get("summary") or tool or row_local)
            detail = str(meta.get("summary") or meta.get("locator") or row_local or code)
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise ProposalPersistenceError("提案引用的行动证据正文缺失或校验失败") from exc
        return {
            "payload_ref": payload_ref, "payload_digest": payload_digest,
            "source": source, "local_id": row_local, "linked_id": linked_id,
            "related_run_id": related_run_id, "title": title, "detail": detail,
        }

    def _validate_action_evidence(
        self, conn: sqlite3.Connection, *, loop_id: int, round_no: int, code: object,
        local_id: object,
    ) -> None:
        action = self._read_action_evidence(
            conn, loop_id=loop_id, round_no=round_no, code=code, local_id=local_id,
        )
        formal = conn.execute(
            "SELECT id, payload_ref, payload_digest FROM evidence WHERE evidence_code = ?",
            (code,),
        ).fetchone()
        if formal is None:
            raise ProposalPersistenceError("提案引用的行动证据未写入正式表")
        if formal[1] != action["payload_ref"] or formal[2] != action["payload_digest"]:
            raise ProposalPersistenceError("提案证据正式索引与行动正文不一致")
        if action["linked_id"] is not None and action["linked_id"] != formal[0]:
            raise ProposalPersistenceError("提案证据正式索引链接不一致")

    def _ensure_action_evidence(
        self, conn: sqlite3.Connection, *, loop_id: int, round_no: int, code: object,
        local_id: object = None,
    ) -> None:
        """Materialize one cited probe action artifact into the formal evidence index.

        The payload reference/digest is already persisted by HandoffActionStore.
        Only the same loop/round may be cited; a missing file, digest mismatch or
        unowned code is rejected before any draft is written.  Formal metric and
        changelog rows remain untouched; probe.retrieve/query artifacts use the
        formal ``compare`` type as the v1.3-compatible representation.
        """
        if not isinstance(code, str) or not code.strip():
            raise ProposalPersistenceError("提案引用的行动证据未写入正式表")
        if not self._has_action_tables(conn):
            # Standalone legacy FormalProposalStore tests/callers may only have
            # the formal index; preserve that path without inventing ownership.
            if conn.execute("SELECT 1 FROM evidence WHERE evidence_code = ?", (code,)).fetchone() is not None:
                return
            raise ProposalPersistenceError("提案引用的行动证据未写入正式表")
        action = self._read_action_evidence(
            conn, loop_id=loop_id, round_no=round_no, code=code, local_id=local_id,
        )
        formal = conn.execute(
            "SELECT id, payload_ref, payload_digest FROM evidence WHERE evidence_code = ?",
            (code,),
        ).fetchone()
        if formal is not None:
            if formal[1] != action["payload_ref"] or formal[2] != action["payload_digest"]:
                raise ProposalPersistenceError("提案证据正式索引与行动正文不一致")
            if action["linked_id"] is not None and action["linked_id"] != formal[0]:
                raise ProposalPersistenceError("提案证据正式索引链接不一致")
            if action["linked_id"] is None:
                conn.execute("UPDATE handoff_evidence SET evidence_id = ? WHERE evidence_code = ?",
                             (formal[0], code))
            return
        # Existing _evidence_type maps metric/changelog explicitly. Probe query,
        # retrieve and other raw probe evidence use compare, matching v1.3's four
        # allowed evidence types and the historical sqlite_loop projection.
        kind = {"METRIC_RESULT": "metric", "CHANGE_LOG": "changelog"}.get(
            str(action["source"]), "compare",
        )
        cursor = conn.execute(
            """INSERT INTO evidence
               (evidence_code, evidence_type, title, detail, payload_ref, payload_digest,
                related_run_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (code, kind, str(action["title"])[:500] or "action evidence",
             str(action["detail"])[:2000] or code,
             action["payload_ref"], action["payload_digest"], action["related_run_id"],
             utcnow().isoformat()),
        )
        conn.execute(
            "UPDATE handoff_evidence SET evidence_id = ? WHERE evidence_code = ?",
            (cursor.lastrowid, code),
        )

    def _validate_draft_evidence(
        self, conn: sqlite3.Connection, *, loop_id: int, evidence_codes_json: str,
        submission: ProposalSubmission,
    ) -> None:
        """Revalidate persisted draft evidence before queueing or lifecycle changes."""
        self._validate_run_ownership(conn, loop_id=loop_id, submission=submission)
        try:
            codes = json.loads(evidence_codes_json)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ProposalPersistenceError("提案证据映射损坏") from exc
        if not isinstance(codes, list):
            raise ProposalPersistenceError("提案证据映射损坏")
        if self._has_action_tables(conn):
            self._validate_mapping(submission, codes)
            for ref, code in zip(submission.proposal.evidence_chain, codes, strict=True):
                self._validate_action_evidence(
                    conn, loop_id=loop_id, round_no=submission.round, code=code, local_id=ref,
                )
            return
        # Legacy standalone proposal store without handoff action tables: only
        # the formal index can be checked; preserve its historical callers.
        chain = list(submission.proposal.evidence_chain)
        if (len(codes) != len(chain) or any(not isinstance(c, str) or not c for c in codes)
                or len(set(codes)) != len(codes)):
            raise ProposalPersistenceError("提案证据引用存在重复或缺失映射")
        if any(conn.execute(
            "SELECT 1 FROM evidence WHERE evidence_code = ?", (code,),
        ).fetchone() is None for code in codes):
            raise ProposalPersistenceError("提案引用的行动证据未写入正式表")

    def enqueue(self, submissions: Sequence[ProposalSubmission]) -> list[ProposalEnqueueResult]:
        if not submissions:
            return []
        results: list[ProposalEnqueueResult] = []
        with self._write("正式提案及入队凭证写入失败"):
            for submission in submissions:
                proposal_ref, payload = _prepare(submission)
                draft = self.connection.execute(
                    "SELECT loop_id, attribution_id, payload, evidence_codes_json, created_at "
                    "FROM handoff_proposal_draft WHERE proposal_ref = ?", (proposal_ref,),
                ).fetchone()
                if draft is None:
                    raise ProposalPersistenceError("提案缺少归因阶段固定的正文")
                if draft[2] != payload:
                    results.append(ProposalEnqueueResult(None))
                    continue
                self._validate_draft_evidence(
                    self.connection, loop_id=draft[0], evidence_codes_json=draft[3],
                    submission=submission,
                )
                queued = self.get(proposal_ref)
                if queued is not None:
                    results.append(ProposalEnqueueResult(queued))
                    continue
                record = self._queue_draft(proposal_ref, draft)
                results.append(ProposalEnqueueResult(record, created=True))
        return results

    def _queue_draft(
        self, proposal_ref: str, draft: tuple[int, int, str, str, str],
    ) -> ProposalRecord:
        loop_id, attribution_id, payload, evidence_codes, created_at = draft
        event = _queue_event(proposal_ref)
        record = _record(payload, event)
        proposal = record.submission.proposal
        risk = evaluate(proposal)
        cursor = self.connection.execute(
            "INSERT INTO change_request "
            "(chg_code, loop_id, attribution_id, risk_level, target_type, target_name, "
            "title, change_content, reason, expected_benefit, rollback_plan, required_approvals, "
            "suggested_by, evidence_chain_json, proposal_type, created_at, "
            "lifecycle_event_refs_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]')",
            (
                proposal_ref, loop_id, attribution_id, risk.effective.value.lower(),
                _TARGET_TYPES[proposal.proposal_type], proposal.target_component,
                proposal.proposal_id, _json(proposal.change_content.model_dump(mode="json")),
                proposal.rationale, proposal.expected_gain, proposal.rollback_plan,
                # 与生命周期口径一致：全局门槛与风险分级取较大值。
                max(self.required_signatures or 1, policy_signatures(risk.effective)),
                proposal.proposer,
                evidence_codes, proposal.proposal_type.value, created_at,
            ),
        )
        self.connection.execute(
            "INSERT INTO handoff_proposal_queue "
            "(proposal_id, proposal_ref, event_ref, occurred_at) VALUES (?, ?, ?, ?)",
            (cursor.lastrowid, proposal_ref, event.event_ref, event.occurred_at.isoformat()),
        )
        frozen = risk_snapshot(risk)
        self._save_risk_snapshot(proposal_ref, frozen)
        return replace(record, risk_snapshot=frozen)

    def _save_risk_snapshot(self, proposal_ref: str, snapshot: dict[str, object]) -> str:
        raw = _json(snapshot)
        self.connection.execute(
            "INSERT OR REPLACE INTO handoff_proposal_risk (proposal_ref, decision_json) "
            "VALUES (?, ?)",
            (proposal_ref, raw),
        )
        return raw

    def _raise_pending_approval_floor(
        self,
        record: ProposalRecord,
        *,
        actor_id: str | None = None,
        request_id: str | None = None,
        event: ProposalLifecycleEvent | None = None,
    ) -> dict[str, object] | None:
        """Raise a stale frozen threshold when the current policy is stricter.

        D-1 reclassified every retrieval_config proposal as HIGH.  A proposal
        queued under the previous policy may still carry a frozen
        ``required_signatures=1`` (or no snapshot at all).  It must not apply
        with one signature after an upgrade.  For still-pending proposals we
        atomically reconcile the persisted risk snapshot and change_request
        columns to the new floor before recording the approval event.  This
        also keeps ``handoff_proposal_queue``'s frozen-snapshot consistency
        check true on every later read and satisfies the SQLite
        ``current_approvals <= required_approvals`` constraint.

        The overwritten original snapshot and policy version are *not* lost:
        inside the same transaction one row is appended to
        ``handoff_proposal_approval_floor_history`` with the original snapshot
        (raw JSON + SHA-256), the new snapshot, old/new thresholds, the
        authenticated actor, request/approval event reference, a deterministic
        reason derived only from persisted facts, and the event time.  The
        raised snapshot carries ``approval_floor_history_id`` so a later
        ``get()`` can verify the event -> history row -> current snapshot chain
        and reject missing/truncated audit rows.

        Historical terminal/approved orders are intentionally not rewritten
        here; execution paths validate their approval facts separately, so
        they (and pure replays) return ``None`` and append no audit row.

        Returns the updated snapshot when a raise was applied, else ``None``.
        ``event`` is the approval event being recorded; when it is omitted the
        audit row is explicitly labelled as a manual reconciliation rather
        than pretending to reference an approval event.
        """
        if record.status is not ProposalStatus.PENDING:
            return None
        proposal_ref = record.proposal_ref
        proposal = record.submission.proposal
        current = evaluate(proposal)
        stored = self.connection.execute(
            "SELECT current_approvals, required_approvals, risk_level "
            "FROM change_request WHERE chg_code = ?",
            (proposal_ref,),
        ).fetchone()
        if stored is None:
            raise ProposalPersistenceError("正式提案缺少审批门槛主记录")
        old_row = self.connection.execute(
            "SELECT decision_json FROM handoff_proposal_risk WHERE proposal_ref = ?",
            (proposal_ref,),
        ).fetchone()
        old_raw = str(old_row[0]) if old_row is not None else None
        try:
            persisted_old = json.loads(old_raw) if old_raw is not None else None
        except (TypeError, ValueError) as exc:
            raise ProposalPersistenceError("原风险快照无法解析，不能覆盖") from exc
        if persisted_old is not None and not isinstance(persisted_old, dict):
            raise ProposalPersistenceError("原风险快照格式无效，不能覆盖")
        snapshot = dict(record.risk_snapshot or {})
        if persisted_old is not None:
            if snapshot and snapshot != persisted_old:
                raise ProposalPersistenceError("会签门槛调整前风险快照与库中记录不一致")
            snapshot = dict(persisted_old)
        existing_effective = RiskLevel(
            str(snapshot.get("effective") or stored[2] or proposal.risk_level.value).upper()
        )
        existing_classified = RiskLevel(
            str(snapshot.get("classified") or existing_effective.value).upper()
        )
        effective = effective_risk(existing_effective, current.effective)
        classified = effective_risk(existing_classified, current.classified)
        required = approval_requirement(
            proposal, snapshot=snapshot, floor=self.required_signatures or 1,
        )
        old_required_approvals = int(stored[1] or 0)
        recorded_approvals = int(stored[0] or 0)
        required = max(required, old_required_approvals, recorded_approvals)
        if (
            effective is existing_effective
            and old_required_approvals == required
            and int(snapshot.get("required_signatures") or 0) == required
            and str(stored[2] or "").lower() == effective.value.lower()
        ):
            return None

        old_state = dict(persisted_old) if persisted_old is not None else snapshot
        old_present = 1 if persisted_old is not None else 0
        old_source = "handoff_proposal_risk" if persisted_old is not None else "change_request"
        old_declared = str(old_state.get("declared") or proposal.risk_level.value)
        old_matched_rule = str(old_state.get("matched_rule") or "legacy-stored")
        old_policy_version = str(old_state.get("policy_version") or "legacy")
        raw_old_required = old_state.get("required_signatures")
        if (
            isinstance(raw_old_required, int) and not isinstance(raw_old_required, bool)
            and raw_old_required > 0
        ):
            old_required_signatures = raw_old_required
        else:
            old_required_signatures = old_required_approvals

        updated = {
            **snapshot,
            "declared": str(snapshot.get("declared") or proposal.risk_level.value),
            "classified": classified.value,
            "effective": effective.value,
            "matched_rule": (
                current.matched_rule
                if effective is current.effective
                else str(snapshot.get("matched_rule") or current.matched_rule)
            ),
            "policy_version": current.policy_version,
            "required_signatures": required,
        }
        reason_code, reason_text = approval_floor_change_reason(
            proposal,
            old_snapshot=persisted_old,
            old_effective=existing_effective,
            old_required_signatures=old_required_signatures,
            old_required_approvals=old_required_approvals,
            new_effective=effective,
            new_required_signatures=required,
            recorded_approvals=recorded_approvals,
            floor=self.required_signatures or 1,
            current=current,
        )
        event_detail: Mapping[str, object] = (
            event.detail
            if event is not None and isinstance(event.detail, Mapping) else {}
        )
        resolved_actor = actor_id or (event.actor if event is not None else None)
        if event is not None:
            approval_event_ref = event.event_ref
            occurred_at = event.occurred_at.isoformat()
            actor = str(resolved_actor or "system:manual-floor-reconcile")
        else:
            # 无审批事件可绑定时，事件依据明确标注为人工对账并带上目标门槛，
            # 既避免伪造审批事件，也允许同一提案后续再次调高门槛时追加成链。
            approval_event_ref = (
                f"{_MANUAL_FLOOR_EVENT_PREFIX}{proposal_ref}:to-{required}"
            )
            occurred_at = utcnow().isoformat()
            actor = str(resolved_actor or "system:manual-floor-reconcile")
        detail_request = str(event_detail.get("request_id") or "").strip() or None
        resolved_request_id = (
            (str(request_id).strip() if request_id else None)
            or detail_request
            or approval_event_ref
        )
        provisional_raw = _json(updated)
        self.connection.execute(
            "UPDATE change_request SET risk_level = ?, required_approvals = ? "
            "WHERE chg_code = ?",
            (effective.value.lower(), required, proposal_ref),
        )
        placeholders = ", ".join("?" for _ in _FLOOR_HISTORY_COLUMNS[1:])
        cursor = self.connection.execute(
            f"INSERT INTO {_FLOOR_HISTORY_TABLE} "
            f"({', '.join(_FLOOR_HISTORY_COLUMNS[1:])}) VALUES ({placeholders})",
            (
                proposal_ref, approval_event_ref, resolved_request_id, actor,
                reason_code, reason_text, old_present, old_source,
                old_raw, _sha256_text(old_raw) if old_raw is not None else None,
                old_declared, existing_classified.value, existing_effective.value,
                old_matched_rule, old_policy_version,
                old_required_signatures, old_required_approvals,
                provisional_raw, _sha256_text(provisional_raw),
                str(updated["declared"]), str(updated["classified"]),
                str(updated["effective"]), str(updated["matched_rule"]),
                str(updated["policy_version"]), int(updated["required_signatures"]),
                required, occurred_at,
            ),
        )
        # 将审计行号写入当前快照，形成「审批事件 → 审计行 → 当前快照」的可核验
        # 链条：删除/截断历史行或替换当前快照都会在 get() 中被发现。
        history_id = int(cursor.lastrowid)
        linked = {**updated, "approval_floor_history_id": history_id}
        linked_raw = self._save_risk_snapshot(proposal_ref, linked)
        self.connection.execute(
            f"UPDATE {_FLOOR_HISTORY_TABLE} SET new_snapshot_json = ?, "
            "new_snapshot_sha256 = ? WHERE history_id = ?",
            (linked_raw, _sha256_text(linked_raw), history_id),
        )
        return linked

    def _load_risk_snapshot(self, proposal_ref: str) -> dict[str, object] | None:
        row = self.connection.execute(
            "SELECT decision_json FROM handoff_proposal_risk WHERE proposal_ref = ?",
            (proposal_ref,),
        ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def _floor_history_rows(self, proposal_ref: str) -> list[tuple]:
        exists = self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (_FLOOR_HISTORY_TABLE,),
        ).fetchone()
        if exists is None:
            return []
        return list(self.connection.execute(
            f"SELECT {', '.join(_FLOOR_HISTORY_COLUMNS)} FROM {_FLOOR_HISTORY_TABLE} "
            "WHERE proposal_ref = ? ORDER BY history_id",
            (proposal_ref,),
        ).fetchall())

    @staticmethod
    def _floor_snapshot_matches(
        snapshot: Mapping[str, object],
        *,
        declared: str,
        classified: str,
        effective: str,
        matched_rule: str,
        policy_version: str,
        required_signatures: int,
        strict: bool,
    ) -> bool:
        def equal(key: str, expected: object, *, upper: bool = False) -> bool:
            if key not in snapshot:
                return not strict
            actual = snapshot.get(key)
            if upper:
                return str(actual).strip().upper() == str(expected).strip().upper()
            if key == "required_signatures":
                if isinstance(actual, bool):
                    return False
                try:
                    return int(actual) == int(expected)
                except (TypeError, ValueError):
                    return False
            return str(actual) == str(expected)

        return all((
            equal("declared", declared, upper=True),
            equal("classified", classified, upper=True),
            equal("effective", effective, upper=True),
            equal("matched_rule", matched_rule),
            equal("policy_version", policy_version),
            equal("required_signatures", required_signatures),
        ))

    def _verify_floor_event(
        self, proposal_ref: str, event_ref: str, actor: str, occurred_at: str,
    ) -> None:
        """审计行的 actor/request/事件依据必须能回溯到真实 APPROVE 事件。"""
        if event_ref.startswith(_MANUAL_FLOOR_EVENT_PREFIX):
            return
        row = self.connection.execute(
            "SELECT e.event_type, e.actor, e.occurred_at, d.detail_json "
            "FROM proposal_lifecycle_event AS e "
            "JOIN change_request AS r ON r.id = e.proposal_id "
            "LEFT JOIN handoff_proposal_event_detail AS d ON d.event_id = e.id "
            "WHERE r.chg_code = ? AND e.event_code = ?",
            (proposal_ref, event_ref),
        ).fetchone()
        if row is None:
            raise ProposalPersistenceError("会签门槛审计缺少对应的审批事件依据")
        if row[0] != "APPROVAL" or row[1] != actor or row[2] != occurred_at:
            raise ProposalPersistenceError("会签门槛审计与审批事件事实不一致")
        detail = json.loads(row[3]) if row[3] is not None else {}
        if not isinstance(detail, dict) or detail.get("decision") != "APPROVE":
            raise ProposalPersistenceError("会签门槛审计只能由批准事件触发")

    def _parse_floor_history(self, proposal_ref: str) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        previous_new: dict[str, object] | None = None
        first = True
        for row in self._floor_history_rows(proposal_ref):
            (
                history_id, ref, approval_event_ref, request_id, actor, reason_code, reason,
                old_present, old_source, old_raw, old_sha,
                old_declared, old_classified, old_effective, old_matched_rule,
                old_policy_version, old_required_signatures, old_required_approvals,
                new_raw, new_sha,
                new_declared, new_classified, new_effective, new_matched_rule,
                new_policy_version, new_required_signatures, new_required_approvals,
                occurred_at,
            ) = row
            if ref != proposal_ref:
                raise ProposalPersistenceError("会签门槛审计记录与提案不一致")
            if not reason or reason_code not in FLOOR_REASON_CODES:
                raise ProposalPersistenceError("会签门槛审计原因无效")
            if not actor or not request_id or not approval_event_ref:
                raise ProposalPersistenceError("会签门槛审计缺少操作者或事件依据")
            if bool(old_present) != (old_raw is not None):
                raise ProposalPersistenceError("会签门槛审计缺少原快照存在性依据")
            if old_present:
                if old_source != "handoff_proposal_risk" or old_sha != _sha256_text(str(old_raw)):
                    raise ProposalPersistenceError("会签门槛审计原快照摘要不一致")
                try:
                    old_snapshot = json.loads(str(old_raw))
                except (TypeError, ValueError) as exc:
                    raise ProposalPersistenceError("会签门槛审计原快照无法解析") from exc
                if not isinstance(old_snapshot, dict):
                    raise ProposalPersistenceError("会签门槛审计原快照格式无效")
                if not self._floor_snapshot_matches(
                    old_snapshot,
                    declared=str(old_declared), classified=str(old_classified),
                    effective=str(old_effective), matched_rule=str(old_matched_rule),
                    policy_version=str(old_policy_version),
                    required_signatures=int(old_required_signatures), strict=False,
                ):
                    raise ProposalPersistenceError("会签门槛审计原快照与记录字段不一致")
                old_marker = old_snapshot.get("approval_floor_history_id")
                if first:
                    if old_marker is not None:
                        raise ProposalPersistenceError("会签门槛审计快照链缺少前序记录")
                elif old_snapshot != previous_new:
                    raise ProposalPersistenceError("会签门槛审计快照链断裂")
            else:
                if old_source != "change_request" or old_sha is not None:
                    raise ProposalPersistenceError("会签门槛审计无快照记录来源无效")
                if not first:
                    raise ProposalPersistenceError("会签门槛审计只有首次变更可以没有原快照")
                old_snapshot = None
            if new_sha != _sha256_text(str(new_raw)):
                raise ProposalPersistenceError("会签门槛审计新快照摘要不一致")
            try:
                new_snapshot = json.loads(str(new_raw))
            except (TypeError, ValueError) as exc:
                raise ProposalPersistenceError("会签门槛审计新快照无法解析") from exc
            if not isinstance(new_snapshot, dict) or not self._floor_snapshot_matches(
                new_snapshot,
                declared=str(new_declared), classified=str(new_classified),
                effective=str(new_effective), matched_rule=str(new_matched_rule),
                policy_version=str(new_policy_version),
                required_signatures=int(new_required_signatures), strict=True,
            ):
                raise ProposalPersistenceError("会签门槛审计新快照与记录字段不一致")
            if int(new_required_approvals) != int(new_required_signatures):
                raise ProposalPersistenceError("会签门槛审计新门槛与快照签名数不一致")
            new_marker = new_snapshot.get("approval_floor_history_id")
            if (
                isinstance(new_marker, bool) or not isinstance(new_marker, int)
                or new_marker != int(history_id)
            ):
                raise ProposalPersistenceError("会签门槛审计快照链标识不一致")
            self._verify_floor_event(
                proposal_ref, str(approval_event_ref), str(actor), str(occurred_at),
            )
            items.append({
                "history_id": int(history_id),
                "proposal_ref": str(ref),
                "approval_event_ref": str(approval_event_ref),
                "request_id": str(request_id),
                "actor": str(actor),
                "reason_code": str(reason_code),
                "reason": str(reason),
                "occurred_at": str(occurred_at),
                "old_snapshot_present": bool(old_present),
                "old_snapshot_source": str(old_source),
                "old_snapshot": old_snapshot,
                "old_snapshot_sha256": str(old_sha) if old_sha is not None else None,
                "new_snapshot": new_snapshot,
                "new_snapshot_sha256": str(new_sha),
                "old_declared": str(old_declared),
                "old_classified": str(old_classified),
                "old_effective": str(old_effective),
                "old_risk": str(old_effective).lower(),
                "old_matched_rule": str(old_matched_rule),
                "old_policy_version": str(old_policy_version),
                "old_required_signatures": int(old_required_signatures),
                "old_required_approvals": int(old_required_approvals),
                "old_threshold": int(old_required_approvals),
                "new_declared": str(new_declared),
                "new_classified": str(new_classified),
                "new_effective": str(new_effective),
                "new_risk": str(new_effective).lower(),
                "new_matched_rule": str(new_matched_rule),
                "new_policy_version": str(new_policy_version),
                "new_required_signatures": int(new_required_signatures),
                "new_required_approvals": int(new_required_approvals),
                "new_threshold": int(new_required_approvals),
            })
            previous_new = new_snapshot
            first = False
        return items

    def get_approval_floor_history(self, proposal_ref: str) -> tuple[dict[str, object], ...]:
        """读取会签门槛调高审计历史（按发生顺序；含原/新快照与事件依据）。"""
        return tuple(self._parse_floor_history(proposal_ref))

    def get_risk_audit(self, proposal_ref: str) -> dict[str, object] | None:
        """回读当前快照、原始快照与门槛变更历史，供详情核验（只读）。"""
        record = self.get(proposal_ref)
        if record is None:
            return None
        history = self._parse_floor_history(proposal_ref)
        current = dict(record.risk_snapshot or {})
        persisted_current = self._load_risk_snapshot(proposal_ref) is not None
        stored = self.connection.execute(
            "SELECT current_approvals, required_approvals FROM change_request WHERE chg_code = ?",
            (proposal_ref,),
        ).fetchone()
        stored_required = (
            int(stored[1]) if stored is not None
            else int(current.get("required_signatures") or 0)
        )
        if history:
            first, latest = history[0], history[-1]
            if latest["new_snapshot"] != current:
                raise ProposalPersistenceError("当前风险快照与会签门槛审计不一致")
            original = first["old_snapshot"]
            source = str(first["old_snapshot_source"])
            original_state = {
                key: first[f"old_{key}"] for key in (
                    "declared", "classified", "effective", "matched_rule",
                    "policy_version", "required_signatures", "required_approvals",
                )
            }
            current_state = {
                key: latest[f"new_{key}"] for key in (
                    "declared", "classified", "effective", "matched_rule",
                    "policy_version", "required_signatures", "required_approvals",
                )
            }
        else:
            original = dict(current) if persisted_current else None
            source = "handoff_proposal_risk" if persisted_current else "change_request"
            original_state = {
                "declared": str(current.get("declared") or ""),
                "classified": str(current.get("classified") or ""),
                "effective": str(current.get("effective") or ""),
                "matched_rule": str(current.get("matched_rule") or ""),
                "policy_version": str(current.get("policy_version") or ""),
                "required_signatures": int(current.get("required_signatures") or 0),
                "required_approvals": stored_required,
            }
            current_state = dict(original_state)
        audit: dict[str, object] = {
            "proposal_ref": proposal_ref,
            "current_snapshot": current,
            "current_snapshot_persisted": persisted_current,
            "original_snapshot": original,
            "original_snapshot_present": original is not None,
            "original_snapshot_source": source,
            "history": history,
            "history_count": len(history),
            "verified": True,
        }
        for prefix, state in (("original", original_state), ("current", current_state)):
            audit[f"{prefix}_declared"] = str(state["declared"])
            audit[f"{prefix}_classified"] = str(state["classified"])
            audit[f"{prefix}_effective"] = str(state["effective"])
            audit[f"{prefix}_risk"] = str(state["effective"]).lower()
            audit[f"{prefix}_matched_rule"] = str(state["matched_rule"])
            audit[f"{prefix}_policy_version"] = str(state["policy_version"])
            audit[f"{prefix}_required_signatures"] = int(state["required_signatures"])
            audit[f"{prefix}_required_approvals"] = int(state["required_approvals"])
        return audit

    @staticmethod
    def _event(row: tuple[str, str, str, str, str, str, str, str | None]) -> ProposalLifecycleEvent:
        event_ref, proposal_ref, at, event_type, actor, prior, resulting, detail = row
        return ProposalLifecycleEvent(
            event_ref, proposal_ref, datetime.fromisoformat(at), event_type, actor,
            _RUNNER_STATUS.get(prior, prior), _RUNNER_STATUS.get(resulting, resulting),
            json.loads(detail) if detail is not None else None,
        )

    def get(self, proposal_ref: str) -> ProposalRecord | None:
        row = self.connection.execute(
            "SELECT d.payload, q.event_ref, q.occurred_at "
            "FROM handoff_proposal_queue AS q JOIN handoff_proposal_draft AS d "
            "ON d.proposal_ref = q.proposal_ref WHERE q.proposal_ref = ?", (proposal_ref,),
        ).fetchone()
        if row is None:
            return None
        payload, event_ref, at = row
        initial = ProposalLifecycleEvent(event_ref, proposal_ref, datetime.fromisoformat(at))
        later = tuple(self._event(row) for row in self.connection.execute(
            self._EVENT_SELECT + " WHERE q.proposal_ref = ? ORDER BY e.id", (proposal_ref,),
        ))
        record = _record(payload, initial)
        stored = self.connection.execute(
            "SELECT risk_level, required_approvals FROM change_request WHERE chg_code = ?",
            (proposal_ref,),
        ).fetchone()
        snapshot = self._load_risk_snapshot(proposal_ref)
        if snapshot is None:
            # 无入队快照的旧记录：以库中已存的 risk_level / required_approvals 为准，
            # 不用当前策略重算，保证策略升级或重启后仍可读取。
            if stored is not None:
                effective = RiskLevel(str(stored[0]).upper())
                snapshot = {
                    "declared": record.submission.proposal.risk_level.value,
                    "classified": effective.value,
                    "effective": effective.value,
                    "matched_rule": "legacy-stored",
                    "policy_version": "legacy",
                    "required_signatures": int(stored[1]),
                }
        elif stored is not None:
            # 入队快照存在：重启后校验既定风险/审批门槛未被改写（不按当前策略重算）
            expected = max(self.required_signatures or 1, int(snapshot["required_signatures"]))
            if int(stored[1]) != expected:
                raise ProposalPersistenceError("重开库时禁止改写既定会签门槛")
            if str(stored[0]).upper() != str(snapshot["effective"]).upper():
                raise ProposalPersistenceError("重开库时禁止改写既定风险等级")
        history = self._parse_floor_history(proposal_ref)
        if history:
            # 门槛调高审计与当前快照必须首尾一致：最新 new snapshot 即当前快照，
            # 原快照/策略版本/审批事件依据已在 _parse_floor_history 中核验。
            if snapshot is None or snapshot != history[-1]["new_snapshot"]:
                raise ProposalPersistenceError("重开库时禁止改写会签门槛审计后的当前风险快照")
            if stored is None:
                raise ProposalPersistenceError("会签门槛审计缺少对应的审批主记录")
        elif (
            snapshot is not None
            and snapshot.get("approval_floor_history_id") is not None
        ):
            # 当前快照带有审计行链标识，却读不到对应历史：绝不静默回退。
            raise ProposalPersistenceError("会签门槛审计历史缺失，禁止静默回退到被改写的快照")
        return replace(record, later_events=later, risk_snapshot=snapshot)

    def get_event(self, event_ref: str) -> ProposalLifecycleEvent | None:
        row = self.connection.execute(
            "SELECT proposal_ref, occurred_at FROM handoff_proposal_queue WHERE event_ref = ?",
            (event_ref,),
        ).fetchone()
        if row is not None:
            return ProposalLifecycleEvent(event_ref, row[0], datetime.fromisoformat(row[1]))
        row = self.connection.execute(
            self._EVENT_SELECT + " WHERE e.event_code = ?", (event_ref,),
        ).fetchone()
        return self._event(row) if row is not None else None

    def list_for_run(self, run_id: str) -> tuple[ProposalRecord, ...]:
        return tuple(
            record
            for (ref,) in self.connection.execute(
                "SELECT q.proposal_ref FROM handoff_proposal_queue AS q "
                "JOIN handoff_proposal_draft AS d ON d.proposal_ref = q.proposal_ref "
                "WHERE d.run_id = ? ORDER BY d.round, q.proposal_id", (run_id,),
            )
            if (record := self.get(ref)) is not None
        )

    def list_all(self) -> tuple[ProposalRecord, ...]:
        """Read all queued formal proposals in stable queue order."""
        return tuple(
            record
            for (ref,) in self.connection.execute(
                "SELECT q.proposal_ref FROM handoff_proposal_queue AS q "
                "JOIN handoff_proposal_draft AS d ON d.proposal_ref = q.proposal_ref "
                "ORDER BY d.round, q.proposal_id",
            )
            if (record := self.get(ref)) is not None
        )

    def get_archive(self, proposal_ref: str) -> EvolutionArchive | None:
        row = self.connection.execute(
            "SELECT a.verdict FROM evolution_archive AS a "
            "JOIN handoff_proposal_queue AS q ON q.proposal_id = a.proposal_id "
            "WHERE q.proposal_ref = ?", (proposal_ref,),
        ).fetchone()
        if row is None:
            return None
        record = self.get(proposal_ref)
        if record is None:
            raise ProposalPersistenceError("正式档案缺少来源提案")
        final_status = "CONFIRMED" if row[0] == "gain_confirmed" else "EXPIRED"
        verdict = next((
            event for event in record.later_events
            if event.event_type == "VERIFICATION" and event.prior_status == "VERIFYING"
            and event.resulting_status == final_status
        ), None)
        if verdict is None:
            raise ProposalPersistenceError("正式档案缺少判定事件")
        return EvolutionArchive(
            proposal_ref.replace("proposal:", "evolution-archive:", 1), record, verdict,
        )

    def record_rollback_closeout(
        self, proposal_ref: str, *, cycle_id: str, rollback_ref: str, batch: dict,
        source_run_id: str | None = None,
    ) -> dict:
        """Record separate rollback-recovery closure; never labelled gain_confirmed.

        Stored in its own table so the existing gain archive CHECK constraint and
        semantics remain unchanged.  Idempotent by (proposal_ref, cycle_id).
        """
        from openkb_eval.evolve.context import utcnow
        archive_ref = f"rollback-recovery:{proposal_ref}:{cycle_id}"
        with self._write("撤销恢复归档写入失败"):
            conn = self.connection
            conn.execute(
                "CREATE TABLE IF NOT EXISTS rollback_recovery_archive ("
                "archive_ref TEXT PRIMARY KEY, proposal_ref TEXT NOT NULL, cycle_id TEXT NOT NULL, "
                "rollback_ref TEXT NOT NULL, source_run_id TEXT, task_id TEXT, batch_json TEXT NOT NULL, "
                "verdict TEXT NOT NULL CHECK (verdict IN ('recovery_verified','recovery_incomplete')), "
                "archived_at TEXT NOT NULL, UNIQUE(proposal_ref, cycle_id))"
            )
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(rollback_recovery_archive)")
            }
            if "source_run_id" not in columns:
                conn.execute(
                    "ALTER TABLE rollback_recovery_archive ADD COLUMN source_run_id TEXT"
                )
            existing = conn.execute(
                "SELECT archive_ref, proposal_ref, cycle_id, rollback_ref, source_run_id, task_id, "
                "batch_json, verdict, archived_at "
                "FROM rollback_recovery_archive WHERE proposal_ref=? AND cycle_id=?",
                (proposal_ref, cycle_id),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO rollback_recovery_archive(archive_ref, proposal_ref, cycle_id, rollback_ref, "
                    "source_run_id, task_id, batch_json, verdict, archived_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (archive_ref, proposal_ref, cycle_id, rollback_ref, source_run_id,
                     str(batch.get("task_id") or "") or None,
                     _json(batch), "recovery_verified", utcnow().isoformat()),
                )
                existing = conn.execute(
                    "SELECT archive_ref, proposal_ref, cycle_id, rollback_ref, source_run_id, task_id, "
                    "batch_json, verdict, archived_at "
                    "FROM rollback_recovery_archive WHERE proposal_ref=? AND cycle_id=?",
                    (proposal_ref, cycle_id),
                ).fetchone()
            return {"archive_ref": existing[0], "proposal_ref": existing[1], "cycle_id": existing[2],
                    "rollback_ref": existing[3], "source_run_id": existing[4], "task_id": existing[5],
                    "batch": json.loads(existing[6]), "verdict": existing[7],
                    "archived_at": existing[8], "kind": "rollback_recovery_not_gain"}

    def get_rollback_recovery(
        self, proposal_ref: str, *, cycle_id: str | None = None,
    ) -> dict | None:
        """Read the separate rollback-recovery archive (never a gain verdict)."""
        table = self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rollback_recovery_archive'"
        ).fetchone()
        if table is None:
            return None
        query = (
            "SELECT archive_ref, proposal_ref, cycle_id, rollback_ref, source_run_id, task_id, "
            "batch_json, verdict, archived_at FROM rollback_recovery_archive WHERE proposal_ref = ?"
        )
        params: tuple[object, ...] = (proposal_ref,)
        if cycle_id is not None:
            query += " AND cycle_id = ?"
            params += (cycle_id,)
        query += " ORDER BY archived_at DESC LIMIT 1"
        row = self.connection.execute(query, params).fetchone()
        if row is None:
            return None
        return {"archive_ref": row[0], "proposal_ref": row[1], "cycle_id": row[2],
                "rollback_ref": row[3], "source_run_id": row[4], "task_id": row[5],
                "batch": json.loads(row[6]), "verdict": row[7], "archived_at": row[8],
                "kind": "rollback_recovery_not_gain"}

    def _append_lifecycle_event(
        self,
        proposal_ref: str,
        decide: Callable[[ProposalRecord], ProposalLifecycleEvent],
    ) -> ProposalEventResult | None:
        with self._write("正式提案生命周期事件写入失败"):
            record = self.get(proposal_ref)
            if record is None:
                return None
            event = decide(record)
            if event in record.history:
                return ProposalEventResult(record, event, created=False)
            if event.proposal_ref != proposal_ref or event.prior_status != record.status.value:
                raise ProposalPersistenceError("追加事件与提案或当前状态不一致")
            updated_snapshot: dict[str, object] | None = None
            if (
                event.event_type == "APPROVAL" and event.detail
                and event.detail.get("decision") == "APPROVE"
                and event.resulting_status in ("PENDING", "APPROVED")
            ):
                # 事件尚未落库，但在同一事务中随后写入；审计行绑定其 event_ref、
                # actor 与 occurred_at，合入后 get()/get_risk_audit() 可回查核验。
                updated_snapshot = self._raise_pending_approval_floor(
                    record, event=event,
                )
            # New approvals and implementations require intact action evidence.
            # A rollback is a safety recovery: the lifecycle layer still checks
            # actor authorization, the original implementation receipt, target
            # version and snapshot before a real receipt can be stored. Do not
            # let damaged historical action evidence block that recovery path.
            allow_recovery = (
                event.event_type == "ROLLBACK"
                and record.status in (
                    ProposalStatus.APPLIED, ProposalStatus.VERIFYING,
                    ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED,
                )
            )
            if not allow_recovery:
                draft = self.connection.execute(
                    "SELECT loop_id, evidence_codes_json FROM handoff_proposal_draft "
                    "WHERE proposal_ref = ?", (proposal_ref,),
                ).fetchone()
                if draft is None:
                    raise ProposalPersistenceError("提案缺少证据映射")
                self._validate_draft_evidence(
                    self.connection, loop_id=draft[0], evidence_codes_json=draft[1],
                    submission=record.submission,
                )
            else:
                draft = self.connection.execute(
                    "SELECT loop_id, evidence_codes_json FROM handoff_proposal_draft "
                    "WHERE proposal_ref = ?", (proposal_ref,),
                ).fetchone()
                try:
                    if draft is None:
                        raise ProposalPersistenceError("提案缺少证据映射")
                    self._validate_draft_evidence(
                        self.connection, loop_id=draft[0], evidence_codes_json=draft[1],
                        submission=record.submission,
                    )
                except ProposalPersistenceError as exc:
                    # Keep recovery possible, but never silently ignore damaged
                    # historical evidence: persist an auditable anomaly row.
                    self.connection.execute(
                        "CREATE TABLE IF NOT EXISTS handoff_recovery_audit ("
                        "audit_id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_ref TEXT NOT NULL, "
                        "event_type TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL)"
                    )
                    self.connection.execute(
                        "INSERT INTO handoff_recovery_audit "
                        "(proposal_ref, event_type, reason, created_at) VALUES (?, ?, ?, ?)",
                        (proposal_ref, event.event_type, str(exc)[:1000], utcnow().isoformat()),
                    )
            self._store_event(record, event)
            current = replace(
                record,
                later_events=(*record.later_events, event),
                risk_snapshot=(
                    updated_snapshot if updated_snapshot is not None else record.risk_snapshot
                ),
            )
            return ProposalEventResult(current, event, created=True)

    def _store_event(self, record: ProposalRecord, event: ProposalLifecycleEvent) -> None:
        conn = self.connection
        row = conn.execute(
            "SELECT id, loop_id, status, current_approvals FROM change_request WHERE chg_code = ?",
            (record.proposal_ref,),
        ).fetchone()
        if row is None:
            raise ProposalPersistenceError("已入队提案缺少正式正文")
        proposal_id, loop_id, prior, approvals = row
        if _RUNNER_STATUS.get(prior, prior) != event.prior_status:
            raise ProposalPersistenceError("正式提案状态与事件历史不一致")
        detail = event.detail or {}
        occurred_at = event.occurred_at.isoformat()
        decided_at = None
        reject_reason = None
        if event.event_type == "APPROVAL":
            decision = detail["decision"]
            # The legacy ``change_approval`` projection has exactly two slots
            # (first/second, enforced by the v1.3 CHECK + UNIQUE constraint).
            # D-1 normally needs two signatures; when an explicitly configured
            # floor is higher than two, the authoritative complete signature
            # set lives in proposal_lifecycle_event and this two-slot legacy
            # projection keeps only the first two decisions instead of failing
            # or overwriting the second signer.
            if decision in ("APPROVE", "REJECT") and approvals < 2:
                conn.execute(
                    "INSERT INTO change_approval (change_request_id, approval_role, approver, "
                    "approver_title, decision, note, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        proposal_id, "second" if approvals else "first", event.actor,
                        detail["role"], "approved" if decision == "APPROVE" else "rejected",
                        detail["reason"], occurred_at,
                    ),
                )
            approvals += int(decision == "APPROVE")
            if event.resulting_status != "PENDING":
                decided_at = occurred_at
            if decision == "REJECT":
                reject_reason = detail["reason"]
        resulting = _FORMAL_STATUS.get(event.resulting_status, event.resulting_status)
        if resulting == "pending" and approvals:
            resulting = "partially_approved"
        rollback = None
        if event.event_type == "ROLLBACK":
            rollback = _FORMAL_ROLLBACK[RollbackStatus(str(detail["rollback_status"]))]
        detail_ref = (
            f"handoff-proposal-event:{event.event_ref}" if event.detail is not None else None
        )
        cursor = conn.execute(
            "INSERT INTO proposal_lifecycle_event (event_code, proposal_id, event_type, actor, "
            "occurred_at, prior_status, resulting_status, detail_ref) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event.event_ref, proposal_id, event.event_type, event.actor, occurred_at,
                prior, resulting, detail_ref,
            ),
        )
        if event.detail is not None:
            conn.execute(
                "INSERT INTO handoff_proposal_event_detail (event_id, detail_json) VALUES (?, ?)",
                (cursor.lastrowid, _json(event.detail)),
            )
        event_refs = [item.event_ref for item in record.later_events] + [event.event_ref]
        conn.execute(
            "UPDATE change_request SET status = ?, current_approvals = ?, "
            "decided_at = COALESCE(?, decided_at), reject_reason = COALESCE(?, reject_reason), "
            "rollback_status = COALESCE(?, rollback_status), lifecycle_event_refs_json = ? "
            "WHERE id = ?",
            (
                resulting, approvals, decided_at, reject_reason, rollback,
                _json(event_refs), proposal_id,
            ),
        )
        if (
            event.event_type == "VERIFICATION" and event.prior_status == "VERIFYING"
            and event.resulting_status in ("CONFIRMED", "EXPIRED")
        ):
            self._archive(record, event, loop_id, proposal_id)
        if rollback == "ROLLED_BACK":
            conn.execute(
                "UPDATE evolution_archive SET rollback_at = ? WHERE proposal_id = ?",
                (occurred_at, proposal_id),
            )

    def _archive(
        self, record: ProposalRecord, event: ProposalLifecycleEvent, loop_id: int | None,
        proposal_id: int,
    ) -> None:
        if loop_id is None:
            raise ProposalPersistenceError("正式归档缺少来源进化循环")
        conn = self.connection
        if conn.execute(
            "SELECT 1 FROM evolution_archive WHERE loop_id = ?", (loop_id,),
        ).fetchone() is not None:
            raise ProposalPersistenceError("SQLite v1.2 每个进化循环只允许一条正式归档")
        cycles = _cycles(record)
        if not cycles:
            raise ProposalPersistenceError("正式归档缺少已锁定的观察窗口")
        verdict = "gain_confirmed" if event.resulting_status == "CONFIRMED" else "falsified"
        conn.execute(
            "INSERT INTO evolution_archive (loop_id, proposal_id, verdict, improvement_path, "
            "observation_start, observation_end, closed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                loop_id, proposal_id, verdict, record.submission.proposal.target_component,
                cycles[0].starts_at.isoformat(), cycles[-1].ends_at.isoformat(),
                event.occurred_at.isoformat(),
            ),
        )
