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
import os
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
    expected_trigger_level: str = "T2",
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
    if trigger_level != expected_trigger_level:
        missing.append(f"trigger_level({expected_trigger_level})")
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
            "acceptance": (
                "当前观察基线 source="
                f"{source_task_id or '?'} / {source_batch_id or '?'}；仅 measurement_only、gain=false；"
                "评测侧正式达标/收益另确认"
            ),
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
        if getattr(self.provider, "provider_kind", "report_store_runner") == "eval_provider_http":
            return {
                "provider_kind": "eval_provider_http",
                "provider_base_url": getattr(self.provider, "provider_base_url", self.provider.base_url),
                "serial_only": True,
                "supports_metric_filter": True,
                "supports_identity_flags": True,
                "supports_fg_whitebox": True,
            }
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
        provider_kind = str(getattr(self.provider, "provider_kind", "report_store_runner"))
        runner_ok = bool(
            provider_kind == "eval_provider_http"
            or (
                caps.get("supports_identity_flags")
                and caps.get("supports_fg_whitebox")
                and caps.get("supports_metric_filter")
            )
        )
        shared_db_val = getattr(self.provider, "shared_db_path", None)
        return {
            "wired": True,
            "provider_kind": provider_kind,
            "runner_ok": runner_ok,
            "runner": caps,
            "runner_script": (
                None if provider_kind == "eval_provider_http"
                else str(self.provider.runner_script)
            ),
            "base_url": self.provider.base_url,
            "target_id": self.provider.target_id,
            "adapter_id": self.provider.adapter_id,
            "track": self.provider.track,
            "dataset_id": self.provider.dataset_id,
            "dataset_version": self.provider.dataset_version,
            "metric_ids": list(self.metric_ids),
            "k": self.k,
            "formal": True,
            "system_version": self.provider.baseline_system_version,
            "system_version_bound": False,
            "measurements_dir": str(self.provider.retests_dir),
            "shared_db_path": str(shared_db_val) if shared_db_val is not None else None,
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
            is_observation = (
                item.status not in {MetricResultStatus.FAILED, MetricResultStatus.N_A}
                and (
                    getattr(item, "source_status", None) == "observation"
                    or getattr(item, "eligible_by_sample_size", None) is False
                    or (item.sample_size is not None and int(item.sample_size) < 200)
                )
            )
            status_str = (
                "observation"
                if is_observation
                else (item.status.value if isinstance(item.status, MetricResultStatus) else str(item.status))
            )
            output.append({
                "metric_id": item.metric_id,
                "metric_version": item.metric_version,
                "unit": item.unit,
                "status": status_str,
                "eligible_by_sample_size": (
                    False if is_observation else getattr(item, "eligible_by_sample_size", None)
                ),
                "value": value,
                "value_4dp": f"{value:.4f}" if isinstance(value, (int, float)) else None,
                "sample_size": item.sample_size,
                "dataset_id": item.dataset_id,
                "result_ref": item.result_ref,
                "reason": item.reason,
                "reportable": bool(item.status is MetricResultStatus.MEASURABLE or is_observation),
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

    def _invocation_count(self, out_dir: Path | None) -> int:
        if out_dir is None:
            return 0
        path = Path(out_dir) / "runner_invocations.jsonl"
        try:
            if path.is_file():
                return sum(
                    1 for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if line.strip()
                )
        except OSError:
            return 0
        return 0

    def _resolve_completed_evidence(
        self, row: sqlite3.Row, request: VerificationRequest,
    ) -> tuple[Any | None, dict[str, Any]]:
        """Locate a completed request's report store and verify its identity.

        The ledger ``out_dir`` is authoritative.  If that directory (or its
        report store) was moved, the deterministic request directory under the
        provider's configured measurements dir is tried as a *restricted*
        relocation; the store must still contain exactly the ledger's
        RUN/batch and pass the normal scope/version/timeline gates.  A wrong
        database or another batch is never substituted.
        """
        ledger_dir = Path(row["out_dir"])
        run_id = str(row["run_id"] or "")
        batch_id = str(row["batch_id"] or "")
        task_id = str(row["task_id"] or "")
        evidence: dict[str, Any] = {
            "available": False, "state": "missing", "relocated": False,
            "ledger_out_dir": str(ledger_dir), "resolved_out_dir": None,
            "report_store": None, "archive_available": True,
            "relocation_basis": None, "attempts": [],
        }
        if not run_id or not batch_id:
            evidence["state"] = "missing_identity"
            return None, evidence
        candidates: list[tuple[Path, str]] = [(ledger_dir, "ledger")]
        try:
            deterministic = Path(self.provider._out_dir(request.binding.request_id))
            if os.path.normcase(str(deterministic.resolve())) != os.path.normcase(
                str(ledger_dir.resolve())
            ):
                candidates.append((deterministic, "relocated"))
        except OSError:
            pass
        for index, (candidate, origin) in enumerate(candidates):
            store = candidate / "report_store.db"
            attempt = {"path": str(candidate), "origin": origin, "state": "missing"}
            evidence["attempts"].append(attempt)
            if not store.is_file():
                continue
            try:
                batch = self.provider.read_completed_batch(
                    request, run_id=run_id, batch_id=batch_id, task_id=task_id,
                    out_dir=candidate,
                )
            except ProposalLifecycleError as exc:
                attempt["state"] = "identity_mismatch"
                attempt["error"] = str(exc)[:600]
                # A ledger path holding a different database is a conflict, not
                # a reason to silently read another directory.  A *missing*
                # ledger store still allows the restricted relocation attempt.
                if origin == "ledger":
                    evidence.update({
                        "state": "identity_mismatch",
                        "reason": "账本目录的报告库存在，但不包含账本锁定的 RUN/批次或校验失败",
                        "error": str(exc)[:600],
                    })
                    return None, evidence
                continue
            except Exception as exc:  # noqa: BLE001
                attempt["state"] = "unreadable"
                attempt["error"] = f"{type(exc).__name__}: {exc}"[:600]
                continue
            attempt["state"] = "available"
            evidence.update({
                "available": True,
                "state": "available" if origin == "ledger" else "relocated",
                "relocated": origin == "relocated",
                "resolved_out_dir": str(candidate),
                "report_store": str(store),
                "relocation_basis": (
                    None if origin == "ledger" else
                    "deterministic request dir under configured measurements_dir + exact ledger run/batch identity match"
                ),
            })
            return batch, evidence
        if not evidence["available"]:
            mismatch = any(item.get("state") == "identity_mismatch" for item in evidence["attempts"])
            evidence["state"] = "identity_mismatch" if mismatch else "missing"
            evidence["reason"] = (
                "报告档案目录不存在或缺少 report_store.db；仅保留账本档案，不替换其他批次"
                if not mismatch else "候选报告库不包含账本锁定的 RUN/批次"
            )
        return None, evidence

    def _readback_info(
        self, request: VerificationRequest, *, completed: bool, evidence: dict[str, Any] | None,
        dispatched: bool = False, runner_invoked: bool = False,
    ) -> dict[str, Any]:
        now = _utcnow()
        active = bool(request.cycle.starts_at <= now < request.cycle.ends_at)
        return {
            "mode": "live" if active else "historical_read_only",
            "window_active": active,
            "completed": completed,
            "historical": completed and not active,
            "dispatched": dispatched,
            "runner_invoked": runner_invoked,
            "evidence_available": bool((evidence or {}).get("available")),
            "evidence_state": (evidence or {}).get("state"),
            "evidence_relocated": bool((evidence or {}).get("relocated")),
        }

    def _states(
        self, *, measurement_scope_complete: bool, management_sync: Mapping[str, Any],
        evidence_available: bool, historical_readback: bool,
    ) -> dict[str, Any]:
        return {
            "measurement_scope_complete": bool(measurement_scope_complete),
            "management_sync_complete": bool(management_sync.get("ok")),
            "management_sync_target_synced": bool(management_sync.get("target_synced")),
            "management_sync_state": management_sync.get("state"),
            "controlled_change_eligible": False,
            "formal_gain_confirmed": False,
            "evidence_available": bool(evidence_available),
            "historical_readback": bool(historical_readback),
        }

    def _sync(
        self, request: VerificationRequest, batch: Any, *, note: str | None = None,
        run_id: str | None = None, report_store: str | Path | None = None,
        ledger_source_store: str | Path | None = None,
    ) -> dict[str, Any]:
        conn = getattr(self.management, "connection", None)
        if conn is None:
            return {
                "ok": False, "state": "failed", "target_synced": False,
                "target_consistent": False, "errors": 1, "report_errors": 0,
                "conflicts": 0, "error": "management connection unavailable",
                "report_store": str(report_store or ""),
            }
        store_path = Path(
            report_store if report_store is not None
            else self.provider.report_store_path_for(request.binding.request_id)
        )
        target = batch.by_metric.get(self.metric_ids[0])
        declared_source = str(
            ledger_source_store
            if ledger_source_store is not None
            else store_path
        )
        relocated = False
        try:
            relocated = os.path.normcase(os.path.abspath(declared_source)) != os.path.normcase(
                os.path.abspath(str(store_path))
            )
        except (OSError, ValueError):
            relocated = False
        context = {
            "request_id": request.binding.request_id,
            "task_id": batch.task_id,
            "batch_id": batch.batch_id,
            "run_id": str(run_id or ""),
            "proposal_ref": request.binding.proposal_ref,
            "cycle_id": request.binding.cycle_id,
            "purpose": "fresh_measurement",
            "source_report_store": declared_source,
            "source_report_store_actual": str(store_path),
            "relocated": relocated,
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
            summary = _agent_sync.sync_latest_runs(conn, store_path, context=context)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False, "state": "failed", "target_synced": False,
                "target_consistent": False, "errors": 1, "report_errors": 0,
                "conflicts": 0, "error": f"{type(exc).__name__}: {exc}",
                "report_store": str(store_path),
                "recovery": {
                    "action": "re_read", "label": "重新回读 / 仅补同步（不会重跑 Runner）",
                    "method": "GET",
                    "path": f"/api/v1/measurements/{request.binding.request_id}",
                },
            }
        report_errors = int(summary.get("report_errors", 0))
        reports_deferred = int(summary.get("reports_deferred", 0))
        report_state = (
            "failed" if report_errors else (
                "pending" if reports_deferred and not summary.get("target_synced") else (
                    "complete" if (summary.get("reports", 0) or summary.get("reports_skipped", 0))
                    else "none"
                )
            )
        )
        result = {
            "ok": bool(summary.get("ok")),
            "state": str(summary.get("state") or "failed"),
            "target_synced": bool(summary.get("target_synced")),
            "target_consistent": bool(summary.get("target_consistent")),
            "target_run_db_id": summary.get("target_run_db_id"),
            "errors": int(summary.get("errors", 0)),
            "report_errors": report_errors,
            "conflicts": int(summary.get("conflicts", 0)),
            "errors_detail": summary.get("errors_detail") or [],
            "report_errors_detail": summary.get("report_errors_detail") or [],
            "conflicts_detail": summary.get("conflicts_detail") or [],
            "reports": {
                "state": report_state,
                "inserted": int(summary.get("reports", 0)),
                "skipped": int(summary.get("reports_skipped", 0)),
                "pending": report_errors,
                "out_of_scope": int(summary.get("reports_out_of_scope", 0)),
                "deferred": reports_deferred,
                "errors": report_errors,
            },
            "summary": summary,
            "report_store": str(store_path),
            "recovery": {
                "action": "re_read", "label": "重新回读 / 仅补同步（不会重跑 Runner）",
                "method": "GET",
                "path": f"/api/v1/measurements/{request.binding.request_id}",
            },
        }
        if not result["ok"]:
            result["recovery"]["note"] = (
                "只重新读取既有报告并按原批次补同步；证据不可用或来源冲突时不会重跑 Runner、不会换批次"
            )
        return result

    def _management_sync_from_db(
        self, row: sqlite3.Row, request: VerificationRequest,
    ) -> dict[str, Any]:
        """Verify an already-existing projection when the source evidence is gone."""
        conn = getattr(self.management, "connection", None)
        verification: dict[str, Any] = {
            "batch_id": str(row["batch_id"] or ""), "target_synced": False,
            "consistent": False, "run_db_id": None, "issues": [],
        }
        reports_existing = 0
        if conn is not None and row["batch_id"]:
            context = {
                "request_id": row["request_id"],
                "task_id": row["task_id"],
                "batch_id": row["batch_id"],
                "run_id": row["run_id"],
                "proposal_ref": request.binding.proposal_ref,
                "cycle_id": request.binding.cycle_id,
                "purpose": "fresh_measurement",
                "source_report_store": str(Path(row["out_dir"]) / "report_store.db"),
            }
            try:
                verification = _agent_sync.verify_management_projection(
                    conn, str(row["batch_id"]), context,
                )
                run_db_id = verification.get("run_db_id")
                if run_db_id is not None:
                    reports_existing = int(conn.execute(
                        "SELECT COUNT(*) FROM report WHERE run_id = ?", (int(run_db_id),),
                    ).fetchone()[0])
            except Exception as exc:  # noqa: BLE001
                verification = {
                    "batch_id": str(row["batch_id"]), "target_synced": False,
                    "consistent": False, "run_db_id": None,
                    "issues": [{"field": "management_db", "error": str(exc)[:300]}],
                }
        target = bool(verification.get("consistent"))
        return {
            "ok": target,
            "state": "complete" if target else "failed",
            "target_synced": target,
            "target_consistent": target,
            "target_run_db_id": verification.get("run_db_id"),
            "errors": 0 if target else 1,
            "report_errors": 0,
            "conflicts": 0,
            "errors_detail": [] if target else verification.get("issues", []),
            "report_errors_detail": [],
            "conflicts_detail": [],
            "reports": {
                "state": "complete" if reports_existing else "none",
                "inserted": 0, "skipped": reports_existing,
                "pending": 0, "out_of_scope": 0, "errors": 0,
            },
            "source_available": False,
            "archive_only": True,
            "verification": verification,
            "recovery": {
                "action": "restore_evidence",
                "label": "恢复或迁移原始报告目录后重新回读；当前无法从来源补同步",
                "method": "GET",
                "path": f"/api/v1/measurements/{row['request_id']}",
            },
        }

    def _result(
        self, row: sqlite3.Row, request: VerificationRequest, *,
        note: str | None = None,
    ) -> dict[str, Any]:
        completed = str(row["status"]) == "completed"
        batch: Any | None = None
        evidence: dict[str, Any] | None = None
        out_dir = Path(row["out_dir"])
        if completed:
            batch, evidence = self._resolve_completed_evidence(row, request)
            if evidence.get("available") and evidence.get("resolved_out_dir"):
                out_dir = Path(str(evidence["resolved_out_dir"]))
        now = _utcnow()
        window_active = bool(request.cycle.starts_at <= now < request.cycle.ends_at)
        historical = bool(completed and not window_active)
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
                "ledger_out_dir": str(Path(row["out_dir"])),
                "report_store": str(out_dir / "report_store.db"),
                "runs_dir": str(out_dir / "runs"),
                "cases": str(out_dir / "runs" / f"{row['run_id']}.cases.jsonl") if row["run_id"] else None,
                "runner_log": str(out_dir / "runner.log"),
                "runner_invocations": str(out_dir / "runner_invocations.jsonl"),
                "agent_shared_db": str(out_dir / "agent_shared_v13.sqlite3"),
                "ledger": str(self.ledger_path),
            },
            "evidence": evidence,
            "evidence_available": bool((evidence or {}).get("available")),
            "archive": {
                "available": True,
                "request_id": row["request_id"],
                "task_id": row["task_id"],
                "run_id": row["run_id"],
                "batch_id": row["batch_id"],
                "batch_status": row["batch_status"],
                "evidence_available": bool((evidence or {}).get("available")),
                "evidence_state": (evidence or {}).get("state"),
            },
            "readback": self._readback_info(
                request, completed=completed, evidence=evidence,
            ),
            "runner": self._runner_capabilities(),
            "runner_invocation": self._runner_invocation(out_dir),
        }
        if not completed:
            return {
                **base,
                "status": row["status"] if row["status"] in {"pending", "running", "failed", "unknown"} else "pending",
                "closeout_eligible": False,
                "measurement_scope_complete": False,
                "gain_or_change_eligible": False,
                "eligibility": build_separated_eligibility(False),
                "management_run": None,
                "management_sync": {"ok": False, "error": "measurement not completed yet", "state": "pending", "target_synced": False},
                "states": self._states(
                    measurement_scope_complete=False,
                    management_sync={"ok": False, "state": "pending", "target_synced": False},
                    evidence_available=False, historical_readback=False,
                ),
                "selection": self._selection_evidence(out_dir, request, None),
            }
        if batch is None:
            management_sync = self._management_sync_from_db(row, request)
            management_run = self._management_run(str(row["batch_id"] or ""))
            states = self._states(
                measurement_scope_complete=False, management_sync=management_sync,
                evidence_available=False, historical_readback=historical,
            )
            return {
                **base,
                "status": "completed",
                "run_id": str(row["run_id"] or ""),
                "run_code": str(row["run_id"] or ""),
                "batch_id": str(row["batch_id"] or ""),
                "batch_status": str(row["batch_status"] or ""),
                "formal": None,
                "trigger_level": None,
                "per_case": None,
                "version_fingerprints": None,
                "eval_handoff": None,
                "versions": None,
                "metrics": [],
                "metric_evidence_available": False,
                "selection": {
                    "batches": [], "selection_policy": "ledger identity exact readback",
                    "reason": "原始报告证据不可用；仅保留账本与既有管理投影，不替换其他批次",
                },
                "closeout_eligible": False,
                "measurement_scope_complete": False,
                "measurement_scope_reasons": [
                    "原始报告证据不可用，无法复核锁定范围 completed/覆盖/可报告性",
                ],
                "eligibility": build_separated_eligibility(False),
                "gain_or_change_eligible": False,
                "management_sync": management_sync,
                "management_run": management_run,
                "states": states,
            }
        sync = self._sync(
            request, batch, note=note, run_id=str(row["run_id"] or ""),
            report_store=out_dir / "report_store.db",
            ledger_source_store=Path(row["out_dir"]) / "report_store.db",
        )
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
            expected_trigger_level=str(getattr(self.provider, "level", "T2") or "T2"),
        )
        observation_only = bool(
            target is not None
            and (
                getattr(target, "source_status", None) == "observation"
                or getattr(target, "eligible_by_sample_size", None) is False
                or (target.sample_size is not None and int(target.sample_size) < 200)
            )
        )
        shared_db_sync: dict[str, Any] | None = None
        shared_sync_file = out_dir / "shared_db_sync.json"
        if shared_sync_file.is_file():
            try:
                loaded_sync = json.loads(shared_sync_file.read_text(encoding="utf-8"))
                if isinstance(loaded_sync, dict):
                    shared_db_sync = loaded_sync
            except (OSError, ValueError):
                shared_db_sync = None
        closeout_eligible = bool(
            str(row["batch_status"]) == "completed"
            and only_target
            and target is not None
            and target.sample_size
            and target.sample_size > 0
            and target.status is MetricResultStatus.MEASURABLE
            and not observation_only
        )
        eligibility = build_separated_eligibility(closeout_eligible)
        management_run = self._management_run(batch.batch_id)
        states = self._states(
            measurement_scope_complete=closeout_eligible,
            management_sync=sync,
            evidence_available=True,
            historical_readback=historical,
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
            "metric_evidence_available": True,
            "selection": {
                **self._selection_evidence(out_dir, request, batch.batch_id),
                "target_scope_only": only_target,
                **selected_rows,
            },
            "closeout_eligible": closeout_eligible,
            "measurement_scope_complete": closeout_eligible,
            "observation_only": observation_only,
            "eligible_by_sample_size": (
                False
                if observation_only
                else (getattr(target, "eligible_by_sample_size", None) if target is not None else None)
            ),
            "lamp_eligible": False if observation_only else None,
            "shared_db_sync": shared_db_sync,
            "eligibility": eligibility,
            "gain_or_change_eligible": False,
            "management_sync": sync,
            "management_run": management_run,
            "states": states,
        }

    def _replay_info(
        self, *, action: str, dispatched: bool, runner_invoked: bool,
        pre_row: sqlite3.Row | None, post_row: sqlite3.Row | None,
        invocations_before: int, invocations_after: int, idempotent: bool,
    ) -> dict[str, Any]:
        return {
            "idempotent_replay": bool(idempotent),
            "action": action,
            "dispatched": bool(dispatched),
            "runner_invoked": bool(runner_invoked),
            "no_new_dispatch": not dispatched,
            "previous_status": pre_row["status"] if pre_row is not None else None,
            "attempts_before": int(pre_row["attempts"] or 0) if pre_row is not None else 0,
            "attempts_after": int(post_row["attempts"] or 0) if post_row is not None else None,
            "recovered_from": post_row["recovered_from"] if post_row is not None else None,
            "recovery_count": int(post_row["recovery_count"] or 0) if post_row is not None else None,
            "runner_invocations_before": int(invocations_before),
            "runner_invocations_after": int(invocations_after),
            "existing_binding_before": bool(
                pre_row is not None and pre_row["status"] == "completed"
                and pre_row["run_id"] and pre_row["batch_id"]
            ),
        }

    # ---------------------------------------------------------------- API ops
    def start(self, payload: Any, meta: RequestMeta) -> dict[str, Any]:
        meta.require_write()
        body = self._validate_payload(payload)
        key = self._request_key(body, meta)
        request_id, request = self._request_for(key, body)
        note = body.get("note")
        pre_row = self._ledger_row(request_id)
        pre_dir = (
            Path(pre_row["out_dir"]) if pre_row is not None and pre_row["out_dir"]
            else Path(self.provider._out_dir(request_id))
        )
        invocations_before = self._invocation_count(pre_dir)
        if (
            pre_row is not None and pre_row["status"] == "completed"
            and pre_row["run_id"] and pre_row["batch_id"]
        ):
            # Completed binding is immutable: never claim/re-run for a replay,
            # even when the request window is long closed or the report store
            # was relocated.
            result = self._result(pre_row, request, note=note)
            replay = self._replay_info(
                action="replayed_completed", dispatched=False, runner_invoked=False,
                pre_row=pre_row, post_row=pre_row,
                invocations_before=invocations_before,
                invocations_after=invocations_before, idempotent=True,
            )
            result["replay"] = replay
            result["idempotent_replay"] = True
            result["allowed_actions"] = ["re_read"] if meta.can_write else []
            return result
        submit_info: dict[str, Any] = {}

        def _take_submit_info() -> dict[str, Any]:
            if hasattr(self.provider, "take_submit_info"):
                return self.provider.take_submit_info()
            return {}

        try:
            # Concurrent first starts with the same request key may both have
            # generated a fresh VerificationRequest before either claimed the
            # ledger row.  The loser sees RETEST_REQUEST_CONFLICT on its
            # timestamp-bearing fingerprint; re-read the winner's immutable
            # request and join it instead of failing or dispatching again.
            def _submit_joining(req: VerificationRequest) -> tuple[str, VerificationRequest]:
                try:
                    return self.provider.submit(req), req
                except ProposalLifecycleError as conflict:
                    if conflict.error_code == "RETEST_REQUEST_CONFLICT":
                        existing = self._ledger_row(request_id)
                        if existing is not None:
                            winner = self._request_from_row(existing)
                            return self.provider.submit(winner), winner
                    raise

            task_id, request = _submit_joining(request)
            submit_info = _take_submit_info()
        except TimeoutError as exc:
            submit_info = _take_submit_info()
            row = self._ledger_row(request_id)
            if row is not None:
                result = self._result(row, request, note=note)
                after = self._invocation_count(Path(row["out_dir"]))
                dispatched = (
                    bool(submit_info.get("dispatched"))
                    if submit_info else after > invocations_before
                )
                result["replay"] = self._replay_info(
                    action="timeout", dispatched=dispatched,
                    runner_invoked=(
                        bool(submit_info.get("runner_invoked"))
                        if submit_info else dispatched
                    ),
                    pre_row=pre_row, post_row=row,
                    invocations_before=invocations_before, invocations_after=after,
                    idempotent=False,
                )
                result["idempotent_replay"] = False
                result["allowed_actions"] = ["re_read"] if meta.can_write else []
                return result
            raise ApiError(3002, f"新测量 runner 超时：{exc}") from exc
        except ProposalLifecycleError as exc:
            raise ApiError(2042, str(exc), data={"request_id": request_id}) from exc
        row = self._ledger_row(request_id)
        if row is None:
            raise ApiError(3003, "测量账本记录缺失", data={"request_id": request_id, "task_id": task_id})
        after = self._invocation_count(Path(row["out_dir"]))
        dispatched = (
            bool(submit_info.get("dispatched"))
            if submit_info else after > invocations_before
        )
        runner_invoked = (
            bool(submit_info.get("runner_invoked"))
            if submit_info else dispatched
        )
        attempts_before = int(pre_row["attempts"] or 0) if pre_row is not None else 0
        attempts_after = int(row["attempts"] or 0)
        if row["status"] == "completed":
            if dispatched:
                action = "retry_dispatched" if pre_row is not None else "dispatched"
            elif pre_row is None and row["recovered_from"]:
                action = "recovered_from_artifact"
            elif pre_row is not None and pre_row["status"] == "completed":
                action = "replayed_completed"
            elif pre_row is not None and pre_row["status"] == "running":
                action = "joined_running"
            else:
                action = "joined_completed"
        elif row["status"] in {"failed", "unknown"}:
            action = "dispatched_failed" if dispatched else "failed_existing"
        else:
            action = "dispatched_pending" if dispatched else "pending_existing"
        result = self._result(row, request, note=note)
        idempotent = bool(
            not dispatched and pre_row is not None and pre_row["status"] == "completed"
        )
        replay = self._replay_info(
            action=action, dispatched=dispatched, runner_invoked=runner_invoked,
            pre_row=pre_row, post_row=row,
            invocations_before=invocations_before, invocations_after=after,
            idempotent=idempotent,
        )
        replay["attempts_before"] = attempts_before
        replay["attempts_after"] = attempts_after
        result["replay"] = replay
        result["idempotent_replay"] = idempotent
        result["allowed_actions"] = ["re_read"] if meta.can_write else []
        return result

    def lookup(self, identifier: str, meta: RequestMeta | None = None) -> dict[str, Any]:
        row = self._ledger_row(identifier)
        if row is None:
            raise ApiError(2001, f"未找到测量请求：{identifier}")
        request = self._request_from_row(row)
        result = self._result(row, request)
        evidence = result.get("evidence") or {}
        readback = self._readback_info(
            request, completed=str(row["status"]) == "completed", evidence=evidence,
        )
        result["readback"] = readback
        result["allowed_actions"] = [
            "re_read",
        ] if (meta is None or meta.can_write) else []
        if row["status"] == "completed":
            result["idempotent_replay"] = True
            result["replay"] = {
                "idempotent_replay": True,
                "action": "read_completed" if evidence.get("available") else "read_completed_archive_only",
                "dispatched": False,
                "runner_invoked": False,
                "no_new_dispatch": True,
                "previous_status": "completed",
                "attempts_before": int(row["attempts"] or 0),
                "attempts_after": int(row["attempts"] or 0),
                "recovered_from": row["recovered_from"],
                "recovery_count": int(row["recovery_count"] or 0),
                "runner_invocations_before": self._invocation_count(
                    Path(str(evidence.get("resolved_out_dir") or row["out_dir"]))
                ),
                "runner_invocations_after": self._invocation_count(
                    Path(str(evidence.get("resolved_out_dir") or row["out_dir"]))
                ),
                "existing_binding_before": bool(row["run_id"] and row["batch_id"]),
            }
        return result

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
