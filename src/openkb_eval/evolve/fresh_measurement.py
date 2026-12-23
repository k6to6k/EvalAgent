"""N1: formal-entry fresh measurement through the real repository Runner.

Flow (single authenticated management request)::

    POST /api/v1/measurements
      -> deterministic request_id / MEASURE-task / per-request output dir
      -> ReportStoreRetestProvider (lease + ledger) launches metrics_run_adapter
         with --adapter-id fg_whitebox --target-id fastgpt --metric-ids <locked>
      -> runner calls 8110 /probe/v1/retrieve, writes its own report_store.db + RUN
      -> provider reads back the newly produced batch and records ledger
      -> agent_sync projects that exact report store into the management DB
         (management_run_origin records request/task/cycle/purpose/source)
      -> response and GET /measurements/{id} expose RUN/batch/metrics/origin

No report store is ever copied by hand, no shared ``eval/report_store.db`` is
used as a retest source, and the unavailable FastGPT effective version is
recorded as an explicit unverified observation sentinel (not a real version,
not a change-deployment receipt, not a gain confirmation).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
import json
import re
import sqlite3

from openkb_eval.agent_core.models import MetricResultStatus
from openkb_eval import agent_sync as _agent_sync
from openkb_eval.evolve.management.common import ApiError, RequestMeta
from openkb_eval.metric_driver.stats_rules import K_BY_METRIC
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
from openkb_eval.evolve.report_store_retest import (
    ReportStoreRetestProvider, scan_report_store,
)
from openkb_eval.evolve.retest_runner_compat import probe_runner_capabilities
from openkb_eval.evolve.verification_metric import RetestBinding, VerificationCycle, VerificationRequest

_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
_MAX_CYCLE_DAYS = 30
HANDOFF_SCHEMA = "openkb.eval-new-measurement-handoff.v1"
SAME_WINDOW_BASELINE_ADVICE = (
    "评测侧 2026-12-23 回复 L55：若窗口内还要做注入/其他写入，建议窗口开始时用同一配置"
    "再取一份基线作为同窗口对照；RUN-20261220-0002 为历史前测基线。"
    "本测量只读，沿用历史基线；注入/收益前后对照不得把它当同窗口 before。"
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _read_ledger_row(provider: ReportStoreRetestProvider, identifier: str) -> sqlite3.Row | None:
    path = Path(provider.ledger_path)
    if not path.is_file():
        return None
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        candidates = [identifier, f"measurement:{identifier}"]
        row = conn.execute(
            "SELECT * FROM retest_requests WHERE request_id = ? OR task_id = ? ORDER BY rowid LIMIT 1",
            (candidates[0], identifier),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM retest_requests WHERE request_id = ? OR task_id = ? ORDER BY rowid LIMIT 1",
                (candidates[1], identifier),
            ).fetchone()
        return row
    finally:
        conn.close()


def _file_sha256(path: Path) -> str | None:
    import hashlib

    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _per_case_summary(out_dir: Path, run_id: str) -> dict[str, Any]:
    """Metadata only: question text/gold/citations stay in the controlled runtime."""
    path = out_dir / "runs" / f"{run_id}.cases.jsonl"
    rows = 0
    if path.is_file():
        try:
            rows = sum(1 for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip())
        except OSError:
            rows = 0
    return {
        "path": f"runs/{run_id}.cases.jsonl",
        "rows": rows,
        "sha256": _file_sha256(path),
        "content_included": False,
        "note": "逐题文件在请求独立目录/runtime 内留档；响应与交接包只放路径、行数与 SHA256，不复制题目/答案原文",
    }


def build_eval_handoff(
    *,
    out_dir: Path,
    run_id: str,
    task_id: str,
    batch_id: str,
    metric_ids: Sequence[str],
    metric_versions: Mapping[str, str] | None,
    target_id: str,
    adapter_id: str,
    track: str,
    dataset_id: str,
    dataset_version: str,
    qa_sha256: str | None,
    merged_qa_rows: int,
    k: int,
    system_version_sentinel: str,
    source_task_id: str | None,
    source_batch_id: str | None,
) -> dict[str, Any]:
    """Build the handoff block requested by the evaluation-side reply (L68-L90).

    Required at least: task_id, batch_id, adapter_id, target, dataset+version,
    metric, trigger=T2, formal=true, per-case results, version fingerprints.
    The block is derived from the real RUN artifact; missing evidence makes
    ``required_fields_complete`` false instead of filling placeholders.
    """
    run_path = out_dir / "runs" / f"{run_id}.json"
    run: dict[str, Any] = {}
    try:
        loaded = json.loads(run_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            run = loaded
    except (OSError, ValueError):
        run = {}
    formal = run.get("formal") if isinstance(run.get("formal"), bool) else None
    trigger_level = run.get("trigger_level") if isinstance(run.get("trigger_level"), str) else None
    versions = run.get("versions") if isinstance(run.get("versions"), dict) else {}
    dataset = run.get("dataset") if isinstance(run.get("dataset"), dict) else {}
    corpus = run.get("corpus") if isinstance(run.get("corpus"), dict) else {}
    kb = run.get("kb") if isinstance(run.get("kb"), dict) else {}
    cases = _per_case_summary(out_dir, run_id)
    run_dataset_sha = dataset.get("sha256") if isinstance(dataset.get("sha256"), str) else None
    version_fingerprints = {
        "run_versions": versions,
        "probe_version": versions.get("probe_version"),
        "dataset_sha256": run_dataset_sha,
        "dataset_version": dataset_version,
        "corpus": {
            "kb": kb.get("name"),
            "n_docs": corpus.get("n_docs"),
            "n_chunks": corpus.get("n_chunks"),
            "version_hash": corpus.get("versionHash"),
            "indexed_at": corpus.get("indexed_at"),
            "overlay_docs": corpus.get("overlay_docs"),
            "n_collections": corpus.get("n_collections"),
        },
        "metric_versions": dict(metric_versions or {}),
        "system_version": {
            "bound": False,
            "value": None,
            "sentinel": system_version_sentinel,
        },
        "note": "FastGPT 生效版本未提供；system_version 以 unverified 哨兵记录，不代表生效版本或收益确认",
    }
    required = {
        "task_id": task_id or None,
        "batch_id": batch_id or None,
        "adapter_id": adapter_id or None,
        "target_id": target_id or None,
        "track": track or None,
        "dataset": {
            "dataset_id": dataset_id or None,
            "dataset_version": dataset_version or None,
            "sha256": qa_sha256,
            "merged_qa_rows": merged_qa_rows,
            "run_dataset_sha256": run_dataset_sha,
        },
        "metric_ids": list(metric_ids),
        "k": k,
        "trigger_level": trigger_level,
        "formal": formal,
        "per_case_results": cases,
        "version_fingerprints": version_fingerprints,
    }
    missing: list[str] = []
    for field in ("task_id", "batch_id", "adapter_id", "target_id", "dataset_id", "dataset_version", "track"):
        value = required["dataset"].get(field) if field in {"dataset_id", "dataset_version"} else required.get(field)
        if not value:
            missing.append(field)
    if not required["metric_ids"]:
        missing.append("metric_ids")
    if formal is not True:
        missing.append("formal")
    if trigger_level != "T2":
        missing.append("trigger_level(T2)")
    if not cases.get("rows") or not cases.get("sha256"):
        missing.append("per_case_results")
    if not versions or not versions.get("probe_version"):
        missing.append("version_fingerprints.versions")
    if not (run_dataset_sha and qa_sha256 and run_dataset_sha == qa_sha256):
        missing.append("dataset.sha256")
    if not (corpus.get("n_docs") and corpus.get("n_chunks")):
        missing.append("corpus.n_docs/n_chunks")
    if not corpus.get("versionHash"):
        missing.append("corpus.versionHash")
    versions_separated = {
        "dataset_sha256": qa_sha256,
        "dataset_version": dataset_version,
        "corpus_version_hash": corpus.get("versionHash"),
        "retrieval_service_effective_version": {
            "value": None,
            "status": "unavailable",
            "reason": "FastGPT 仅暴露只读 query/retrieve/audit，无受控版本读取接口；不把哨兵或本地 JSON 当生效版本（评测侧 L15-L18）",
        },
        "runner_system_version_sentinel": system_version_sentinel,
        "executor_receipt": {
            "value": None,
            "status": "not_applicable",
            "reason": "N1 为只读新测量，未执行受控变更，无执行器回执",
        },
        "same_window_baseline": {
            "available": False,
            "validated": False,
            "reason": "窗口未开始/未取得同窗新基线；当前仅 D1 历史前测（评测侧 L55）。注入或收益前后对照不得把历史 D1 当同窗口 before",
        },
    }
    return {
        "schema": HANDOFF_SCHEMA,
        "requirements_source": "评测侧 2026-12-23 回复 L68-L90（新测量方式被认可；请回传至少这些字段）",
        "required_fields": required,
        "required_fields_complete": not missing,
        "missing": missing,
        "versions": versions_separated,
        "run_artifact": {"path": f"runs/{run_id}.json", "present": bool(run), "sha256": _file_sha256(run_path)},
        "baseline": {
            "source_task_id": source_task_id,
            "source_batch_id": source_batch_id,
            "acceptance": "评测侧 2026-12-23 认可 RUN-20261220-0002/e5bc 为 QA-D1 正式前测基线；measurement_only=true",
            "measurement_only": True,
            "gain_confirmation_eligible": False,
            "same_window_baseline_advice": SAME_WINDOW_BASELINE_ADVICE,
        },
        "notes": [
            "逐题结果/原始题目只在请求独立目录/runtime 留档；本响应只回传逐题路径、行数、SHA256，不把题目/答案复制进交接包。",
            "formal/T2/版本指纹来自真实 RUN JSON；若文件缺失则 required_fields_complete=false，不用占位值补齐。",
        ],
    }


def build_separated_eligibility(closeout_eligible: bool) -> dict[str, Any]:
    """Keep read-only measurement eligibility separate from change/gain rights."""
    return {
        "read_only_measurement": {
            "eligible": bool(closeout_eligible),
            "basis": "锁定范围真实 completed + 目标指标 MEASURABLE + 题卷/版本/覆盖/可报性校验",
            "reasons": [] if closeout_eligible else ["锁定范围未全部满足；见 selection/metrics/ledger"],
        },
        "authorized_change": {
            "eligible": False,
            "reasons": [
                "FastGPT 无受控检索配置写/撤销协议；retrieval_config/retrieval_executor 未注册",
                "本请求只读新测量，未执行受控变更，无执行器回执",
            ],
        },
        "formal_gain": {
            "eligible": False,
            "reasons": [
                "无 FastGPT 生效版本/未执行受控变更",
                "无两周期观察",
                "D1 历史前测仅 measurement_only，不能作正式收益对照",
            ],
        },
    }


class FreshMeasurementService:
    """Manage formal fresh measurements and exact request readback."""

    def __init__(
        self, provider: ReportStoreRetestProvider, management_service: Any, *,
        metric_ids: Sequence[str] | None = None, k: int | None = None,
        max_cycle_days: int = _MAX_CYCLE_DAYS,
    ) -> None:
        self.provider = provider
        self.management = management_service
        self.metric_ids = tuple(metric_ids or provider.metric_ids)
        if set(self.metric_ids) != set(provider.metric_ids):
            raise ValueError("fresh measurement metric_ids 必须与 provider 锁定范围一致")
        self.k = int(k if k is not None else K_BY_METRIC.get(self.metric_ids[0], 5))
        if self.k != 5:
            raise ValueError("评测 K 固定为 5；不允许通过测量接口修改")
        self.max_cycle_days = int(max_cycle_days)
        self.ledger_path = Path(provider.ledger_path)

    # -------------------------------------------------------------- helpers
    def _ledger_row(self, identifier: str) -> sqlite3.Row | None:
        return _read_ledger_row(self.provider, identifier)

    @staticmethod
    def _request_from_row(row: sqlite3.Row) -> VerificationRequest:
        return VerificationRequest.model_validate_json(str(row["request_json"]))

    def _runner_capabilities(self) -> dict[str, Any]:
        caps = probe_runner_capabilities(self.provider.runner_script)
        return {
            **caps.as_dict(),
            "supports_metric_filter": caps.supports_metric_filter,
            "supports_identity_flags": caps.supports_identity_flags,
            "supports_fg_whitebox": caps.supports_fg_whitebox,
        }

    def readiness(self) -> dict[str, Any]:
        """Static wiring facts; network reachability is checked by capabilities."""
        caps = self._runner_capabilities()
        runner_ok = bool(
            caps.get("supports_identity_flags") and caps.get("supports_fg_whitebox")
            and caps.get("supports_metric_filter")
        )
        return {
            "wired": True,
            "runner_ok": runner_ok,
            "runner": caps,
            "runner_script": str(self.provider.runner_script),
            "base_url": self.provider.base_url,
            "target_id": self.provider.target_id,
            "adapter_id": self.provider.adapter_id,
            "track": self.provider.track,
            "dataset_id": self.provider.dataset_id,
            "dataset_version": self.provider.dataset_version,
            "metric_ids": list(self.metric_ids),
            "k": self.k,
            "formal": True,
            "system_version": "unverified:fastgpt-effective-version-unavailable",
            "system_version_bound": False,
            "measurements_dir": str(self.provider.retests_dir),
            "task_id_prefix": self.provider.task_id_prefix,
        }

    def _request_key(self, payload: Mapping[str, Any], meta: RequestMeta) -> str:
        raw = payload.get("request_key")
        if raw is None or str(raw).strip() == "":
            raw = meta.idempotency_key or meta.request_id
        key = str(raw).strip()
        if key.startswith("measurement:"):
            key = key[len("measurement:"):]
        if not _KEY_RE.fullmatch(key):
            raise ApiError(1002, "request_key/idempotency key 只能包含字母、数字及 _ . : -（1–120 字符）")
        return key

    def _validate_payload(self, payload: Any) -> dict[str, Any]:
        if payload is None:
            return {}
        if not isinstance(payload, Mapping):
            raise ApiError(1002, "请求体须为 JSON 对象")
        allowed = {"request_key", "metric_ids", "note"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ApiError(1002, f"不支持的字段：{unknown}；固定 K=5、target/dataset 由服务端锁定")
        body = dict(payload)
        requested = body.get("metric_ids")
        if requested is not None:
            if not isinstance(requested, list) or not requested or any(
                not isinstance(item, str) or not item.strip() for item in requested
            ):
                raise ApiError(1002, "metric_ids 须为非空字符串数组")
            if set(item.strip() for item in requested) != set(self.metric_ids):
                raise ApiError(
                    1002,
                    "本测量接口只允许锁定指标范围 " + ",".join(self.metric_ids) +
                    "；不得通过请求改写目标、数据集、K 或指标范围",
                )
        note = body.get("note")
        if note is not None and (not isinstance(note, str) or len(note) > 500):
            raise ApiError(1002, "note 须为不超过 500 字符的字符串")
        return body

    def _request_for(
        self, key: str, payload: Mapping[str, Any], *, now: datetime | None = None,
    ) -> tuple[str, VerificationRequest]:
        request_id = f"measurement:{key}"
        existing = self._ledger_row(request_id)
        if existing is not None:
            request = self._request_from_row(existing)
            if (
                set(request.metric_versions) != set(self.metric_ids)
                or request.binding.request_id != request_id
                or request.scope != self.provider.scope
            ):
                raise ApiError(2042, "同一 request_key 已绑定不同的锁定范围/参数，拒绝复用")
            return request_id, request
        baseline = self.provider.read_baseline(
            self.provider.baseline_task_id, self.provider.baseline_batch_id,
        )
        if baseline is None:
            raise ApiError(2042, "真实基线批次读取失败，无法发起新测量")
        metric_versions = {m.metric_id: m.metric_version for m in baseline.metrics}
        if set(metric_versions) != set(self.metric_ids):
            raise ApiError(2042, "基线指标范围与测量锁定范围不一致")
        now = now or _utcnow()
        requested_at = now
        starts = now - timedelta(seconds=5)
        ends = now + timedelta(days=self.max_cycle_days)
        request = VerificationRequest(
            binding=RetestBinding(
                proposal_ref=f"measurement:{request_id}",
                cycle_id=f"measurement-window:{request_id}",
                request_id=request_id,
            ),
            cycle=VerificationCycle(
                cycle_id=f"measurement-window:{request_id}",
                starts_at=starts, ends_at=ends,
            ),
            requested_at=requested_at,
            scope=self.provider.scope,
            # Explicitly the unverified observation sentinel; never a real
            # FastGPT version.  runner receives no OPENKB_EVAL_TARGET_VERSION.
            system_version=self.provider.baseline_system_version,
            source_task_id=self.provider.baseline_task_id,
            source_batch_id=self.provider.baseline_batch_id,
            metric_versions=metric_versions,
            is_mock=False,
        )
        return request_id, request

    def _merged_qa_rows(self) -> int:
        try:
            return sum(
                1 for line in Path(self.provider.qa_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
        except OSError:
            return 0

    def _runner_invocation(self, out_dir: Path) -> dict[str, Any] | None:
        path = out_dir / "runner_invocations.jsonl"
        if not path.is_file():
            return None
        rows = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        return rows[-1] if rows else None

    def _selection_evidence(
        self, out_dir: Path, request: VerificationRequest, batch_id: str | None,
    ) -> dict[str, Any]:
        store = out_dir / "report_store.db"
        scan = scan_report_store(store)
        rows: list[dict[str, Any]] = []
        for batch in scan.batches:
            payload = batch.payload if isinstance(batch.payload, dict) else {}
            reasons: list[str] = []
            if batch.batch_id == batch_id:
                selected = True
            else:
                selected = False
                try:
                    reasons.append(str(self.provider._candidate_rejection(batch, request)))  # noqa: SLF001
                except Exception as exc:  # noqa: BLE001
                    reasons.append(f"无法评估：{type(exc).__name__}: {exc}")
            rows.append({
                "batch_id": batch.batch_id,
                "run_id": batch.run_id,
                "status": payload.get("status"),
                "track": (payload.get("scope") or {}).get("track"),
                "tested_system": (payload.get("scope") or {}).get("tested_system"),
                "result_count": len(payload.get("results") or []),
                "selected": selected,
                "rejection_reasons": reasons if not selected else [],
            })
        return {"batches": rows, "selection_policy": "newest target-scope usable batch; exact ledger identity on readback"}

    def _target_metrics(self, batch: Any) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        for item in batch.metrics:
            value = item.value
            output.append({
                "metric_id": item.metric_id,
                "metric_version": item.metric_version,
                "unit": item.unit,
                "status": item.status.value if isinstance(item.status, MetricResultStatus) else str(item.status),
                "value": value,
                "value_4dp": f"{value:.4f}" if isinstance(value, (int, float)) else None,
                "sample_size": item.sample_size,
                "dataset_id": item.dataset_id,
                "result_ref": item.result_ref,
                "reason": item.reason,
                "reportable": item.status is MetricResultStatus.MEASURABLE,
            })
        return output

    def _management_run(self, batch_id: str) -> dict[str, Any] | None:
        conn = getattr(self.management, "connection", None)
        if conn is None:
            return None
        row = conn.execute("SELECT * FROM run WHERE run_code = ?", (batch_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        origin = None
        try:
            found = conn.execute(
                "SELECT batch_id, request_id, task_id, proposal_ref, cycle_id, purpose, "
                "source_report_store, synced_at, extra_json FROM management_run_origin WHERE run_id = ?",
                (int(row["id"]),),
            ).fetchone()
            if found is not None:
                origin = dict(found)
                try:
                    origin["extra"] = json.loads(origin.pop("extra_json") or "{}")
                except (TypeError, ValueError):
                    origin["extra"] = {}
        except sqlite3.Error:
            origin = None
        meta = None
        try:
            found_meta = conn.execute(
                "SELECT request_id, shared_run, anchor_kind FROM management_run_meta WHERE run_id = ?",
                (int(row["id"]),),
            ).fetchone()
            meta = dict(found_meta) if found_meta is not None else None
        except sqlite3.Error:
            meta = None
        return {
            "run_id": item.get("run_code"),
            "db_id": int(row["id"]),
            "status": item.get("status"),
            "level": item.get("level"),
            "adapter_name": item.get("adapter_name_snapshot"),
            "metric_total": item.get("metric_total"),
            "metric_done": item.get("metric_done"),
            "started_at": item.get("started_at"),
            "finished_at": item.get("finished_at"),
            "origin": origin,
            "run_meta": meta,
        }

    def _sync(self, request: VerificationRequest, batch: Any, *, note: str | None = None) -> dict[str, Any]:
        conn = getattr(self.management, "connection", None)
        if conn is None:
            return {"ok": False, "error": "management connection unavailable"}
        report_store = self.provider.report_store_path_for(request.binding.request_id)
        target = batch.by_metric.get(self.metric_ids[0])
        context = {
            "request_id": request.binding.request_id,
            "task_id": batch.task_id,
            "batch_id": batch.batch_id,
            "proposal_ref": request.binding.proposal_ref,
            "cycle_id": request.binding.cycle_id,
            "purpose": "fresh_measurement",
            "source_report_store": str(report_store),
            "dataset_id": self.provider.dataset_id,
            "dataset_version": self.provider.dataset_version,
            "metric_ids": list(self.metric_ids),
            "k": self.k,
            "merged_qa_rows": self._merged_qa_rows(),
            "target_valid_rows": target.sample_size if target is not None else None,
            "system_version_bound": False,
            "system_version_sentinel": self.provider.baseline_system_version,
            "note": note,
        }
        try:
            summary = _agent_sync.sync_latest_runs(conn, report_store, context=context)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "report_store": str(report_store)}
        return {"ok": True, "summary": summary, "report_store": str(report_store)}

    def _result(self, row: sqlite3.Row, request: VerificationRequest, *, note: str | None = None) -> dict[str, Any]:
        out_dir = Path(row["out_dir"])
        base = {
            "request_id": row["request_id"],
            "task_id": row["task_id"],
            "requested_at": request.requested_at.isoformat(),
            "cycle": {
                "cycle_id": request.cycle.cycle_id,
                "starts_at": request.cycle.starts_at.isoformat(),
                "ends_at": request.cycle.ends_at.isoformat(),
            },
            "scope": request.scope.model_dump(mode="json"),
            "k": self.k,
            "k_source": "K_BY_METRIC fixed",
            "target_id": self.provider.target_id,
            "adapter_id": self.provider.adapter_id,
            "track": self.provider.track,
            "dataset_id": self.provider.dataset_id,
            "dataset_version": self.provider.dataset_version,
            "qa_sha256": _sha256_file(self.provider.qa_path),
            "merged_qa_input_rows": self._merged_qa_rows(),
            "system_version": None,
            "system_version_sentinel": self.provider.baseline_system_version,
            "system_version_bound": False,
            "version_basis": "FastGPT 生效版本未提供；以显式 unverified 哨兵记录观察，不绑定真实版本、不用于收益/生效证明",
            "ledger": {
                "status": row["status"], "attempts": row["attempts"],
                "error": row["error"], "recovered_from": row["recovered_from"],
                "recovery_count": row["recovery_count"],
                "batch_status": row["batch_status"],
                "run_id": row["run_id"], "batch_id": row["batch_id"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "error_history": json.loads(row["error_history"]) if row["error_history"] else [],
            },
            "artifacts": {
                "out_dir": str(out_dir),
                "report_store": str(out_dir / "report_store.db"),
                "runs_dir": str(out_dir / "runs"),
                "cases": str(out_dir / "runs" / f"{row['run_id']}.cases.jsonl") if row["run_id"] else None,
                "runner_log": str(out_dir / "runner.log"),
                "runner_invocations": str(out_dir / "runner_invocations.jsonl"),
                "agent_shared_db": str(out_dir / "agent_shared_v13.sqlite3"),
                "ledger": str(self.ledger_path),
            },
            "runner": self._runner_capabilities(),
            "runner_invocation": self._runner_invocation(out_dir),
        }
        if row["status"] != "completed":
            return {
                **base,
                "status": row["status"] if row["status"] in {"pending", "running", "failed", "unknown"} else "pending",
                "closeout_eligible": False,
                "management_run": None,
                "management_sync": {"ok": False, "error": "measurement not completed yet"},
                "selection": self._selection_evidence(out_dir, request, None),
            }
        try:
            batch = self.provider.lookup(request)
        except ProposalLifecycleError as exc:
            raise ApiError(2042, str(exc), data={"request_id": row["request_id"], "task_id": row["task_id"]}) from exc
        if batch is None:
            return {
                **base,
                "status": "running",
                "closeout_eligible": False,
                "management_run": None,
                "management_sync": {"ok": False, "error": "runner still running"},
                "selection": self._selection_evidence(out_dir, request, None),
            }
        sync = self._sync(request, batch, note=note)
        metrics = self._target_metrics(batch)
        target = batch.by_metric.get(self.metric_ids[0])
        only_target = len(batch.metrics) == len(self.metric_ids) and all(
            item.metric_id in self.metric_ids for item in batch.metrics
        )
        selected_rows = {
            "public_target_metric": target.sample_size if target is not None else None,
            "d1_valid_rows": target.sample_size if target is not None else None,
            "target_rows_match_dataset": bool(
                target is not None and target.dataset_id == self.provider.dataset_id
            ),
        }
        handoff = build_eval_handoff(
            out_dir=out_dir,
            run_id=str(row["run_id"] or ""),
            task_id=batch.task_id,
            batch_id=batch.batch_id,
            metric_ids=[item.metric_id for item in batch.metrics],
            metric_versions={item.metric_id: item.metric_version for item in batch.metrics},
            target_id=self.provider.target_id,
            adapter_id=self.provider.adapter_id,
            track=self.provider.track,
            dataset_id=self.provider.dataset_id,
            dataset_version=self.provider.dataset_version,
            qa_sha256=base["qa_sha256"],
            merged_qa_rows=base["merged_qa_input_rows"],
            k=self.k,
            system_version_sentinel=self.provider.baseline_system_version,
            source_task_id=request.source_task_id,
            source_batch_id=request.source_batch_id,
        )
        closeout_eligible = bool(
            str(row["batch_status"]) == "completed"
            and only_target
            and target is not None
            and target.sample_size
            and target.sample_size > 0
            and target.status is MetricResultStatus.MEASURABLE
        )
        return {
            **base,
            "status": "completed",
            "run_id": str(row["run_id"] or ""),
            "run_code": str(row["run_id"] or ""),
            "batch_id": batch.batch_id,
            "batch_status": str(row["batch_status"] or ""),
            "formal": handoff["required_fields"]["formal"],
            "trigger_level": handoff["required_fields"]["trigger_level"],
            "per_case": handoff["required_fields"]["per_case_results"],
            "version_fingerprints": handoff["required_fields"]["version_fingerprints"],
            "eval_handoff": handoff,
            "versions": handoff["versions"],
            "metrics": metrics,
            "selection": {
                **self._selection_evidence(out_dir, request, batch.batch_id),
                "target_scope_only": only_target,
                **selected_rows,
            },
            "closeout_eligible": closeout_eligible,
            "eligibility": build_separated_eligibility(closeout_eligible),
            "gain_or_change_eligible": False,
            "management_sync": sync,
            "management_run": self._management_run(batch.batch_id),
        }

    # ---------------------------------------------------------------- API ops
    def start(self, payload: Any, meta: RequestMeta) -> dict[str, Any]:
        meta.require_write()
        body = self._validate_payload(payload)
        key = self._request_key(body, meta)
        request_id, request = self._request_for(key, body)
        note = body.get("note")
        try:
            task_id = self.provider.submit(request)
        except TimeoutError as exc:
            row = self._ledger_row(request_id)
            if row is not None:
                return self._result(row, request, note=note)
            raise ApiError(3002, f"新测量 runner 超时：{exc}") from exc
        except ProposalLifecycleError as exc:
            raise ApiError(2042, str(exc), data={"request_id": request_id}) from exc
        row = self._ledger_row(request_id)
        if row is None:
            raise ApiError(3003, "测量账本记录缺失", data={"request_id": request_id, "task_id": task_id})
        result = self._result(row, request, note=note)
        result["idempotent_replay"] = bool(
            task_id == row["task_id"] and row["created_at"] < row["updated_at"] and row["attempts"] == 0
            and row["status"] == "completed"
        )
        return result

    def lookup(self, identifier: str, meta: RequestMeta | None = None) -> dict[str, Any]:
        row = self._ledger_row(identifier)
        if row is None:
            raise ApiError(2001, f"未找到测量请求：{identifier}")
        request = self._request_from_row(row)
        if row["status"] != "completed":
            return self._result(row, request)
        try:
            batch = self.provider.lookup(request)
        except ProposalLifecycleError as exc:
            raise ApiError(2042, str(exc), data={"request_id": row["request_id"], "task_id": row["task_id"]}) from exc
        if batch is None:
            return self._result(row, request)
        # Sync is idempotent; replay on read repairs an interrupted projection.
        self._sync(request, batch)
        fresh = self._ledger_row(row["request_id"]) or row
        return self._result(fresh, request)

    def list(self, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        if not self.ledger_path.is_file():
            return {"total": 0, "limit": limit, "offset": offset, "items": []}
        conn = sqlite3.connect(str(self.ledger_path), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            total = int(conn.execute("SELECT COUNT(*) FROM retest_requests").fetchone()[0])
            rows = conn.execute(
                "SELECT request_id, task_id, status, run_id, batch_id, batch_status, "
                "attempts, error, created_at, updated_at FROM retest_requests "
                "ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        finally:
            conn.close()
        return {"total": total, "limit": limit, "offset": offset, "items": [dict(r) for r in rows]}


def _sha256_file(path: str | Path) -> str | None:
    import hashlib

    p = Path(path)
    if not p.is_file():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


__all__ = ["FreshMeasurementService"]
