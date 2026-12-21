"""Release runtime controller for the W5 self-contained package.

This file is copied into ``<release>/release/control.py``.  It owns only the
release-local runtime directory: initialize fixture/accounts, start/stop the
real Probe and formal management services, health-check, backup and restore.
No development-repository path or dev PYTHONPATH is required.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import argparse
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "agent"
DEPS = ROOT / "runtime_deps" / "openkb-eval-adapters"
DATA = ROOT / "data" / "s4_candidates"
SERVICES = ROOT / "services" / "openkb"
TARGET = "s4_candidates"
PROBE_TOKEN_ENV = "OPENKB_EVAL_PROBE_TOKEN"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _clean_env() -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() in {
            "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "WINDIR",
            "LOCALAPPDATA", "USERPROFILE", "APPDATA", "COMSPEC",
        }
    }
    env["PYTHONUTF8"] = "1"
    return env


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def _runtime_path(root: Path, runtime: Path | None) -> Path:
    return (runtime if runtime is not None else root / "runtime").resolve()


def _http_json(url: str, timeout: float = 3.0) -> tuple[int, Any]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw) if raw else None
        except Exception:
            return exc.code, None
    except Exception:
        return 0, None


def _wait_health(url: str, timeout: float, process: subprocess.Popen | None = None) -> tuple[bool, Any]:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        if process is not None and process.poll() is not None:
            return False, last
        status, data = _http_json(url, timeout=2.0)
        last = data
        if status == 200:
            return True, data
        time.sleep(0.2)
    return False, last


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _wait_dead(pid: int, timeout: float) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)
        if not handle:
            return True
        try:
            return kernel32.WaitForSingleObject(handle, int(timeout * 1000)) == 0
        finally:
            kernel32.CloseHandle(handle)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_alive(pid)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed_formal_pending(db_path: Path, evidence_dir: Path, calibration: Path) -> str:
    """Explicit isolated-acceptance only: create the W5 judge calibration fixture."""
    sys.path.insert(0, str(AGENT / "src"))
    from openkb_eval.agent_core.models import (
        ChangeContent, ChangeProposal, EvidenceRef, EvidenceSource, ProposalType, RiskLevel,
    )
    from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore
    from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL
    from openkb_eval.evolve.proposal_store import ProposalSubmission

    before = _read_json(calibration)
    after = {
        "judge_version": "v2", "prompt_version": "p2",
        "canary_band": {"lower": 0.82, "upper": 1.0}, "iaa_kappa": 0.70,
    }
    conn = sqlite3.connect(db_path)
    conn.executescript(DEFAULT_DDL.read_text(encoding="utf-8"))
    with conn:
        conn.execute(
            "INSERT INTO event (event_code, metric_code, metric_value, target_value, breach_value, "
            "breach_desc, level, created_at) VALUES "
            "('EVENT-W5', 'recall_in_domain', 0.8492063492063492, 0.9, 0.0507936507936508, "
            "'W5 release acceptance fixture', 'T2', '2026-12-20')",
        )
        conn.execute(
            "INSERT INTO evolution_loop (loop_code, event_id, level, trigger_desc, started_at) "
            "VALUES ('LOOP-W5', 1, 'T2', 'W5 release acceptance fixture', '2026-12-20')",
        )
        conn.execute(
            "INSERT INTO attribution_record (attribution_code,event_id,loop_id,status,root_cause_class,"
            "hypothesis,created_at) VALUES ('ATTR-W5',1,1,'SUFFICIENT_EVIDENCE','CONFIG',"
            "'W5 release acceptance fixture','2026-12-20')",
        )
        conn.execute(
            "INSERT INTO evidence (evidence_code,evidence_type,title,detail,created_at) VALUES "
            "('W5-r1-EV-01','metric','W5 release fixture baseline','release baseline metadata','2026-12-20')",
        )
    store = FormalProposalStore(conn, payload_root=evidence_dir)
    submission = ProposalSubmission(
        run_id="W5-RELEASE", round=1, target_id=TARGET, recipe_id="RCP-W5-RELEASE",
        is_mock=False,
        proposal=ChangeProposal(
            proposal_id="PROP-W5-RELEASE", incident_ref="EVENT-W5", attribution_ref="ATTR-W5",
            proposal_type=ProposalType.PROMPT_CONFIG, target_component="s4_candidates.judge",
            change_content=ChangeContent(before=before, after=after),
            rationale="W5 clean-release reversible judge calibration acceptance fixture",
            evidence_chain=["EV-01"],
            expected_gain="W5 acceptance: restore exact pre-change target version and archive recovery",
            rollback_plan="restore pre-change judge calibration snapshot",
            risk_level=RiskLevel.HIGH,
        ),
        evidence=(EvidenceRef(
            evidence_id="EV-01", source=EvidenceSource.METRIC_RESULT,
            locator="report-store://release-baseline", supports="W5 release baseline",
            produced_by_step=1, is_mock=False,
        ),),
    )
    evidence_dir.mkdir(parents=True, exist_ok=True)
    store.save_drafts(1, 1, [submission], evidence_codes={"EV-01": "W5-r1-EV-01"})
    queued = store.enqueue([submission])[0].record
    if queued is None:
        raise RuntimeError("failed to initialize release formal proposal")
    conn.commit()
    conn.close()
    return queued.proposal_ref


def _initialize_empty_formal(db_path: Path) -> None:
    """Initialize schema only: normal init never seeds events, proposals or evidence."""
    sys.path.insert(0, str(AGENT / "src"))
    from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL

    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.executescript(DEFAULT_DDL.read_text(encoding="utf-8"))
    finally:
        conn.close()


def cmd_init(
    root: Path, runtime: Path, probe_port: int | None, formal_port: int | None,
    fresh: bool, acceptance_mode: str = "formal",
) -> int:
    if runtime.exists() and any(runtime.iterdir()):
        if not fresh:
            print(json.dumps({"status": "ERROR", "error": "runtime directory non-empty; use --fresh"}, ensure_ascii=False))
            return 2
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True, exist_ok=True)
    probe_port = probe_port or _free_port()
    formal_port = formal_port or _free_port()
    token = secrets.token_urlsafe(32)
    secrets_dir = runtime / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "probe_token.txt").write_text(token, encoding="utf-8")
    (runtime / "logs").mkdir()
    args = argparse.Namespace(
        root=root, runtime=runtime, probe_port=probe_port, formal_port=formal_port,
        fresh=fresh, token=token,
    )
    # Runtime Probe copy: code and KB are local to this release, never dev paths.
    shutil.copytree(SERVICES / "openkb", runtime / "probe" / "openkb")
    shutil.copytree(DATA / "kb", runtime / "probe" / "kb")
    sys.path.insert(0, str(AGENT / "src"))
    from openkb_eval.evolve.judge_calibration_executor import JudgeCalibrationExecutor

    calibration = runtime / "calibration.json"
    before = {
        "judge_version": "v1", "prompt_version": "p1",
        "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
    }
    _write_json(calibration, before)
    target_version = JudgeCalibrationExecutor(calibration, target_id=TARGET).current_version()
    if acceptance_mode == "isolated":
        proposal_ref = _seed_formal_pending(
            runtime / "formal.sqlite", runtime / "formal.sqlite.evidence", calibration,
        )
    elif acceptance_mode == "formal":
        # Normal initialization must not create any acceptance proposal.  Real
        # capabilities/configuration are explicit; missing dependencies are
        # reported by the formal profile rather than replaced by a fixture.
        _initialize_empty_formal(runtime / "formal.sqlite")
        proposal_ref = None
    else:
        raise ValueError(f"unsupported acceptance mode: {acceptance_mode}")
    baseline_meta = _read_json(DATA / "baseline_metadata.json")
    # Adapter template only changes the local service URL.
    import yaml
    adapter = yaml.safe_load((DATA / "adapter.template.yaml").read_text(encoding="utf-8"))
    adapter["base_url"] = f"http://127.0.0.1:{probe_port}"
    (runtime / "adapter.yaml").write_text(
        yaml.safe_dump(adapter, allow_unicode=True, sort_keys=False), encoding="utf-8",
    )
    probe_cfg = yaml.safe_load((SERVICES / "config.template.yaml").read_text(encoding="utf-8")) or {}
    probe_cfg.setdefault("server", {}).update(host="127.0.0.1", port=probe_port)
    probe_cfg.setdefault("probe", {}).update(token=token, kb=TARGET, retriever="bm25")
    probe_cfg["probe"].setdefault("inject", {}).update(enabled=False, token=secrets.token_urlsafe(12))
    probe_cfg.setdefault("retrieval", {})["retriever"] = "bm25"
    probe_cfg.setdefault("answer", {})["mode"] = "extract"
    (runtime / "probe" / "config.yaml").write_text(
        yaml.safe_dump(probe_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8",
    )
    accounts = [
        {"username": "QA1", "password": secrets.token_urlsafe(24), "role": "quality", "approver": True},
        {"username": "Ops1", "password": secrets.token_urlsafe(24), "role": "ops", "approver": True},
    ]
    _write_json(runtime / "accounts.json", accounts)
    retest = {
        "kind": "report_store_runner",
        "baseline_store": str((DATA / "report_store.db").resolve()),
        "baseline_task_id": baseline_meta["run_id"],
        "baseline_batch_id": baseline_meta["batch_id"],
        "baseline_system_version": target_version,
        "current_version": {"kind": "judge_calibration", "path": str(calibration), "target_id": TARGET},
        "dependency_root": str(DEPS.resolve()),
        "adapter_config": str((runtime / "adapter.yaml").resolve()),
        "base_url": f"http://127.0.0.1:{probe_port}",
        "qa_path": str((DATA / "eval" / "datasets" / "S4-D1" / "qa.jsonl").resolve()),
        "dataset_id": "QA-D1", "target_id": TARGET, "adapter_id": "httpjson", "track": "PUBLIC",
        "metric_ids": ["recall_in_domain", "ndcg"],
        "retests_dir": str((runtime / "retests").resolve()),
        "token_env": PROBE_TOKEN_ENV, "level": "T2", "formal": True,
        "timeout_s": 300, "window_s": 3600, "max_polls": 10, "actor_id": "executor",
    }
    _write_json(runtime / "retest.json", retest)
    config = {
        "schema": "evalagent-release-runtime/v1", "root": str(root.resolve()),
        "runtime": str(runtime), "host": "127.0.0.1",
        "formal_port": formal_port, "probe_port": probe_port,
        "db": "formal.sqlite", "accounts": "accounts.json", "calibration": "calibration.json",
        "retest": "retest.json", "proposal_ref": proposal_ref, "target_id": TARGET,
        "acceptance_mode": acceptance_mode,
    }
    _write_json(runtime / "config.json", config)
    print(json.dumps({
        "status": "INITIALIZED", "runtime": str(runtime), "formal_port": formal_port,
        "probe_port": probe_port, "proposal_ref": proposal_ref,
        "acceptance_mode": acceptance_mode,
        "business_proposal_count": 1 if acceptance_mode == "isolated" else 0,
        "accounts_file": str(runtime / "accounts.json"),
        "note": (
            "Explicit isolated acceptance fixture; not a real five-stage proposal."
            if acceptance_mode == "isolated" else
            "Normal empty business database; no acceptance fixture was created. "
            "Missing live capabilities are reported by the formal profile."
        ) + " Passwords/tokens are generated only in runtime; see docs/ACCOUNTS.md.",
    }, ensure_ascii=False, indent=2))
    return 0


def _load_config(runtime: Path) -> dict[str, Any]:
    path = runtime / "config.json"
    if not path.is_file():
        raise FileNotFoundError(f"runtime is not initialized: {runtime}")
    return _read_json(path)


def _pidfile(runtime: Path) -> Path:
    return runtime / "pids.json"


def _read_pids(runtime: Path) -> dict[str, Any]:
    path = _pidfile(runtime)
    return _read_json(path) if path.is_file() else {}


def cmd_start(root: Path, runtime: Path) -> int:
    config = _load_config(runtime)
    host = config["host"]
    # A restored runtime stores state/config only.  Repopulate the Probe code
    # and KB snapshot from this release if they are not present yet.
    if not (runtime / "probe" / "openkb").is_dir():
        shutil.copytree(SERVICES / "openkb", runtime / "probe" / "openkb")
    if not (runtime / "probe" / "kb").is_dir():
        shutil.copytree(DATA / "kb", runtime / "probe" / "kb")
    pids = _read_pids(runtime)
    env_base = _clean_env()
    logs = runtime / "logs"
    logs.mkdir(exist_ok=True)
    started: dict[str, Any] = {}
    probe_process: subprocess.Popen | None = None
    formal_process: subprocess.Popen | None = None
    if not (isinstance(pids.get("probe", {}).get("pid"), int) and _pid_alive(pids["probe"]["pid"])):
        env = dict(env_base)
        env["PYTHONPATH"] = str(runtime / "probe")
        log = (logs / "probe.log").open("ab")
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "openkb.service"], cwd=runtime / "probe", env=env,
            stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        probe_process = proc
        started["probe"] = proc.pid
        pids["probe"] = {"pid": proc.pid, "started_at": utcnow(),
                         "command": ["python", "-B", "-m", "openkb.service"]}
    if not (isinstance(pids.get("formal", {}).get("pid"), int) and _pid_alive(pids["formal"]["pid"])):
        env = dict(env_base)
        env[PROBE_TOKEN_ENV] = (runtime / "secrets" / "probe_token.txt").read_text(encoding="utf-8").strip()
        log = (logs / "formal.log").open("ab")
        # Normal init is explicit formal. Older restored isolated fixtures
        # without the field keep their original isolated profile.
        acceptance_mode = config.get("acceptance_mode", "isolated")
        profile = "isolated" if acceptance_mode == "isolated" else "formal"
        formal_command = [
                sys.executable, "-B", str(AGENT / "formal_server.py"),
                "--db", str(runtime / config["db"]),
                "--accounts", str(runtime / config["accounts"]),
                "--calibration", str(runtime / config["calibration"]),
                "--target-id", config["target_id"], "--host", host,
                "--port", str(config["formal_port"]),
                "--retest-config", str(runtime / config["retest"]),
                "--profile", profile,
            ]
        if config.get("agent_config"):
            formal_command += ["--config", str(config["agent_config"])]
        if config.get("judge_consumer_url"):
            formal_command += ["--judge-consumer-url", str(config["judge_consumer_url"])]
        if isinstance(config.get("session_ttl_seconds"), (int, float)):
            formal_command += ["--session-ttl-seconds", str(config["session_ttl_seconds"])]
        proc = subprocess.Popen(
            formal_command,
            cwd=AGENT, env=env, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        formal_process = proc
        started["formal"] = proc.pid
        pids["formal"] = {"pid": proc.pid, "started_at": utcnow(),
                          "command": ["python", "-B", "formal_server.py"]}
    _write_json(_pidfile(runtime), pids)
    probe_ok, probe_health = _wait_health(
        f"http://{host}:{config['probe_port']}/health", 30, probe_process,
    )
    formal_ok, formal_health = _wait_health(
        f"http://{host}:{config['formal_port']}/api/v1/health", 45, formal_process,
    )
    if not (probe_ok and formal_ok):
        print(json.dumps({
            "status": "START_FAILED", "probe_healthy": probe_ok, "formal_healthy": formal_ok,
            "probe_health": probe_health, "formal_health": formal_health,
            "probe_log_tail": (logs / "probe.log").read_text(encoding="utf-8", errors="replace")[-1200:]
            if (logs / "probe.log").exists() else "",
            "formal_log_tail": (logs / "formal.log").read_text(encoding="utf-8", errors="replace")[-2000:]
            if (logs / "formal.log").exists() else "",
        }, ensure_ascii=False, indent=2))
        return 1
    _write_json(runtime / "last_start.json", {
        "at": utcnow(), "started_new": started, "probe": pids.get("probe"), "formal": pids.get("formal"),
        "probe_health": probe_health, "formal_health": formal_health,
    })
    print(json.dumps({
        "status": "RUNNING", "started_new": started, "runtime": str(runtime),
        "probe_url": f"http://{host}:{config['probe_port']}",
        "formal_url": f"http://{host}:{config['formal_port']}",
        "probe_health": probe_health, "formal_health": formal_health,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_stop(runtime: Path, force: bool) -> int:
    pids = _read_pids(runtime)
    if not pids:
        print(json.dumps({"status": "ALREADY_STOPPED", "runtime": str(runtime)}))
        return 0
    results: dict[str, Any] = {}
    for name in ("formal", "probe"):
        entry = pids.get(name)
        if not isinstance(entry, dict) or not isinstance(entry.get("pid"), int):
            continue
        pid = entry["pid"]
        item: dict[str, Any] = {"pid": pid}
        if not _pid_alive(pid):
            item.update({"was_alive": False, "stopped": True, "method": "already_exited"})
            results[name] = item
            continue
        item["was_alive"] = True
        if force:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, timeout=20, check=False)
            else:
                os.kill(pid, signal.SIGKILL)
            died = _wait_dead(pid, 10)
            item.update({"stopped": died, "method": "force_terminate"})
        else:
            method = "graceful_ctrl_break"
            try:
                if os.name == "nt":
                    os.kill(pid, signal.CTRL_BREAK_EVENT)
                else:
                    os.kill(pid, signal.SIGTERM)
            except OSError as exc:
                item["signal_error"] = f"{type(exc).__name__}: {exc}"
            died = _wait_dead(pid, 12)
            if not died:
                method = "graceful_timeout_fallback_terminate"
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                   capture_output=True, timeout=20, check=False)
                else:
                    os.kill(pid, signal.SIGKILL)
                died = _wait_dead(pid, 8)
            item.update({"stopped": died, "method": method})
        results[name] = item
    all_stopped = all(item.get("stopped") for item in results.values())
    record = {"at": utcnow(), "force": force, "all_stopped": all_stopped, "services": results}
    _write_json(runtime / ("last_stop_force.json" if force else "last_stop_graceful.json"), record)
    if all_stopped:
        _pidfile(runtime).unlink(missing_ok=True)
    print(json.dumps({"status": "STOPPED" if all_stopped else "STOP_INCOMPLETE", **record},
                     ensure_ascii=False, indent=2))
    return 0 if all_stopped else 1


def cmd_health(runtime: Path) -> int:
    config = _load_config(runtime)
    pids = _read_pids(runtime)
    host = config["host"]
    probe_status, probe_data = _http_json(f"http://{host}:{config['probe_port']}/health")
    formal_status, formal_data = _http_json(f"http://{host}:{config['formal_port']}/api/v1/health")
    calibration = _read_json(runtime / config["calibration"])
    healthy = (
        probe_status == 200 and formal_status == 200
        and all(_pid_alive(int(pids.get(name, {}).get("pid", 0))) for name in ("probe", "formal"))
    )
    result = {
        "status": "HEALTHY" if healthy else "UNHEALTHY",
        "probe_http": probe_status, "formal_http": formal_status,
        "probe": probe_data, "formal": formal_data,
        "target_judge_version": calibration.get("judge_version"),
        "pids": pids, "checked_at": utcnow(),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if healthy else 1


def _sqlite_backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)


BACKUP_SCHEMA = "evalagent-release-backup/v2"


def _canonical_digest(value: Any) -> str:
    """Same canonical JSON digest as StatefulChangeExecutor._digest."""
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _sqlite_tables(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        return {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }


def _sqlite_integrity(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    if rows != [("ok",)]:
        raise ValueError(f"SQLite integrity_check failed: {path.name}")


def _formal_requires_operations(database: Path) -> bool:
    tables = _sqlite_tables(database)
    with closing(sqlite3.connect(database)) as conn:
        if "change_request" in tables:
            statuses = {
                str(row[0]) for row in conn.execute("SELECT DISTINCT status FROM change_request")
            }
            if statuses - {"pending", "partially_approved", "rejected", "REJECTED"}:
                return True
        if "proposal_lifecycle_event" in tables:
            for (resulting,) in conn.execute(
                "SELECT DISTINCT resulting_status FROM proposal_lifecycle_event"
            ):
                if str(resulting).upper() in {
                    "APPLIED", "VERIFYING", "CONFIRMED", "EXPIRED", "ROLLED_BACK",
                }:
                    return True
    return False


def _formal_has_recovery_archive(database: Path) -> bool:
    tables = _sqlite_tables(database)
    if "rollback_recovery_archive" not in tables:
        return False
    with closing(sqlite3.connect(database)) as conn:
        return bool(conn.execute("SELECT 1 FROM rollback_recovery_archive LIMIT 1").fetchone())


def _evidence_refs(database: Path) -> list[tuple[str, str, str | None]]:
    """Return (table, payload_ref, expected_sha256) for controlled payload indexes."""
    tables = _sqlite_tables(database)
    result: list[tuple[str, str, str | None]] = []
    with closing(sqlite3.connect(database)) as conn:
        for table in ("evidence", "handoff_evidence"):
            if table not in tables:
                continue
            columns = {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}
            if "payload_ref" not in columns:
                continue
            digest_column = "payload_digest" if "payload_digest" in columns else "NULL"
            for ref, digest in conn.execute(
                f'SELECT payload_ref, {digest_column} FROM "{table}" WHERE payload_ref IS NOT NULL'
            ):
                if not isinstance(ref, str) or not ref:
                    raise ValueError(f"{table}.payload_ref is not a path")
                result.append((table, ref, str(digest) if digest else None))
    return result


def _validate_operation_database(path: Path) -> int:
    """Validate every persisted apply snapshot before a recovered runtime is enabled."""
    if "operation" not in _sqlite_tables(path):
        raise ValueError("operations ledger has no operation table")
    count = 0
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute("SELECT * FROM operation ORDER BY kind, proposal, request"):
            count += 1
            kind = row["kind"]
            receipt_raw = row["receipt"]
            restore_raw = row["restore_json"]
            if kind == "apply":
                try:
                    state = json.loads(restore_raw)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"CONFIG_SNAPSHOT_INVALID: proposal={row['proposal']} request={row['request']}"
                    ) from exc
                if not isinstance(state, dict):
                    raise ValueError(
                        f"CONFIG_SNAPSHOT_INVALID: proposal={row['proposal']} request={row['request']}"
                    )
                try:
                    actual = _canonical_digest(state)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"CONFIG_SNAPSHOT_INVALID: proposal={row['proposal']} request={row['request']}"
                    ) from exc
                if row["before_version"] and actual != row["before_version"]:
                    raise ValueError(
                        f"CONFIG_SNAPSHOT_DIGEST_MISMATCH: proposal={row['proposal']} request={row['request']}"
                    )
            if receipt_raw:
                try:
                    receipt = json.loads(receipt_raw)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"CONFIG_RECEIPT_INVALID: request={row['request']}") from exc
                good_status = "APPLIED" if kind == "apply" else "SUCCEEDED"
                if isinstance(receipt, dict) and receipt.get("status") == good_status:
                    if kind == "apply" and row["before_version"] and not str(row["before_version"]).startswith("sha256:"):
                        raise ValueError(f"CONFIG_SNAPSHOT_INVALID: request={row['request']}")
                    if receipt.get("request_id") not in (None, row["request"]):
                        raise ValueError(f"CONFIG_RECEIPT_BINDING_INVALID: request={row['request']}")
    return count


def _backup_locked(runtime: Path, config: dict[str, Any], output: Path) -> int:
    stage = output.parent / f".{output.name}.stage-{secrets.token_hex(4)}"
    stage.mkdir()
    try:
        db_name = str(config["db"])
        formal = runtime / db_name
        calibration = runtime / config.get("calibration", "calibration.json")
        operations = Path(str(calibration) + ".operations.sqlite3")
        evidence_dir = runtime / (db_name + ".evidence")
        if not formal.is_file() or not calibration.is_file() or not evidence_dir.is_dir():
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: formal database, calibration or evidence directory")
        if _formal_requires_operations(formal) and not operations.is_file():
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: active operations ledger")
        archival = _formal_has_recovery_archive(formal)
        ledger = runtime / "retests" / "retest_ledger.sqlite3"
        if archival and not ledger.is_file():
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: archived recovery has no retest ledger")

        sources: dict[str, Path] = {}
        sqlite_names: set[str] = set()
        components: dict[str, list[str]] = {
            "formal_database": [], "management_state": [], "target_and_operations": [],
            "controlled_evidence": [], "retests_and_assets": [],
        }

        def add(relative: str, source: Path, component: str, *, sqlite: bool = False) -> None:
            arc = "runtime/" + relative.replace("\\", "/")
            if arc in sources and sources[arc] != source:
                raise ValueError(f"duplicate backup member mapping: {relative}")
            sources[arc] = source
            if sqlite:
                sqlite_names.add(arc)
            if arc not in components[component]:
                components[component].append(arc)

        for name, component in (
            ("config.json", "management_state"), ("accounts.json", "management_state"),
            ("retest.json", "management_state"), ("adapter.yaml", "management_state"),
            ("secrets/probe_token.txt", "management_state"),
            ("probe/config.yaml", "management_state"),
        ):
            path = runtime / name
            if not path.is_file():
                raise ValueError(f"BACKUP_REQUIRED_COMPONENT_MISSING: {name}")
            add(name, path, component)
        add(db_name, formal, "formal_database", sqlite=True)
        add(str(calibration.relative_to(runtime)), calibration, "target_and_operations")
        if operations.is_file():
            add(str(operations.relative_to(runtime)), operations, "target_and_operations", sqlite=True)
        for path in sorted(evidence_dir.rglob("*")):
            if path.is_file() and not path.is_symlink():
                add(str(path.relative_to(runtime)), path, "controlled_evidence")
        # Payload refs are absolute in SQLite.  Validate ownership and content
        # before packaging; an index pointing outside the runtime or at missing
        # bytes is never silently turned into a "successful" backup.
        for table, ref, expected in _evidence_refs(formal):
            payload = Path(ref).resolve()
            if not payload.is_relative_to(runtime) or not payload.is_file():
                raise ValueError(f"BACKUP_EVIDENCE_OUTSIDE_RUNTIME: {table} {payload.name}")
            if not payload.is_relative_to(evidence_dir):
                # Preserve unusual in-runtime payload locations as well.
                add(str(payload.relative_to(runtime)), payload, "controlled_evidence")
            if expected and sha256_file(payload) != expected:
                raise ValueError(f"BACKUP_EVIDENCE_DIGEST_MISMATCH: {table} {payload.name}")

        retests_dir = runtime / "retests"
        if retests_dir.is_dir():
            for path in sorted(retests_dir.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    add(str(path.relative_to(runtime)), path, "retests_and_assets",
                        sqlite=path.suffix.lower() in {".sqlite", ".sqlite3", ".db"})
        retest_config = _read_json(runtime / config.get("retest", "retest.json"))
        if retest_config.get("kind") == "report_store_runner":
            baseline = Path(str(retest_config.get("baseline_store") or "")).resolve()
            qa = Path(str(retest_config.get("qa_path") or "")).resolve()
            if not baseline.is_file() or not qa.is_file():
                raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: retest baseline or QA material")
            add("recovery_assets/baseline_report_store.db", baseline, "retests_and_assets", sqlite=True)
            add("recovery_assets/qa.jsonl", qa, "retests_and_assets")
        if archival and not any(
            arc.startswith("runtime/retests/requests/") and arc.endswith("/report_store.db")
            for arc in sources
        ):
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: archived retest report store")

        files: dict[str, dict[str, Any]] = {}
        databases: dict[str, str] = {}
        for arc in sorted(sources):
            source = sources[arc]
            target = stage / arc
            target.parent.mkdir(parents=True, exist_ok=True)
            if arc in sqlite_names:
                _sqlite_backup(source, target)
                _sqlite_integrity(target)
                databases[arc] = "ok"
            else:
                shutil.copy2(source, target)
            files[arc] = {"sha256": sha256_file(target), "size": target.stat().st_size}
        if "runtime/" + str(operations.relative_to(runtime)).replace("\\", "/") in files:
            operation_rows = _validate_operation_database(stage / "runtime" / str(operations.relative_to(runtime)))
        else:
            operation_rows = 0
        directories = [
            arc for arc in ("runtime/" + str(evidence_dir.relative_to(runtime)).replace("\\", "/"),
                            "runtime/retests", "runtime/recovery_assets")
            if (stage / arc).is_dir() or arc == "runtime/" + str(evidence_dir.relative_to(runtime)).replace("\\", "/")
        ]
        for arc in directories:
            (stage / arc).mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema": BACKUP_SCHEMA,
            "created_at": utcnow(),
            "original_runtime": str(runtime.resolve()),
            "files": files,
            "directories": sorted(set(directories)),
            "required_components": {name: sorted(values) for name, values in components.items() if values},
            "consistency": {
                "gate": "cross-process runtime mutation mutex",
                "quiescent": True,
                "database_integrity": databases,
                "operation_rows_validated": operation_rows,
                "recovery_archive_present": archival,
                "note": "SQLite backups and file copies share one writer-quiescent recovery point.",
            },
            "omitted_shareable_note": "Production backup contains runtime credentials/token; do not share. Share only this redacted manifest and external digests.",
        }
        _write_json(stage / "backup_manifest.json", manifest)
        temp_zip = output.with_name(f".{output.name}.tmp-{secrets.token_hex(4)}")
        try:
            with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for path in sorted(stage.rglob("*")):
                    if path.is_file():
                        archive.write(path, path.relative_to(stage).as_posix())
            os.replace(temp_zip, output)
        finally:
            temp_zip.unlink(missing_ok=True)
        digest = sha256_file(output)
        output.with_name(output.name + ".sha256").write_text(digest + "  " + output.name + "\n", encoding="utf-8")
        print(json.dumps({"status": "BACKED_UP", "output": str(output), "sha256": digest,
                          "files": len(files), "schema": BACKUP_SCHEMA,
                          "required_components": manifest["required_components"],
                          "consistency": manifest["consistency"],
                          "manifest": manifest}, ensure_ascii=False, indent=2))
        return 0
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def cmd_backup(runtime: Path, output: Path, wait_seconds: float = 60.0) -> int:
    _load_config(runtime)
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        print(json.dumps({"status": "BACKUP_FAILED", "error": "output already exists; refusing to overwrite an earlier backup"}))
        return 2
    sys.path.insert(0, str(AGENT / "src"))
    from openkb_eval.evolve.runtime_gate import RuntimeGateTimeout, mutation_gate
    try:
        with mutation_gate(runtime, timeout=wait_seconds):
            return _backup_locked(runtime, _load_config(runtime), output)
    except RuntimeGateTimeout:
        print(json.dumps({
            "status": "BACKUP_BUSY", "output": str(output), "retry_after_s": 2,
            "error": "另一个写入或备份正占用运行环境；未生成备份文件，请稍后重试",
        }, ensure_ascii=False))
        return 75
    except Exception as exc:
        print(json.dumps({"status": "BACKUP_FAILED", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


def _rewrite_json_paths(value: Any, old: str, new: str) -> Any:
    if isinstance(value, dict):
        return {key: _rewrite_json_paths(item, old, new) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite_json_paths(item, old, new) for item in value]
    if isinstance(value, str):
        for old_form, new_form in (
            (old, new), (old.replace("\\", "/"), new.replace("\\", "/")),
        ):
            if value == old_form:
                return new_form
            for separator in ("\\", "/"):
                prefix = old_form + separator
                if value.startswith(prefix):
                    return new_form + value[len(old_form):]
        return value
    return value


def _replace_runtime_prefix(text: str, old: str, new: str) -> str:
    for old_form, new_form in ((old, new), (old.replace("\\", "/"), new.replace("\\", "/"))):
        if text == old_form:
            return new_form
        for separator in ("\\", "/"):
            if text.startswith(old_form + separator):
                return new_form + text[len(old_form):]
        text = text.replace(old_form + "\\", new_form + "\\").replace(old_form + "/", new_form + "/")
    return text


def cmd_restore(backup: Path, target: Path) -> int:
    backup = backup.resolve()
    target = target.resolve()
    if target.exists() and any(target.iterdir()):
        print(json.dumps({"status": "ERROR", "error": "restore target must be absent or empty"}))
        return 2
    stage = target.parent / f".{target.name}.restore-{secrets.token_hex(4)}"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    try:
        if not backup.is_file():
            raise ValueError("backup archive not found")
        sidecar = backup.with_name(backup.name + ".sha256")
        if sidecar.is_file():
            expected_zip = sidecar.read_text(encoding="utf-8").split()[0].strip().lower()
            if sha256_file(backup) != expected_zip:
                raise ValueError("BACKUP_ARCHIVE_DIGEST_MISMATCH: archive differs from its .sha256 receipt")
        members: set[str] = set()
        with zipfile.ZipFile(backup) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos if not info.is_dir()]
            if len(names) != len(set(names)):
                raise ValueError("duplicate ZIP members")
            for info in archive.infolist():
                name = info.filename
                if info.is_dir():
                    continue
                if (
                    name.startswith("/") or ".." in name.split("/") or "\\" in name or ":" in name
                    or name != name.lstrip("./") or (info.flag_bits & 0x1)
                    or ((info.external_attr >> 16) & 0o170000) == 0o120000
                    or (name != "backup_manifest.json" and not name.startswith("runtime/"))
                ):
                    raise ValueError(f"unsafe backup entry: {name}")
                dest = stage / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as src, dest.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                members.add(name)
        manifest = _read_json(stage / "backup_manifest.json")
        if manifest.get("schema") == "evalagent-release-backup/v1":
            raise ValueError(
                "LEGACY_BACKUP_INCOMPLETE: v1 omitted executor operations ledger and controlled evidence; "
                "only a new consistent v2 backup can be enabled"
            )
        if manifest.get("schema") != BACKUP_SCHEMA:
            raise ValueError("unsupported backup manifest schema")
        files = manifest.get("files")
        if not isinstance(files, dict) or not files:
            raise ValueError("backup manifest has no file inventory")
        expected_members = set(files) | {"backup_manifest.json"}
        if members != expected_members:
            raise ValueError(
                "BACKUP_MEMBER_SET_MISMATCH: missing=" + ",".join(sorted(expected_members - members))
                + " extra=" + ",".join(sorted(members - expected_members))
            )
        for relative, metadata in files.items():
            path = stage / relative
            if (
                not isinstance(metadata, dict) or not path.is_file()
                or sha256_file(path) != metadata.get("sha256")
                or path.stat().st_size != metadata.get("size")
            ):
                raise ValueError(f"backup digest mismatch: {relative}")
        for relative in manifest.get("required_components", {}):
            pass
        for component, required in manifest.get("required_components", {}).items():
            if not isinstance(required, list) or any(arc not in files for arc in required):
                raise ValueError(f"BACKUP_REQUIRED_COMPONENT_MISSING: {component}")
        for relative in manifest.get("directories", []):
            if not isinstance(relative, str) or not relative.startswith("runtime/") or ".." in relative.split("/") or "\\" in relative:
                raise ValueError(f"unsafe backup directory: {relative}")
            (stage / relative).mkdir(parents=True, exist_ok=True)
        old = str(manifest["original_runtime"])
        # Backup entries keep the top-level ``runtime/`` directory.  Path
        # rewrites must therefore point at the restored runtime child.
        final_runtime = target / "runtime"
        new = str(final_runtime)
        for relative in ("runtime/config.json", "runtime/retest.json"):
            path = stage / relative
            if not path.is_file():
                raise ValueError(f"BACKUP_REQUIRED_COMPONENT_MISSING: {relative}")
            _write_json(path, _rewrite_json_paths(_read_json(path), old, new))
        for relative in ("runtime/adapter.yaml", "runtime/probe/config.yaml"):
            path = stage / relative
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                path.write_text(_replace_runtime_prefix(text, old, new), encoding="utf-8")
        staged_runtime = stage / "runtime"
        restored_db_name = str(_read_json(staged_runtime / "config.json")["db"])
        formal = staged_runtime / restored_db_name
        if not formal.is_file():
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: formal database")
        evidence_directory = "runtime/" + restored_db_name + ".evidence"
        if evidence_directory not in manifest.get("directories", []):
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: controlled evidence directory")
        (stage / evidence_directory).mkdir(parents=True, exist_ok=True)
        _sqlite_integrity(formal)
        operations_files = [
            stage / arc for arc in files
            if arc.startswith("runtime/") and arc.endswith(".operations.sqlite3")
        ]
        if _formal_requires_operations(formal) and not operations_files:
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: applied state without operations ledger")
        for path in (stage / arc for arc in files if arc.lower().endswith((".sqlite", ".sqlite3", ".db"))):
            _sqlite_integrity(path)
        operation_rows = sum(_validate_operation_database(path) for path in operations_files)
        if _formal_has_recovery_archive(formal):
            if not (staged_runtime / "retests" / "retest_ledger.sqlite3").is_file():
                raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: recovery archive without retest ledger")
            if not any(arc.endswith("/report_store.db") for arc in files):
                raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: recovery archive without retest report store")
        # Validate controlled evidence BEFORE path relocation and before enabling.
        evidence_records = _evidence_refs(formal)
        old_runtime_root = Path(old).resolve()
        for table, ref, expected in evidence_records:
            resolved_ref = Path(ref).resolve()
            if not resolved_ref.is_relative_to(old_runtime_root):
                raise ValueError(f"BACKUP_EVIDENCE_OUTSIDE_RUNTIME: {table} {resolved_ref.name}")
            payload = staged_runtime / resolved_ref.relative_to(old_runtime_root)
            if not payload.is_file():
                raise ValueError(f"BACKUP_EVIDENCE_MISSING: {table} {payload.name}")
            if expected and sha256_file(payload) != expected:
                raise ValueError(f"BACKUP_EVIDENCE_DIGEST_MISMATCH: {table} {payload.name}")
        # Rebase the retest provider to the freshly installed release and its
        # self-contained recovery assets; no original runtime/release path is
        # allowed to remain necessary for retest lookup or execution.
        retest_path = staged_runtime / "retest.json"
        retest_cfg = _read_json(retest_path)
        assets = staged_runtime / "recovery_assets"
        if retest_cfg.get("kind") == "report_store_runner":
            baseline_asset = assets / "baseline_report_store.db"
            qa_asset = assets / "qa.jsonl"
            if not baseline_asset.is_file() or not qa_asset.is_file():
                raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: self-contained retest baseline/QA assets")
            _sqlite_integrity(baseline_asset)
            retest_cfg["baseline_store"] = str(final_runtime / "recovery_assets" / "baseline_report_store.db")
            retest_cfg["qa_path"] = str(final_runtime / "recovery_assets" / "qa.jsonl")
            retest_cfg["dependency_root"] = str(DEPS.resolve())
            retest_cfg["runner_script"] = str((DEPS / "scripts" / "metrics_run_adapter.py").resolve())
            retest_cfg["adapter_config"] = str(final_runtime / "adapter.yaml")
            retest_cfg["retests_dir"] = str(final_runtime / "retests")
            if "python_executable" in retest_cfg:
                retest_cfg["python_executable"] = sys.executable
            version = retest_cfg.get("current_version")
            if isinstance(version, dict) and version.get("kind") == "judge_calibration":
                version["path"] = str(final_runtime / "calibration.json")
        _write_json(retest_path, retest_cfg)
        # SQLite stores absolute controlled evidence refs.  Only the path
        # index is relocated; payload bytes and payload_digest are untouched.
        with closing(sqlite3.connect(formal)) as conn:
            tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("evidence", "handoff_evidence"):
                if table not in tables:
                    continue
                columns = {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}
                if "payload_ref" not in columns:
                    continue
                rowid_column = next(
                    (str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")') if row[5]),
                    "rowid",
                )
                for rowid, ref in conn.execute(
                    f'SELECT {rowid_column}, payload_ref FROM "{table}" WHERE payload_ref IS NOT NULL'
                ).fetchall():
                    rewritten = _replace_runtime_prefix(str(ref), old, new)
                    if rewritten == str(ref):
                        raise ValueError(f"BACKUP_EVIDENCE_PATH_UNBOUND: {table} {Path(str(ref)).name}")
                    conn.execute(
                        f'UPDATE "{table}" SET payload_ref = ? WHERE {rowid_column} = ?', (rewritten, rowid),
                    )
            conn.commit()
        for table, ref, expected in _evidence_refs(formal):
            payload = Path(ref).resolve()
            if not payload.is_relative_to(new) or not Path(
                staged_runtime / payload.relative_to(new)
            ).is_file():
                raise ValueError(f"BACKUP_EVIDENCE_REBASE_FAILED: {table} {payload.name}")
            if expected and sha256_file(staged_runtime / payload.relative_to(new)) != expected:
                raise ValueError(f"BACKUP_EVIDENCE_DIGEST_MISMATCH: {table} {payload.name}")
        ledger = staged_runtime / "retests" / "retest_ledger.sqlite3"
        if ledger.is_file():
            with closing(sqlite3.connect(ledger)) as conn:
                rows = conn.execute("SELECT request_id, out_dir FROM retest_requests").fetchall()
                for request_id, out_dir in rows:
                    rewritten = _replace_runtime_prefix(str(out_dir), old, new)
                    if not Path(rewritten).is_relative_to(final_runtime / "retests"):
                        raise ValueError(f"RETEST_OUT_DIR_OUTSIDE_RUNTIME: {request_id}")
                    conn.execute("UPDATE retest_requests SET out_dir=? WHERE request_id=?", (rewritten, request_id))
                conn.commit()
        receipt = {
            "schema": "evalagent-release-restore-receipt/v1", "status": "RESTORED",
            "restored_at": utcnow(), "source_backup_sha256": sha256_file(backup),
            "backup_created_at": manifest.get("created_at"), "files_verified": len(files),
            "operation_rows_validated": operation_rows,
            "controlled_evidence_payloads_verified": len(evidence_records),
            "original_runtime": old, "restored_runtime": new,
            "release_root_used_for_code": str(ROOT),
        }
        _write_json(stage / "restore_receipt.json", receipt)
        if target.exists():
            target.rmdir()
        # Windows scanners/indexers can briefly hold a freshly written SQLite
        # report store immediately after its final close.  Directory rename is
        # retried on that transient sharing error; target is enabled only once
        # the atomic rename actually succeeds.
        rename_error = None
        for attempt in range(40):
            try:
                os.replace(stage, target)
                rename_error = None
                break
            except PermissionError as exc:
                rename_error = exc
                time.sleep(0.1)
        if rename_error is not None:
            raise rename_error
        print(json.dumps({
            "status": "RESTORED", "target": str(target), "source_backup": str(backup),
            "files": len(files), "runtime_config": str(target / "runtime" / "config.json"),
            "receipt": receipt,
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        print(json.dumps({"status": "RESTORE_FAILED", "error": f"{type(exc).__name__}: {exc}"}))
        return 1


def cmd_repair_snapshot(
    runtime: Path, *, proposal_ref: str, request_id: str, snapshot_file: Path,
    operator: str, reason: str, wait_seconds: float = 10.0,
) -> int:
    """Controlled disposition of a corrupt/lost executor snapshot, with audit.

    Only a trusted original snapshot whose canonical digest equals the
    APPLIED operation's persisted before_version is accepted.  This function
    never clears PENDING, never creates a receipt and never writes the target;
    the normal authorized revoke path must still perform and verify rollback.
    """
    if not operator.strip() or not reason.strip() or len(reason) > 1000:
        print(json.dumps({"status": "SNAPSHOT_REPAIR_REJECTED", "error": "operator and reason are required"}))
        return 2
    try:
        sys.path.insert(0, str(AGENT / "src"))
        from openkb_eval.evolve.runtime_gate import RuntimeGateTimeout, mutation_gate
        from openkb_eval.judge.calibration import calibration_from_dict, calibration_to_dict
        config = _load_config(runtime)
        with mutation_gate(runtime, timeout=wait_seconds):
            calibration_path = runtime / config.get("calibration", "calibration.json")
            operations_path = Path(str(calibration_path) + ".operations.sqlite3")
            formal_path = runtime / str(config["db"])
            if not operations_path.is_file() or not formal_path.is_file():
                raise ValueError("SNAPSHOT_REPAIR_TARGET_MISSING: operations or formal database")
            raw_snapshot = json.loads(snapshot_file.read_text(encoding="utf-8-sig"))
            if not isinstance(raw_snapshot, dict):
                raise ValueError("SNAPSHOT_UNTRUSTED: trusted original must be a calibration JSON object")
            state = calibration_to_dict(calibration_from_dict(raw_snapshot))
            supplied_digest = _canonical_digest(state)
            with closing(sqlite3.connect(operations_path)) as db:
                db.row_factory = sqlite3.Row
                row = db.execute(
                    "SELECT binding,before_version,after_version,restore_json,receipt FROM operation "
                    "WHERE kind='apply' AND proposal=? AND request=?",
                    (proposal_ref, request_id),
                ).fetchone()
                if row is None or not row["receipt"]:
                    raise ValueError("SNAPSHOT_REPAIR_TARGET_MISSING: no APPLIED apply operation for this request")
                receipt = json.loads(row["receipt"])
                if (
                    not isinstance(receipt, dict) or receipt.get("status") != "APPLIED"
                    or receipt.get("proposal_ref") != proposal_ref
                    or receipt.get("request_id") != request_id
                    or receipt.get("before_version") != row["before_version"]
                    or receipt.get("after_version") != row["after_version"]
                ):
                    raise ValueError("SNAPSHOT_REPAIR_RECEIPT_INVALID: persisted receipt binding is not trustworthy")
                if supplied_digest != row["before_version"]:
                    raise ValueError(
                        "SNAPSHOT_UNTRUSTED: supplied original digest does not match the APPLIED operation baseline"
                    )
                current_state = calibration_to_dict(
                    calibration_from_dict(_read_json(calibration_path))
                )
                if _canonical_digest(current_state) != row["after_version"]:
                    raise ValueError("SNAPSHOT_REPAIR_TARGET_DRIFT: target is not at the recorded APPLIED version")
                try:
                    existing = json.loads(row["restore_json"])
                    valid_existing = isinstance(existing, dict) and _canonical_digest(existing) == row["before_version"]
                except (TypeError, ValueError):
                    existing, valid_existing = None, False
                if valid_existing:
                    print(json.dumps({
                        "status": "SNAPSHOT_ALREADY_VALID", "proposal_ref": proposal_ref,
                        "request_id": request_id, "baseline_digest": row["before_version"],
                    }, ensure_ascii=False))
                    return 0
                previous_sha = hashlib.sha256(str(row["restore_json"] or "").encode("utf-8")).hexdigest()
                canonical = json.dumps(
                    state, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"),
                )
                db.execute(
                    "UPDATE operation SET restore_json=? WHERE kind='apply' AND proposal=? AND request=?",
                    (canonical, proposal_ref, request_id),
                )
                db.commit()
            audit_path = runtime / "recovery_manual_actions.json"
            actions = _read_json(audit_path) if audit_path.is_file() else []
            entry = {
                "action": "restore_trusted_snapshot", "at": utcnow(), "operator": operator.strip(),
                "reason": reason.strip(), "proposal_ref": proposal_ref, "request_id": request_id,
                "baseline_digest": row["before_version"], "supplied_snapshot_sha256": sha256_file(snapshot_file),
                "previous_corrupt_value_sha256": previous_sha,
                "target_written": False, "receipt_created": False,
                "next_step": "通过授权撤销接口重新执行；快照修复本身不宣告撤销成功",
            }
            actions.append(entry)
            _write_json(audit_path, actions)
            print(json.dumps({"status": "SNAPSHOT_REPAIRED", **entry}, ensure_ascii=False, indent=2))
            return 0
    except RuntimeGateTimeout:
        print(json.dumps({"status": "SNAPSHOT_REPAIR_BUSY", "error": "runtime gate busy; stop accepting writes and retry"}))
        return 75
    except Exception as exc:
        print(json.dumps({"status": "SNAPSHOT_REPAIR_REJECTED", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 2


def cmd_init_accounts(runtime: Path, force: bool) -> int:
    path = runtime / "accounts.json"
    if path.exists() and not force:
        print("accounts.json already exists; use -Force to replace")
        return 2
    accounts = [
        {"username": "QA1", "password": secrets.token_urlsafe(24), "role": "quality", "approver": True},
        {"username": "Ops1", "password": secrets.token_urlsafe(24), "role": "ops", "approver": True},
    ]
    _write_json(path, accounts)
    print(f"initialized {path} with two server-side accounts; credentials are not printed")
    return 0


def cmd_doctor(root: Path, runtime: Path | None) -> int:
    sys.path.insert(0, str(AGENT / "src"))
    import fastapi
    import httpx
    import jsonschema
    import pydantic
    import openkb_eval
    import uvicorn
    import yaml

    agent_modules = {
        "openkb_eval": str(Path(openkb_eval.__file__).resolve()),
        "fastapi": str(Path(fastapi.__file__).resolve()),
        "uvicorn": str(Path(uvicorn.__file__).resolve()),
        "httpx": str(Path(httpx.__file__).resolve()),
        "pydantic": str(Path(pydantic.__file__).resolve()),
        "yaml": str(Path(yaml.__file__).resolve()),
        "jsonschema": str(Path(jsonschema.__file__).resolve()),
    }
    probe_runtime = runtime / "probe" if runtime is not None and (runtime / "probe").is_dir() else SERVICES
    probe_env = _clean_env(); probe_env["PYTHONPATH"] = str(probe_runtime)
    probe = subprocess.run(
        [sys.executable, "-B", "-c", "import openkb,openkb.service; print(openkb.__file__)"],
        cwd=probe_runtime, env=probe_env, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    dep_env = _clean_env(); dep_env["PYTHONPATH"] = str(DEPS / "src")
    dep = subprocess.run(
        [sys.executable, "-B", "-c", "import openkb_eval; print(openkb_eval.__file__)"],
        cwd=DEPS, env=dep_env, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    result = {
        "python": sys.executable, "python_version": sys.version.split()[0],
        "release_root": str(root), "runtime": str(runtime) if runtime else None,
        "agent_modules": agent_modules,
        "probe_module": probe.stdout.strip() if probe.returncode == 0 else None,
        "metrics_dependency_module": dep.stdout.strip() if dep.returncode == 0 else None,
        "metrics_runner": str(DEPS / "scripts" / "metrics_run_adapter.py"),
        "sys_path_head": sys.path[:6],
        "clean_imports_ok": probe.returncode == 0 and dep.returncode == 0,
        "all_modules_under_release_or_venv": all(
            Path(path).resolve().is_relative_to(root.resolve())
            or Path(path).resolve().is_relative_to(Path(sys.executable).resolve().parent.parent)
            for path in [*agent_modules.values(), probe.stdout.strip(), dep.stdout.strip()]
            if path
        ),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["clean_imports_ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EvalAgent W5 release controller")
    parser.add_argument("--root", type=Path, default=ROOT)
    sub = parser.add_subparsers(dest="command", required=True)
    p_init = sub.add_parser("init")
    p_init.add_argument("--runtime", type=Path, default=None)
    p_init.add_argument("--probe-port", type=int, default=None)
    p_init.add_argument("--formal-port", type=int, default=None)
    p_init.add_argument("--fresh", action="store_true")
    p_init.add_argument("--acceptance-mode", choices=("formal", "isolated"), default="formal",
                        help="formal (default) initializes an empty business DB; isolated explicitly creates the W5 acceptance fixture")
    p_start = sub.add_parser("start")
    p_start.add_argument("--runtime", type=Path, default=None)
    p_stop = sub.add_parser("stop")
    p_stop.add_argument("--runtime", type=Path, default=None)
    p_stop.add_argument("--force", action="store_true")
    p_health = sub.add_parser("health")
    p_health.add_argument("--runtime", type=Path, default=None)
    p_backup = sub.add_parser("backup")
    p_backup.add_argument("--runtime", type=Path, default=None)
    p_backup.add_argument("--output", type=Path, required=True)
    p_backup.add_argument("--wait-seconds", type=float, default=60.0,
                          help="fail with BACKUP_BUSY if another writer holds the runtime gate this long")
    p_restore = sub.add_parser("restore")
    p_restore.add_argument("--backup", type=Path, required=True)
    p_restore.add_argument("--target", type=Path, required=True)
    p_repair = sub.add_parser("repair-snapshot")
    p_repair.add_argument("--runtime", type=Path, default=None)
    p_repair.add_argument("--proposal-ref", required=True)
    p_repair.add_argument("--request-id", required=True)
    p_repair.add_argument("--snapshot-file", type=Path, required=True)
    p_repair.add_argument("--operator", required=True)
    p_repair.add_argument("--reason", required=True)
    p_repair.add_argument("--wait-seconds", type=float, default=10.0)
    p_acc = sub.add_parser("init-accounts")
    p_acc.add_argument("--runtime", type=Path, default=None)
    p_acc.add_argument("--force", action="store_true")
    p_doc = sub.add_parser("doctor")
    p_doc.add_argument("--runtime", type=Path, default=None)
    # Wrappers pass --root after the subcommand; accept both placements.
    for child in (p_init, p_start, p_stop, p_health, p_backup, p_restore, p_repair, p_acc, p_doc):
        child.add_argument("--root", type=Path, default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    runtime = getattr(args, "runtime", None)
    runtime_path = _runtime_path(root, runtime) if args.command != "restore" else None
    if args.command == "init":
        return cmd_init(
            root, runtime_path, args.probe_port, args.formal_port, args.fresh,
            args.acceptance_mode,
        )
    if args.command == "start":
        return cmd_start(root, runtime_path)
    if args.command == "stop":
        return cmd_stop(runtime_path, args.force)
    if args.command == "health":
        return cmd_health(runtime_path)
    if args.command == "backup":
        return cmd_backup(runtime_path, args.output, args.wait_seconds)
    if args.command == "restore":
        return cmd_restore(args.backup, args.target)
    if args.command == "repair-snapshot":
        return cmd_repair_snapshot(
            runtime_path, proposal_ref=args.proposal_ref, request_id=args.request_id,
            snapshot_file=args.snapshot_file.resolve(), operator=args.operator,
            reason=args.reason, wait_seconds=args.wait_seconds,
        )
    if args.command == "init-accounts":
        return cmd_init_accounts(runtime_path, args.force)
    if args.command == "doctor":
        return cmd_doctor(root, runtime_path)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
