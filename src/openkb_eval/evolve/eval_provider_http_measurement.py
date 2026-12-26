"""HTTP Eval Provider fresh measurement executor (e.g., company 8901).

Subclasses :class:`ReportStoreRetestProvider` to reuse its battle-tested
SQLite ledger, atomic ``BEGIN IMMEDIATE`` lease/heartbeat fencing, crash
recovery, and exact readback gates while replacing local runner subprocess
execution with serial HTTP calls to an OpenKB-Eval generic Provider that
advertises ``fresh_measurement: true`` (such as ``http://100.91.92.68:8901``).

Key invariants:
- Strictly serial cross-request dispatch (file lock ``provider_serial.lock``)
  so concurrent requests never overload ``8901``.
- Preflight ``GET /healthz`` checks ``fresh_measurement is True`` and exact
  ``target_id`` / ``adapter_id`` / ``dataset_version`` match (fail-closed).
- ``GET /api/v1/metrics/{metric_id}/detail`` always carries all 5 required
  query parameters (``tested_system``, ``adapter_id``, ``task_id``,
  ``metric_run_id``, ``dataset_ids``).
- Materializes the returned batch verbatim into per-request ``report_store.db``
  and ``runs/{run_id}.json``, preserving ``status="observation"`` and
  ``eligible_by_sample_size=false`` (never upgrades ``n < 200`` to formal pass).
- Optionally syncs the new batch into the Scheme A shared input DB
  (``shared_v13_company.sqlite3``) with the verified ``corpus_fingerprint``.
- Tailnet-aware HTTP proxy routing: loopback (``127.0.0.1`` / ``localhost``)
  always bypasses proxies; CGNAT Tailnet hosts (``100.64.0.0/10``) honor
  ``proxy_url`` or ``OPENKB_EVAL_TAILSCALE_PROXY`` when configured.
"""
from __future__ import annotations

import ipaddress
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from openkb_eval.evolve.company_shared_sync import sync_report_store_with_corpus_fingerprint
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
from openkb_eval.evolve.report_store_retest import (
    ReportStoreRetestProvider,
    _RetestLease,
)
from openkb_eval.evolve.verification_metric import VerificationRequest

_TAILNET_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_PROCESS_SERIAL_LOCK = threading.Lock()


def is_tailnet_host(url: str) -> bool:
    """Return True when ``url`` targets a Tailscale CGNAT IP (100.64.0.0/10)."""
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
        if not host:
            return False
        ip = ipaddress.ip_address(host)
        return ip in _TAILNET_CGNAT
    except ValueError:
        return False


def is_loopback_host(url: str) -> bool:
    """Return True when ``url`` targets localhost or a loopback address."""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
        if not host:
            return False
        if host in {"localhost", "127.0.0.1", "::1"}:
            return True
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_proxy_for_url(
    url: str, *, proxy_url: str | None = None, proxy_env: str = "OPENKB_EVAL_TAILSCALE_PROXY",
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Select an HTTP proxy for Tailnet hosts while keeping loopback and other hosts direct."""
    if is_loopback_host(url) or not is_tailnet_host(url):
        return None
    explicit = str(proxy_url or "").strip()
    if explicit:
        return explicit
    env = os.environ if environ is None else environ
    env_val = str(env.get(proxy_env or "OPENKB_EVAL_TAILSCALE_PROXY", "") or "").strip()
    return env_val or None


def build_url_opener(
    url: str, *, proxy_url: str | None = None, proxy_env: str = "OPENKB_EVAL_TAILSCALE_PROXY",
    environ: Mapping[str, str] | None = None,
) -> urllib.request.OpenerDirector:
    """Build a ``urllib`` opener with loopback direct and optional Tailnet proxy."""
    chosen = resolve_proxy_for_url(
        url, proxy_url=proxy_url, proxy_env=proxy_env, environ=environ,
    )
    if chosen:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": chosen, "https": chosen})
        )
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_request_json(
    method: str,
    url: str,
    *,
    body: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
    proxy_url: str | None = None,
    proxy_env: str = "OPENKB_EVAL_TAILSCALE_PROXY",
) -> tuple[int, Any, str | None]:
    req_headers = {"Accept": "application/json", **(headers or {})}
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    request = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    opener = build_url_opener(url, proxy_url=proxy_url, proxy_env=proxy_env)
    try:
        with opener.open(request, timeout=timeout) as resp:
            status = int(getattr(resp, "status", None) or resp.getcode())
            raw = resp.read(5_000_000)
        try:
            return status, json.loads(raw.decode("utf-8")), None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return status, None, "响应不是合法 JSON"
    except urllib.error.HTTPError as exc:
        err_body = None
        try:
            raw_err = exc.read(500_000)
            err_body = json.loads(raw_err.decode("utf-8"))
        except Exception:
            err_body = None
        return int(exc.code), err_body, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return 0, None, f"{type(exc).__name__}: {str(exc)[:240]}"


def _init_report_store_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS eval_batches (
            batch_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            payload TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS eval_batch_runs (
            batch_id TEXT PRIMARY KEY REFERENCES eval_batches(batch_id),
            run_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS eval_evidence (
            evidence_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL
        );
        """
    )


def _allocate_run_id(out_dir: Path, *, baseline_task_id: str, now: datetime) -> str:
    """Allocate a valid ``RUN-YYYYMMDD-NNNN`` id distinct from baseline."""
    date_part = now.astimezone(UTC).strftime("%Y%m%d")
    seed = int(sha256(f"{out_dir.name}:{now.isoformat()}".encode()).hexdigest()[:4], 16)
    seq = 1000 + (seed % 8999)
    candidate = f"RUN-{date_part}-{seq:04d}"
    if candidate == baseline_task_id:
        seq = 1000 + ((seq - 1000 + 1) % 8999)
        candidate = f"RUN-{date_part}-{seq:04d}"
    return candidate


class EvalProviderHttpMeasurementProvider(ReportStoreRetestProvider):
    """Execute serial fresh measurements via an HTTP Eval Provider (e.g. 8901)."""

    provider_kind = "eval_provider_http"

    def __init__(
        self,
        *,
        provider_base_url: str,
        baseline_store: str | Path,
        baseline_task_id: str,
        baseline_batch_id: str,
        baseline_system_version: str,
        current_version: Callable[[], str],
        qa_path: str | Path,
        dataset_id: str,
        dataset_version: str,
        target_id: str,
        adapter_id: str,
        track: str,
        metric_ids: Sequence[str],
        retests_dir: str | Path,
        corpus_fingerprint: str = "",
        shared_db_path: str | Path | None = None,
        dependency_root: str | Path | None = None,
        auto_sync_shared_db: bool = True,
        proxy_url: str | None = None,
        proxy_env: str = "OPENKB_EVAL_TAILSCALE_PROXY",
        token_env: str | None = None,
        optional_token_env: str | None = None,
        level: str = "T0",
        formal: bool = True,
        timeout_s: float = 180.0,
        poll_start_s: float = 2.0,
        poll_max_s: float = 8.0,
        prefix: str = "fastgpt_company_insurance",
        task_id_prefix: str = "MEASURE",
        lease_seconds: float | None = None,
        wait_seconds: float = 30.0,
        poll_interval_s: float = 0.05,
        max_attempts: int = 3,
        base_dir: str | Path | None = None,
    ) -> None:
        self.provider_base_url = str(provider_base_url or "").strip().rstrip("/")
        if not self.provider_base_url:
            raise ValueError("eval_provider_http 配置缺少 provider_base_url")
        self.corpus_fingerprint = str(corpus_fingerprint or "").strip()
        self.proxy_url = str(proxy_url or "").strip() or None
        self.proxy_env = str(proxy_env or "OPENKB_EVAL_TAILSCALE_PROXY").strip()
        self.optional_token_env = str(optional_token_env or "").strip()
        self.poll_start_s = max(0.05, float(poll_start_s))
        self.poll_max_s = max(self.poll_start_s, float(poll_max_s))
        self.auto_sync_shared_db = bool(auto_sync_shared_db)
        base = Path(base_dir).resolve() if base_dir is not None else None
        if shared_db_path is not None and str(shared_db_path).strip():
            sp = Path(str(shared_db_path)).expanduser()
            if base is not None and not sp.is_absolute():
                sp = base / sp
            self.shared_db_path: Path | None = sp.resolve()
        else:
            self.shared_db_path = None
        dep_root = (
            Path(str(dependency_root)).resolve()
            if dependency_root is not None and str(dependency_root).strip()
            else Path(os.environ.get("OPENKB_EVAL_MAIN_ROOT", "") or Path(baseline_store).resolve().parent.parent).resolve()
        )
        super().__init__(
            baseline_store=baseline_store,
            baseline_task_id=baseline_task_id,
            baseline_batch_id=baseline_batch_id,
            baseline_system_version=baseline_system_version,
            current_version=current_version,
            current_version_is_live=False,
            dependency_root=dep_root,
            adapter_config=None,
            base_url=self.provider_base_url,
            qa_path=qa_path,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
            target_id=target_id,
            adapter_id=adapter_id,
            track=track,
            metric_ids=metric_ids,
            retests_dir=retests_dir,
            token_env=token_env,
            runner_script=None,
            python_executable=None,
            runner_identity="flags",
            base_dir=base_dir,
            level=level,
            formal=formal,
            timeout_s=timeout_s,
            prefix=prefix,
            transport="eval_provider_http",
            kb=None,
            allow_remote=True,
            require_system_version=False,
            runner_metric_ids=metric_ids,
            task_id_prefix=task_id_prefix,
            lease_seconds=lease_seconds if lease_seconds is not None else max(float(timeout_s) + 60.0, 240.0),
            wait_seconds=wait_seconds,
            poll_interval_s=poll_interval_s,
            max_attempts=max_attempts,
        )
        self._serial_lock_path = self.retests_dir / "provider_serial.lock"

    def _auth_headers(self) -> dict[str, str]:
        env_name = self.token_env or self.optional_token_env
        if not env_name:
            return {}
        token = os.environ.get(env_name, "").strip()
        return {"Authorization": f"Bearer {token}"} if token else {}

    @contextmanager
    def _serial_provider_gate(self, *, timeout_s: float | None = None):
        """Ensure at most ONE live HTTP fresh request hits 8901 at a time."""
        budget = float(timeout_s if timeout_s is not None else max(self.timeout_s, 60.0))
        deadline = time.monotonic() + budget
        self.retests_dir.mkdir(parents=True, exist_ok=True)
        lock_file = self._serial_lock_path
        acquired_fd: int | None = None
        with _PROCESS_SERIAL_LOCK:
            while True:
                try:
                    acquired_fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                    os.write(
                        acquired_fd,
                        json.dumps({"pid": os.getpid(), "at": utcnow().isoformat()}).encode(),
                    )
                    break
                except FileExistsError as exc:
                    # Reclaim stale lock older than lease_seconds
                    try:
                        age = time.time() - lock_file.stat().st_mtime
                        if age > max(float(self.lease_seconds), 300.0):
                            lock_file.unlink(missing_ok=True)
                            continue
                    except OSError:
                        pass
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"8901 串行测量门禁等待超时（>{budget:.0f}s），已有在途 fresh 任务"
                        ) from exc
                    time.sleep(min(0.25, max(0.05, deadline - time.monotonic())))
            try:
                yield
            finally:
                if acquired_fd is not None:
                    try:
                        os.close(acquired_fd)
                    except OSError:
                        pass
                try:
                    lock_file.unlink(missing_ok=True)
                except OSError:
                    pass

    def _preflight_healthz(self) -> dict[str, Any]:
        url = f"{self.provider_base_url}/healthz"
        status, data, err = _http_request_json(
            "GET", url, headers=self._auth_headers(), timeout=15.0,
            proxy_url=self.proxy_url, proxy_env=self.proxy_env,
        )
        if status != 200 or not isinstance(data, dict):
            raise ProposalLifecycleError(
                "PROVIDER_UNREACHABLE",
                f"Eval Provider /healthz 不可达或返回异常（HTTP {status}：{err or data}）",
            )
        problems: list[str] = []
        if data.get("status") != "ok":
            problems.append(f"status={data.get('status')!r}")
        if data.get("fresh_measurement") is not True:
            problems.append(f"fresh_measurement={data.get('fresh_measurement')!r}（要求 True）")
        if data.get("target_id") != self.target_id:
            problems.append(f"target_id={data.get('target_id')!r}（要求 {self.target_id!r}）")
        if data.get("adapter_id") != self.adapter_id:
            problems.append(f"adapter_id={data.get('adapter_id')!r}（要求 {self.adapter_id!r}）")
        if data.get("dataset_version") != self.dataset_version:
            problems.append(
                f"dataset_version={data.get('dataset_version')!r}（要求 {self.dataset_version!r}）"
            )
        if problems:
            raise ProposalLifecycleError(
                "PROVIDER_IDENTITY_MISMATCH",
                "Eval Provider 身份/能力校验失败（fail-closed）：" + "；".join(problems),
            )
        return data

    def _append_invocation(self, out_dir: Path, record: Mapping[str, Any]) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / "runner_invocations.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(record), ensure_ascii=False) + "\n")

    def _materialize_provider_batch(
        self,
        *,
        out_dir: Path,
        request: VerificationRequest,
        provider_task_id: str,
        provider_diagnostic_id: str,
        healthz: Mapping[str, Any],
        task_detail: Mapping[str, Any],
        metric_results: Sequence[Mapping[str, Any]],
        started_at: datetime,
        finished_at: datetime,
    ) -> tuple[str, str]:
        """Write deterministic per-request report_store.db, RUN JSON and provider evidence."""
        if not metric_results:
            raise ProposalLifecycleError("PROVIDER_EMPTY_RESULT", "Eval Provider 未返回任何指标结果")
        batch_ids = {str(r.get("batch_id") or "").strip() for r in metric_results}
        batch_ids.discard("")
        if len(batch_ids) != 1:
            raise ProposalLifecycleError(
                "PROVIDER_BATCH_INVALID",
                f"Eval Provider 返回的 batch_id 缺失或不唯一：{sorted(batch_ids)}",
            )
        batch_id = next(iter(batch_ids))
        if batch_id == self.baseline_batch_id or batch_id == request.source_batch_id:
            raise ProposalLifecycleError(
                "PROVIDER_REUSED_BASELINE",
                f"Eval Provider 返回了历史基线批次 {batch_id}，拒绝作为新测量",
            )
        run_id = _allocate_run_id(out_dir, baseline_task_id=self.baseline_task_id, now=finished_at)
        out_dir.mkdir(parents=True, exist_ok=True)
        runs_dir = out_dir / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)

        # Save raw upstream HTTP payloads for auditability (no secrets/tokens).
        (out_dir / "provider_response.json").write_text(
            json.dumps(
                {
                    "schema": "openkb.eval_provider_http.response.v1",
                    "provider_base_url": self.provider_base_url,
                    "provider_task_id": provider_task_id,
                    "provider_diagnostic_id": provider_diagnostic_id,
                    "run_id": run_id,
                    "batch_id": batch_id,
                    "started_at": started_at.isoformat(),
                    "finished_at": finished_at.isoformat(),
                    "healthz": dict(healthz),
                    "task_detail": dict(task_detail),
                    "metric_results": [dict(r) for r in metric_results],
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )

        # Normalize result rows to match eval_provider's underlying report_store format:
        # diagnostic_id is None in formal eval_batches (provider_diagnostic_id is
        # preserved in provenance & provider_response.json), while status/value/sample/
        # CI/qualification/coverage/evidence_refs remain 100% faithful.
        normalized_results: list[dict[str, Any]] = []
        probe_version = "1.0.0"
        all_evidence_refs: list[str] = []
        for raw_row in metric_results:
            row = json.loads(json.dumps(raw_row))
            row["diagnostic_id"] = None
            row["task_id"] = self.target_id
            prov = dict(row.get("provenance") or {})
            prov.setdefault("provider_task_id", provider_task_id)
            prov.setdefault("provider_diagnostic_id", provider_diagnostic_id)
            if prov.get("probe_version"):
                probe_version = str(prov["probe_version"])
            fps = dict(prov.get("fingerprints") or {}) if isinstance(prov.get("fingerprints"), dict) else {}
            ds_fp = dict(fps.get(self.dataset_id) or {}) if isinstance(fps.get(self.dataset_id), dict) else {}
            ds_fp.setdefault("dataset", self.dataset_version)
            if not ds_fp.get("corpus") and self.corpus_fingerprint:
                ds_fp["corpus"] = self.corpus_fingerprint
                prov["corpus_fingerprint_source"] = "configured_verified_8093_version_hash"
            fps[self.dataset_id] = ds_fp
            prov["fingerprints"] = fps
            row["provenance"] = prov
            normalized_results.append(row)
            for ref in row.get("evidence_refs") or []:
                if isinstance(ref, str) and ref:
                    all_evidence_refs.append(ref)

        evidence_entries: list[dict[str, Any]] = [
            {
                "evidence_id": ref,
                "dataset_id": self.dataset_id,
                "probe": "retrieve",
                "k": 5,
                "attempts": 1,
                "error_codes": [],
                "payload_digest": sha256(f"{batch_id}:{ref}".encode()).hexdigest(),
                "metadata": {
                    "source": "eval_provider_http",
                    "provider_task_id": provider_task_id,
                    "batch_id": batch_id,
                },
            }
            for ref in dict.fromkeys(all_evidence_refs)
        ]

        payload = {
            "batch_id": batch_id,
            "scope": {
                "task_id": self.target_id,
                "adapter_id": self.adapter_id,
                "tested_system": self.target_id,
                "track": self.track,
                "question_source": None,
            },
            "diagnostic_id": None,
            "status": "completed",
            "capability": {
                "mode": "whitebox",
                "probe_version": probe_version,
                "probes": ["audit", "query", "retrieve"],
                "modes": ["whitebox"],
            },
            "capability_error": None,
            "results": normalized_results,
            "evidence": evidence_entries,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
        }

        store_path = out_dir / "report_store.db"
        with closing(sqlite3.connect(str(store_path), timeout=30)) as conn:
            _init_report_store_schema(conn)
            conn.execute(
                "INSERT OR REPLACE INTO eval_batches(batch_id, task_id, payload) VALUES (?, ?, ?)",
                (batch_id, self.target_id, json.dumps(payload, ensure_ascii=False)),
            )
            conn.execute(
                "INSERT OR REPLACE INTO eval_batch_runs(batch_id, run_id) VALUES (?, ?)",
                (batch_id, run_id),
            )
            for ev_payload in evidence_entries:
                conn.execute(
                    "INSERT OR REPLACE INTO eval_evidence(evidence_id, payload) VALUES (?, ?)",
                    (ev_payload["evidence_id"], json.dumps(ev_payload, ensure_ascii=False)),
                )
            conn.commit()

        # Write standardized RUN JSON & metadata-only cases summary (no raw QA text).
        qa_sha = sha256(self.qa_path.read_bytes()).hexdigest() if self.qa_path.is_file() else None
        raw_valid = (normalized_results[0].get("sample") or {}).get("valid_count")
        sample_count = int(raw_valid) if isinstance(raw_valid, int) else None
        upstream_corpus = task_detail.get("corpus") if isinstance(task_detail.get("corpus"), dict) else {}
        run_artifact = {
            "run_id": run_id,
            "batch_id": batch_id,
            "provider_task_id": provider_task_id,
            "provider_diagnostic_id": provider_diagnostic_id,
            "formal": True,
            "trigger_level": self.level,
            "versions": {
                "probe_version": probe_version,
                "scoring_version": (normalized_results[0].get("provenance") or {}).get("scoring_version"),
                "registry_version": (normalized_results[0].get("provenance") or {}).get("registry_version"),
            },
            "dataset": {
                "dataset_id": self.dataset_id,
                "version": self.dataset_version,
                "sha256": qa_sha,
                "sample_count": sample_count,
            },
            "kb": {"name": self.target_id},
            "corpus": {
                "versionHash": self.corpus_fingerprint or None,
                "n_docs": upstream_corpus.get("n_docs"),
                "n_chunks": upstream_corpus.get("n_chunks"),
                "n_collections": upstream_corpus.get("n_collections"),
            },
            "observation_only": bool(
                normalized_results[0].get("status") == "observation"
                or (sample_count is not None and sample_count < 200)
            ),
        }
        (runs_dir / f"{run_id}.json").write_text(
            json.dumps(run_artifact, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        # Write evidence-ref index lines (metadata only, zero raw QA text).
        cases_path = runs_dir / f"{run_id}.cases.jsonl"
        lines = [
            json.dumps(
                {
                    "evidence_ref": ref,
                    "batch_id": batch_id,
                    "dataset_id": self.dataset_id,
                    "source": "eval_provider_http",
                },
                ensure_ascii=False,
            )
            for ref in all_evidence_refs
        ]
        cases_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return run_id, batch_id

    def sync_to_shared_db(self, store_path: Path, *, batch_id: str) -> dict[str, Any] | None:
        """Idempotently sync a completed measurement batch into Scheme A shared DB."""
        if not self.auto_sync_shared_db or self.shared_db_path is None:
            return None
        try:
            summary = sync_report_store_with_corpus_fingerprint(
                store_path,
                self.shared_db_path,
                corpus_fingerprint=self.corpus_fingerprint or None,
                dataset_id=self.dataset_id,
                dependency_root=self.dependency_root,
                batch_ids=[batch_id],
                init_if_missing=True,
            )
            result: dict[str, Any] = summary
        except Exception as exc:  # noqa: BLE001
            result = {
                "ok": False,
                "shared_db": str(self.shared_db_path),
                "batch_id": batch_id,
                "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            }
        try:
            (store_path.parent / "shared_db_sync.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        return result

    def _execute_http_provider(self, request: VerificationRequest, out_dir: Path) -> tuple[str, str]:
        """Run one serial HTTP fresh measurement cycle against 8901."""
        headers = self._auth_headers()
        req_id = request.binding.request_id
        idem_key = f"evalagent-{sha256(req_id.encode()).hexdigest()[:24]}"
        diag_id = f"fresh-{sha256(req_id.encode()).hexdigest()[:16]}"
        with self._serial_provider_gate(timeout_s=self.timeout_s):
            started_at = utcnow()
            mono_start = time.monotonic()
            healthz = self._preflight_healthz()
            create_body = {
                "adapter_id": self.adapter_id,
                "dataset_ids": [self.dataset_id],
                "dataset_versions": {self.dataset_id: self.dataset_version},
                "metric_ids": list(self.metric_ids),
                "sampling": {"strategy": "all"},
                "diagnostic_id": diag_id,
                "trigger_level": self.level,
                "report_format": "markdown",
            }
            c_status, c_data, c_err = _http_request_json(
                "POST",
                f"{self.provider_base_url}/api/v1/tasks/create",
                body=create_body,
                headers={**headers, "Idempotency-Key": idem_key},
                timeout=30.0,
                proxy_url=self.proxy_url,
                proxy_env=self.proxy_env,
            )
            if c_status not in (200, 201, 202) or not isinstance(c_data, dict):
                raise ProposalLifecycleError(
                    "PROVIDER_TASK_CREATE_FAILED",
                    f"Eval Provider /api/v1/tasks/create 失败（HTTP {c_status}：{c_err or c_data}）",
                )
            provider_task_id = str(
                c_data.get("task_id") or ((c_data.get("data") or {}).get("task_id")) or ""
            ).strip()
            if not provider_task_id:
                raise ProposalLifecycleError(
                    "PROVIDER_TASK_ID_MISSING",
                    f"Eval Provider 未返回 task_id：{c_data}",
                )

            # Poll GET /api/v1/tasks/{task_id}/detail until terminal or timeout
            deadline = mono_start + float(self.timeout_s)
            delay = self.poll_start_s
            task_detail: dict[str, Any] = {}
            while True:
                t_status, t_data, t_err = _http_request_json(
                    "GET",
                    f"{self.provider_base_url}/api/v1/tasks/{urllib.parse.quote(provider_task_id, safe='')}/detail",
                    headers=headers,
                    timeout=30.0,
                    proxy_url=self.proxy_url,
                    proxy_env=self.proxy_env,
                )
                if t_status == 200 and isinstance(t_data, dict):
                    payload_obj = t_data.get("data") if isinstance(t_data.get("data"), dict) else t_data
                    task_obj = payload_obj.get("task") if isinstance(payload_obj.get("task"), dict) else payload_obj
                    state = str(task_obj.get("status") or "").lower()
                    task_detail = payload_obj
                    if state == "completed":
                        break
                    if state in {"failed", "canceled", "cancelled", "error"}:
                        raise ProposalLifecycleError(
                            "PROVIDER_TASK_FAILED",
                            f"Eval Provider 任务 {provider_task_id} 终态失败（status={state}）",
                        )
                elif t_status in (400, 401, 403, 404):
                    raise ProposalLifecycleError(
                        "PROVIDER_TASK_DETAIL_FAILED",
                        f"查询任务详情失败（HTTP {t_status}：{t_err or t_data}）",
                    )
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Eval Provider 任务 {provider_task_id} 超过 {self.timeout_s:.0f}s 未完成"
                    )
                time.sleep(min(delay, max(0.05, deadline - time.monotonic())))
                delay = min(self.poll_max_s, delay * 1.5)

            # Fetch metric details with all 5 required query params
            metrics_meta = task_detail.get("metrics") if isinstance(task_detail.get("metrics"), list) else []
            run_id_by_metric: dict[str, str] = {}
            for m in metrics_meta:
                if isinstance(m, dict) and m.get("metric_id"):
                    run_id_by_metric[str(m["metric_id"])] = str(
                        m.get("metric_run_id") or f"{m['metric_id']}:{self.dataset_id}"
                    )
            metric_results: list[dict[str, Any]] = []
            for metric_id in self.metric_ids:
                metric_run_id = run_id_by_metric.get(metric_id, f"{metric_id}:{self.dataset_id}")
                qs = urllib.parse.urlencode(
                    {
                        "tested_system": self.target_id,
                        "adapter_id": self.adapter_id,
                        "task_id": provider_task_id,
                        "metric_run_id": metric_run_id,
                        "dataset_ids": self.dataset_id,
                    }
                )
                m_url = (
                    f"{self.provider_base_url}/api/v1/metrics/"
                    f"{urllib.parse.quote(metric_id, safe='')}/detail?{qs}"
                )
                m_status, m_data, m_err = _http_request_json(
                    "GET", m_url, headers=headers, timeout=30.0,
                    proxy_url=self.proxy_url, proxy_env=self.proxy_env,
                )
                if m_status != 200 or not isinstance(m_data, dict):
                    raise ProposalLifecycleError(
                        "PROVIDER_METRIC_DETAIL_FAILED",
                        f"拉取指标 {metric_id} 详情失败（HTTP {m_status}：{m_err or m_data}）",
                    )
                result_obj = m_data.get("result")
                if not isinstance(result_obj, dict) and isinstance(m_data.get("data"), dict):
                    result_obj = m_data["data"].get("result") or m_data["data"]
                if not isinstance(result_obj, dict):
                    raise ProposalLifecycleError(
                        "PROVIDER_METRIC_DETAIL_INVALID",
                        f"指标 {metric_id} 详情缺少 result 对象",
                    )
                metric_results.append(result_obj)

            finished_at = utcnow()
            duration_s = round(time.monotonic() - mono_start, 3)
            run_id, batch_id = self._materialize_provider_batch(
                out_dir=out_dir,
                request=request,
                provider_task_id=provider_task_id,
                provider_diagnostic_id=diag_id,
                healthz=healthz,
                task_detail=task_detail,
                metric_results=metric_results,
                started_at=started_at,
                finished_at=finished_at,
            )
            self._append_invocation(
                out_dir,
                {
                    "at": started_at.isoformat(),
                    "finished_at": finished_at.isoformat(),
                    "duration_s": duration_s,
                    "provider_kind": self.provider_kind,
                    "provider_base_url": self.provider_base_url,
                    "provider_task_id": provider_task_id,
                    "run_id": run_id,
                    "batch_id": batch_id,
                    "idempotency_key": idem_key,
                },
            )
            return run_id, batch_id

    def _execute_claimed(self, request: VerificationRequest, lease: _RetestLease) -> str:
        """Override subprocess runner execution with serial HTTP 8901 dispatch."""
        row = lease.row
        out_dir = Path(row["out_dir"])
        task_id = str(row["task_id"])
        recovered, reasons = self._select_completed(out_dir, request, task_id=task_id)
        if recovered is None:
            stop, heartbeat = self._start_heartbeat(lease)
            try:
                try:
                    info = getattr(self._submit_local, "info", None)
                    if isinstance(info, dict):
                        info.update(dispatched=True, runner_invoked=True, action="dispatched")
                    self._execute_http_provider(request, out_dir)
                except TimeoutError as exc:
                    self._release(lease, status="unknown", error=f"timeout: {exc}"[:800])
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._release(lease, status="failed", error=f"{type(exc).__name__}: {exc}"[:800])
                    raise
            finally:
                stop.set()
                heartbeat.join(timeout=2.0)
            recovered, reasons = self._select_completed(out_dir, request, task_id=task_id)
        if recovered is None:
            error = self._no_usable_batch_error(out_dir, reasons)
            self._release(lease, status="failed", error=error[:800])
            raise ProposalLifecycleError("METRIC_SUBMISSION_REJECTED", error)
        run_id, batch_id, payload = recovered
        committed = self._finish(
            lease, run_id=run_id, batch_id=batch_id,
            batch_status=str(payload.get("status") or ""),
        )
        if committed is None:
            return self._settle_lost_lease(request)
        self.sync_to_shared_db(out_dir / "report_store.db", batch_id=batch_id)
        return task_id


__all__ = [
    "EvalProviderHttpMeasurementProvider",
    "build_url_opener",
    "is_loopback_host",
    "is_tailnet_host",
    "resolve_proxy_for_url",
]
