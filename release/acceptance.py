"""W5 clean-release acceptance driver (standard library + packaged runtime)."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT_DEFAULT = Path(__file__).resolve().parents[1]
TARGET = "s4_candidates"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def extract_json(text: str) -> Any:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object in command output")
    return json.loads(text[start:end + 1])


def clean_env() -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() in {
            "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "WINDIR",
            "LOCALAPPDATA", "USERPROFILE", "APPDATA", "COMSPEC",
        }
    }
    env["PYTHONUTF8"] = "1"
    return env


def http(method: str, url: str, *, token: str | None = None, body: Any = None,
         timeout: float = 30):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(
        url, method=method, headers=headers,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw) if raw else {}
        except Exception:
            return exc.code, {"raw": raw.decode("utf-8", "replace")[:1000]}


def _calibration_version(root: Path, calibration: Path) -> str:
    agent_src = str(root / "agent" / "src")
    if agent_src not in sys.path:
        sys.path.insert(0, agent_src)
    from openkb_eval.evolve.judge_calibration_executor import JudgeCalibrationExecutor
    return JudgeCalibrationExecutor(calibration, target_id=TARGET).current_version()


def _table_count(conn: sqlite3.Connection, table: str) -> int:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,),
    ).fetchone()
    return int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]) if exists else 0


def _archive_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rollback_recovery_archive'",
    ).fetchone():
        return []
    rows = []
    for row in conn.execute(
        "SELECT archive_ref, proposal_ref, cycle_id, rollback_ref, source_run_id, task_id, "
        "batch_json, verdict, archived_at FROM rollback_recovery_archive ORDER BY archived_at",
    ):
        item = dict(zip(
            ("archive_ref", "proposal_ref", "cycle_id", "rollback_ref", "source_run_id",
             "task_id", "batch_json", "verdict", "archived_at"), row,
        ))
        item["batch"] = json.loads(item.pop("batch_json"))
        item["kind"] = "rollback_recovery_not_gain"
        rows.append(item)
    return rows


def _ledger(runtime: Path) -> list[dict[str, Any]]:
    path = runtime / "retests" / "retest_ledger.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(
            "SELECT request_id,status,task_id,out_dir,run_id,batch_id,error,updated_at "
            "FROM retest_requests ORDER BY created_at",
        )]


def snapshot(root: Path, runtime: Path) -> dict[str, Any]:
    config = read_json(runtime / "config.json")
    calibration = read_json(runtime / config["calibration"])
    version = _calibration_version(root, runtime / config["calibration"])
    with closing(sqlite3.connect((runtime / config["db"]).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        events = []
        for row in conn.execute(
            "SELECT e.event_type,e.actor,e.occurred_at,e.prior_status,e.resulting_status,d.detail_json "
            "FROM proposal_lifecycle_event e LEFT JOIN handoff_proposal_event_detail d ON d.event_id=e.id "
            "ORDER BY e.id",
        ):
            item = dict(row)
            item["detail"] = json.loads(item.pop("detail_json")) if item.get("detail_json") else None
            events.append(item)
        approvals = []
        approval_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='change_approval'",
        ).fetchone()
        if approval_exists:
            for row in conn.execute("SELECT * FROM change_approval ORDER BY id"):
                approvals.append({key: row[key] for key in row.keys() if key in {
                    "approver", "approval_role", "approver_title", "decision", "note", "decided_at",
                }})
        implementation = []
        rollback = []
        verification = []
        for event in events:
            detail = event.get("detail") or {}
            if event["event_type"] == "IMPLEMENTATION":
                implementation.append({
                    "resulting_status": event["resulting_status"],
                    "occurred_at": event["occurred_at"],
                    "status": detail.get("status"),
                    "request_id": detail.get("request_id"),
                    "receipt": detail.get("receipt"),
                    "detail": detail if detail.get("receipt") is None else None,
                })
            if event["event_type"] == "ROLLBACK":
                rollback.append({
                    "occurred_at": event["occurred_at"],
                    "rollback_status": detail.get("rollback_status"),
                    "request_id": detail.get("request_id"),
                    "receipt": detail.get("receipt"),
                    "phase": detail.get("phase"),
                })
            if event["event_type"] == "VERIFICATION":
                verification.append({
                    "occurred_at": event["occurred_at"], "phase": detail.get("phase"),
                    "cycle_id": detail.get("cycle_id"), "request_id": detail.get("request_id"),
                    "issues": detail.get("issues"), "batch": detail.get("batch"),
                    "rollback_ref": detail.get("rollback_ref"),
                })
        archive = _archive_rows(conn)
        counts = {
            "approval_events": sum(event["event_type"] == "APPROVAL" for event in events),
            "change_approval_rows": len(approvals),
            "implementation_events": len(implementation),
            "implementation_applied": sum(
                event["resulting_status"] == "APPLIED" for event in implementation
            ),
            "rollback_events": len(rollback),
            "rollback_succeeded": sum(
                event["rollback_status"] == "SUCCEEDED" for event in rollback
            ),
            "verification_plans": sum(event["phase"] == "PLAN" for event in verification),
            "verification_rollback_requests": sum(
                bool(event["phase"] == "REQUEST" and event.get("rollback_ref")) for event in verification
            ),
            "verification_observations": sum(event["phase"] == "OBSERVATION" for event in verification),
            "rollback_recovery_archive": len(archive),
            "evolution_archive": _table_count(conn, "evolution_archive"),
            "handoff_proposal_draft": _table_count(conn, "handoff_proposal_draft"),
            "change_request": _table_count(conn, "change_request"),
        }
        change = conn.execute(
            "SELECT chg_code,status,required_approvals,current_approvals,rollback_status,created_at "
            "FROM change_request LIMIT 1",
        ).fetchone()
        change_row = dict(change) if change else None
    ledger = _ledger(runtime)
    run_files: list[dict[str, Any]] = []
    for row in ledger:
        out_dir = Path(row["out_dir"])
        if out_dir.is_dir():
            for path in sorted((out_dir / "runs").glob("RUN-*.json")):
                doc = read_json(path)
                run_files.append({
                    "request_id": row["request_id"], "path": str(path),
                    "sha256": sha256_file(path), "run_id": doc.get("run_id"),
                    "run_document": doc,
                })
    return {
        "captured_at": utcnow(), "proposal_ref": config["proposal_ref"],
        "target_judge_version": calibration.get("judge_version"),
        "target_prompt_version": calibration.get("prompt_version"),
        "target_version_digest": version,
        "change": change_row, "approvals": approvals, "implementation": implementation,
        "rollback": rollback, "verification": verification, "archive": archive,
        "ledger": ledger, "run_files": run_files, "counts": counts,
    }


class Acceptance:
    def __init__(
        self, root: Path, output: Path, release_zip: Path | None,
        acceptance_mode: str = "isolated",
    ) -> None:
        self.root = root.resolve()
        self.output = output.resolve()
        self.logs = self.output / "logs"
        self.raw = self.output / "raw"
        self.release_zip = release_zip.resolve() if release_zip else None
        self.acceptance_mode = acceptance_mode
        self.venv_python = self.root / ".venv" / "Scripts" / "python.exe"
        self.python = self.venv_python if self.venv_python.is_file() else Path(sys.executable)
        self.commands: list[dict[str, Any]] = []
        self.http_calls: list[dict[str, Any]] = []
        self.restored_runtime: Path | None = None
        self.started_at = utcnow()

    def command(self, step: str, args: list[str], *, script: str | None = None,
                timeout: float = 60, allow_failure: bool = False) -> tuple[int, str, str]:
        stdout_path = self.logs / f"{step}.out.log"
        stderr_path = self.logs / f"{step}.err.log"
        started = utcnow()
        completed = subprocess.run(
            args, cwd=self.root, env=clean_env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
        finished = utcnow()
        sentinel = json.dumps({"step": step, "exit_code": completed.returncode}, ensure_ascii=False)
        stdout_path.write_text(completed.stdout + f"\n[COMMAND_EXIT] {sentinel}\n", encoding="utf-8")
        stderr_path.write_text(completed.stderr, encoding="utf-8")
        entry = {
            "step": step, "script": script, "args": args[1:], "shell": Path(args[0]).name,
            "exit_code": completed.returncode, "started_at": started, "finished_at": finished,
            "stdout": str(stdout_path.relative_to(self.output)).replace("\\", "/"),
            "stderr": str(stderr_path.relative_to(self.output)).replace("\\", "/"),
        }
        self.commands.append(entry)
        if completed.returncode != 0 and not allow_failure:
            raise RuntimeError(
                f"command failed at {step}: exit={completed.returncode} stderr={completed.stderr[-800:]} "
                f"stdout={completed.stdout[-800:]}",
            )
        return completed.returncode, completed.stdout, completed.stderr

    def wrapper(self, step: str, script: str, *extra: str, timeout: float = 60,
                allow_failure: bool = False) -> tuple[int, str, str]:
        shell = shutil.which("powershell.exe") or shutil.which("pwsh")
        if not shell:
            raise RuntimeError("PowerShell is required for release wrappers")
        args = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self.root / script), *extra]
        return self.command(step, args, script=script, timeout=timeout, allow_failure=allow_failure)

    def call(self, step: str, method: str, url: str, *, token: str | None = None, body: Any = None,
             timeout: float = 30) -> tuple[int, Any]:
        status, value = http(method, url, token=token, body=body, timeout=timeout)
        self.http_calls.append({
            "step": step, "method": method, "url": url, "status": status, "at": utcnow(),
        })
        write_json(self.raw / f"http_{step}.json", {"step": step, "status": status, "response": value})
        return status, value

    def login(self, base: str, username: str, password: str) -> str:
        status, data = http(
            "POST", base + "/api/v1/auth/login", body={"username": username, "password": password},
        )
        self.http_calls.append({
            "step": "login_" + username, "method": "POST", "url": base + "/api/v1/auth/login",
            "status": status, "at": utcnow(), "username": username,
        })
        write_json(self.raw / f"http_login_{username}.json", {
            "step": "login_" + username, "status": status,
            "response": {"code": data.get("code"), "data": {
                "username": (data.get("data") or {}).get("username"),
                "role": (data.get("data") or {}).get("role"),
                "token_issued": bool((data.get("data") or {}).get("token")),
            }},
        })
        if status != 200 or data.get("code") != 0:
            raise RuntimeError(f"login failed for {username}: HTTP {status}")
        return data["data"]["token"]

    def run(self) -> int:
        if self.output.exists() and any(self.output.iterdir()):
            raise RuntimeError(f"output directory must be absent or empty: {self.output}")
        self.output.mkdir(parents=True, exist_ok=True)
        self.logs.mkdir()
        self.raw.mkdir()
        runtime = self.root / "runtime"
        evidence_path = self.output / "evidence.json"
        try:
            # 1. Clean module provenance.
            _, doctor_out, _ = self.command(
                "doctor", [str(self.python), "-B", str(self.root / "release" / "control.py"),
                           "doctor", "--root", str(self.root)],
                script="release/control.py",
            )
            doctor = extract_json(doctor_out)
            if not doctor.get("clean_imports_ok") or not doctor.get("all_modules_under_release_or_venv"):
                raise RuntimeError("module provenance is not confined to release root/venv")
            write_json(self.raw / "doctor.json", doctor)
            # 2. Install was run by caller; initialize and start.
            if self.acceptance_mode != "isolated":
                raise RuntimeError("this acceptance driver only supports explicit isolated fixture mode")
            _, init_out, _ = self.wrapper(
                "init_runtime", "init_runtime.ps1", "-Fresh",
                "-AcceptanceMode", self.acceptance_mode,
            )
            initialized = extract_json(init_out)
            config = read_json(runtime / "config.json")
            base = f"http://{config['host']}:{config['formal_port']}"
            probe = f"http://{config['host']}:{config['probe_port']}"
            assert initialized["status"] == "INITIALIZED" and initialized["proposal_ref"] == config["proposal_ref"]
            assert initialized["acceptance_mode"] == "isolated" and config["acceptance_mode"] == "isolated"
            _, start_out, _ = self.wrapper("start_initial", "start.ps1")
            assert extract_json(start_out)["status"] == "RUNNING"
            _, health_out, _ = self.wrapper("health_initial", "healthcheck.ps1")
            assert extract_json(health_out)["status"] == "HEALTHY"
            baseline_store = self.root / "data" / "s4_candidates" / "report_store.db"
            baseline_hash = sha256_file(baseline_store)
            baseline_meta = read_json(self.root / "data" / "s4_candidates" / "baseline_metadata.json")
            state_initial = snapshot(self.root, runtime)
            write_json(self.raw / "state_initial.json", state_initial)
            assert state_initial["change"]["status"] == "pending"
            assert state_initial["counts"]["rollback_recovery_archive"] == 0
            accounts = {item["username"]: item["password"] for item in read_json(runtime / "accounts.json")}
            qa = self.login(base, "QA1", accounts["QA1"])
            ops = self.login(base, "Ops1", accounts["Ops1"])
            ref = config["proposal_ref"]
            encoded = urllib.parse.quote(ref, safe="")
            status, listed = self.call("list_before", "GET", base + "/api/v1/change-requests", token=qa)
            assert status == 200 and len(listed["data"]["items"]) == 1
            assert listed["data"]["items"][0]["chg_id"] == ref
            status, first = self.call(
                "approve_first", "POST", f"{base}/api/v1/change-requests/{encoded}/approve",
                token=qa, body={"note": "W5 release acceptance QA first sign"},
            )
            assert status == 200 and first["data"]["status"] == "partially_approved", first
            assert first["data"]["current_approvals"] == 1
            state_first = snapshot(self.root, runtime)
            write_json(self.raw / "state_after_first_sign.json", state_first)
            assert state_first["change"]["status"] == "partially_approved"
            assert state_first["target_judge_version"] == "v1"
            assert state_first["counts"]["implementation_applied"] == 0
            status, second = self.call(
                "approve_second", "POST", f"{base}/api/v1/change-requests/{encoded}/approve",
                token=ops, body={"note": "W5 release acceptance Ops second sign"},
            )
            assert status == 200 and second["data"]["status"] == "APPLIED", second
            state_second = snapshot(self.root, runtime)
            write_json(self.raw / "state_after_second_sign.json", state_second)
            assert state_second["target_judge_version"] == "v2"
            assert state_second["target_version_digest"] != state_initial["target_version_digest"]
            assert state_second["counts"]["implementation_applied"] == 1
            applied_receipt = next(
                event["receipt"] for event in state_second["implementation"]
                if event["resulting_status"] == "APPLIED"
            )
            assert applied_receipt["before_version"] == state_initial["target_version_digest"]
            assert applied_receipt["after_version"] == state_second["target_version_digest"]
            # 3. Revoke through real HTTP -> real rollback -> automatic real retest -> archive.
            reason = "W5 release acceptance real rollback and automatic retest"
            started = time.time()
            status, revoked = self.call(
                "revoke", "POST", f"{base}/api/v1/change-requests/{encoded}/revoke",
                token=ops, body={"reason": reason}, timeout=240,
            )
            revoke_elapsed = round(time.time() - started, 2)
            assert status == 200 and revoked["code"] == 0, revoked
            assert revoked["data"]["status"] == "SUCCEEDED", revoked
            assert revoked["data"]["retest_state"] == "ARCHIVED", revoked
            state_revoked = snapshot(self.root, runtime)
            write_json(self.raw / "state_after_revoke.json", state_revoked)
            archive = state_revoked["archive"][0]
            assert archive["verdict"] == "recovery_verified"
            assert archive["source_run_id"] != baseline_meta["run_id"]
            assert archive["batch"]["batch_id"] != baseline_meta["batch_id"]
            assert state_revoked["target_judge_version"] == "v1"
            assert state_revoked["target_version_digest"] == state_initial["target_version_digest"]
            assert state_revoked["counts"]["rollback_succeeded"] == 1
            assert state_revoked["counts"]["rollback_recovery_archive"] == 1
            assert state_revoked["counts"]["evolution_archive"] == 0
            assert state_revoked["counts"]["approval_events"] == 2
            assert state_revoked["counts"]["change_approval_rows"] == 2
            assert state_revoked["counts"]["implementation_applied"] == 1
            assert state_revoked["counts"]["verification_rollback_requests"] == 1
            assert state_revoked["counts"]["verification_observations"] >= 1
            assert len(state_revoked["ledger"]) == 1 and state_revoked["ledger"][0]["status"] == "completed"
            assert len(state_revoked["run_files"]) == 1
            assert state_revoked["run_files"][0]["run_id"] == archive["source_run_id"]
            run_snapshot = state_revoked["run_files"][0]
            write_json(self.raw / "retest_run_document.json", run_snapshot["run_document"])
            baseline_values = {k: v["value"] for k, v in baseline_meta["metrics"].items()}
            observed = {m["metric_id"]: m["value"] for m in archive["batch"]["metrics"]}
            assert set(observed) == {"recall_in_domain", "ndcg"}
            for key, value in observed.items():
                assert abs(value - baseline_values[key]) < 1e-12
            assert sha256_file(baseline_store) == baseline_hash
            baseline_unchanged = True
            counts_after_revoke = state_revoked["counts"]
            # 4. Idempotent replay + manual /retest use same archive/task.
            status, replay = self.call(
                "revoke_replay", "POST", f"{base}/api/v1/change-requests/{encoded}/revoke",
                token=ops, body={"reason": reason}, timeout=60,
            )
            assert status == 200 and replay["data"]["replayed"] is True
            assert replay["data"]["retest_state"] == "ARCHIVED"
            status, manual = self.call(
                "retest_manual_replay", "POST", f"{base}/api/v1/change-requests/{encoded}/retest",
                token=ops, body={"reason": "W5 release acceptance manual retest replay"}, timeout=60,
            )
            assert status == 200 and manual["data"]["status"] == "ROLLED_BACK_ARCHIVED"
            state_replay = snapshot(self.root, runtime)
            write_json(self.raw / "state_after_replay.json", state_replay)
            assert state_replay["counts"] == counts_after_revoke
            assert len(state_replay["ledger"]) == 1 and len(state_replay["run_files"]) == 1
            assert state_replay["archive"][0]["archive_ref"] == archive["archive_ref"]

            def read_after_restart(label: str, stop_file: str, expected_stop_key: str) -> dict[str, Any]:
                stop_doc = read_json(runtime / stop_file)
                assert stop_doc["all_stopped"] is True
                if label == "normal":
                    assert all(
                        service["method"] == "graceful_ctrl_break" for service in stop_doc["services"].values()
                    ), stop_doc
                else:
                    assert all(
                        service["method"] == "force_terminate" for service in stop_doc["services"].values()
                    ), stop_doc
                _, started_doc, _ = self.wrapper(f"start_after_{label}", "start.ps1")
                assert extract_json(started_doc)["status"] == "RUNNING"
                _, healthy_doc, _ = self.wrapper(f"health_after_{label}", "healthcheck.ps1")
                assert extract_json(healthy_doc)["status"] == "HEALTHY"
                token = self.login(base, "Ops1", accounts["Ops1"])
                status_code, detail = self.call(
                    f"detail_after_{label}", "GET",
                    f"{base}/api/v1/change-requests/{encoded}", token=token,
                )
                assert status_code == 200
                state = snapshot(self.root, runtime)
                write_json(self.raw / f"state_after_{label}_restart.json", state)
                assert state["counts"] == counts_after_revoke
                assert state["archive"][0]["archive_ref"] == archive["archive_ref"]
                assert state["target_version_digest"] == state_initial["target_version_digest"]
                assert len(state["ledger"]) == 1 and len(state["run_files"]) == 1
                assert detail["data"]["rollback_recovery"]["archive_ref"] == archive["archive_ref"]
                assert detail["data"]["current_approvals"] == 2
                return {"stop": stop_doc, "detail_status": status_code,
                        "archive_ref": detail["data"]["rollback_recovery"]["archive_ref"],
                        "counts": state["counts"]}

            # Normal close + restart.
            cond, _, _ = self.wrapper("stop_graceful", "stop.ps1", timeout=45)
            assert cond == 0
            normal = read_after_restart("normal", "last_stop_graceful.json", "graceful")
            # Force termination + restart.
            cond, _, _ = self.wrapper("stop_force", "stop.ps1", "-Force", timeout=45)
            assert cond == 0
            forced = read_after_restart("force", "last_stop_force.json", "force")

            # 5. Backup/restore in temporary sensitive location; never copy backup into evidence.
            backup_result = {"tested": True, "backup_contains_credentials": True,
                             "backup_stored_in_ephemeral_temp": True}
            with tempfile.TemporaryDirectory(prefix="w5_release_backup_") as temp:
                temp_dir = Path(temp)
                backup_zip = temp_dir / "runtime_backup.zip"
                _, backup_out, _ = self.wrapper(
                    "backup", "backup.ps1", "-Output", str(backup_zip), timeout=60,
                )
                backed = extract_json(backup_out)
                assert backed["status"] == "BACKED_UP" and backup_zip.is_file()
                expected_sha = sha256_file(backup_zip)
                assert backed["sha256"] == expected_sha
                assert (temp_dir / "runtime_backup.zip.sha256").read_text(encoding="utf-8").startswith(expected_sha)
                # Stop original, restore into a different directory, start restored and read archive.
                cond, _, _ = self.wrapper("stop_before_restore", "stop.ps1", timeout=45)
                assert cond == 0
                restored_root = temp_dir / "restored_runtime"
                _, restore_out, _ = self.wrapper(
                    "restore", "restore.ps1", "-Backup", str(backup_zip),
                    "-Target", str(restored_root), timeout=60,
                )
                restored_doc = extract_json(restore_out)
                assert restored_doc["status"] == "RESTORED"
                restored_runtime = restored_root / "runtime"
                self.restored_runtime = restored_runtime
                restored_config = read_json(restored_runtime / "config.json")
                assert Path(restored_config["runtime"]) == restored_runtime
                _, restored_start_out, _ = self.wrapper(
                    "start_restored", "start.ps1", "-Runtime", str(restored_runtime), timeout=60,
                )
                assert extract_json(restored_start_out)["status"] == "RUNNING"
                restored_token = self.login(base, "Ops1", accounts["Ops1"])
                status_r, detail_r = self.call(
                    "detail_restored", "GET", f"{base}/api/v1/change-requests/{encoded}",
                    token=restored_token,
                )
                restored_state = snapshot(self.root, restored_runtime)
                write_json(self.raw / "state_restored_runtime.json", restored_state)
                assert status_r == 200
                assert detail_r["data"]["rollback_recovery"]["archive_ref"] == archive["archive_ref"]
                assert restored_state["counts"] == counts_after_revoke
                assert restored_state["archive"][0]["archive_ref"] == archive["archive_ref"]
                assert all(
                    Path(row["out_dir"]).is_relative_to(restored_runtime)
                    for row in restored_state["ledger"]
                )
                assert restored_state["target_version_digest"] == state_initial["target_version_digest"]
                _, restored_stop_out, _ = self.wrapper(
                    "stop_restored", "stop.ps1", "-Runtime", str(restored_runtime), timeout=45,
                )
                assert extract_json(restored_stop_out)["status"] == "STOPPED"
                backup_result.update({
                    "backup_sha256": expected_sha,
                    "backup_file_count": len(backed["manifest"]["files"]),
                    "restore_target_was_different_directory": True,
                    "restored_started_healthy_and_read_archive": True,
                    "restored_counts_match": True,
                    "restored_ledger_paths_rewritten": True,
                    "restored_target_version_digest": restored_state["target_version_digest"],
                })

            version = read_json(self.root / "VERSION.json")
            release_zip = None
            if self.release_zip is not None:
                assert self.release_zip.is_file()
                zip_sha = sha256_file(self.release_zip)
                sidecar = self.release_zip.with_name(self.release_zip.name + ".sha256")
                release_zip = {
                    "path": str(self.release_zip), "filename": self.release_zip.name,
                    "sha256": zip_sha, "sha256_sidecar": str(sidecar),
                    "sha256_sidecar_matches": sidecar.is_file()
                    and sidecar.read_text(encoding="utf-8").strip().startswith(zip_sha),
                }
                assert release_zip["sha256_sidecar_matches"]
            artifacts = {}
            for path in sorted(self.output.rglob("*")):
                if path.is_file() and path.name not in {"evidence.json"}:
                    artifacts[str(path.relative_to(self.output)).replace("\\", "/")] = sha256_file(path)
            evidence = {
                "schema": "evalagent-w5-acceptance/v1", "status": "PASS",
                "started_at": self.started_at, "finished_at": utcnow(),
                "release": {
                    "build_id": version.get("build_id"), "version": version.get("version"),
                    "root": str(self.root), "zip": release_zip,
                },
                "doctor": doctor, "commands": self.commands, "http_calls": self.http_calls,
                "flow": {
                    "proposal_ref": ref, "baseline_run_id": baseline_meta["run_id"],
                    "baseline_batch_id": baseline_meta["batch_id"],
                    "baseline_metrics": baseline_values, "baseline_unchanged": baseline_unchanged,
                    "initial": {
                        "status": state_initial["change"]["status"],
                        "target_judge_version": state_initial["target_judge_version"],
                        "target_version_digest": state_initial["target_version_digest"],
                    },
                    "after_first_sign": {
                        "status": state_first["change"]["status"],
                        "current_approvals": state_first["change"]["current_approvals"],
                        "target_judge_version": state_first["target_judge_version"],
                    },
                    "after_second_sign": {
                        "status": state_second["change"]["status"],
                        "target_judge_version": state_second["target_judge_version"],
                        "target_version_digest": state_second["target_version_digest"],
                        "applied_receipt": applied_receipt,
                    },
                    "after_revoke": {
                        "target_judge_version": state_revoked["target_judge_version"],
                        "target_version_digest": state_revoked["target_version_digest"],
                        "archive_ref": archive["archive_ref"], "source_run_id": archive["source_run_id"],
                        "task_id": archive["task_id"], "batch_id": archive["batch"]["batch_id"],
                        "verdict": archive["verdict"], "kind": archive["kind"],
                        "archived_at": archive["archived_at"], "metrics": observed,
                        "ledger": state_revoked["ledger"], "counts": counts_after_revoke,
                        "revoke_elapsed_s": revoke_elapsed,
                        "run_document_sha256": run_snapshot["sha256"],
                    },
                    "replay_counts_equal": state_replay["counts"] == counts_after_revoke,
                },
                "restarts": {"normal": normal, "force": forced},
                "backup_restore": backup_result,
                "artifacts": artifacts,
            }
            write_json(evidence_path, evidence)
            print(json.dumps({
                "status": "PASS", "evidence": str(evidence_path),
                "proposal_ref": ref, "new_run_id": archive["source_run_id"],
                "new_batch_id": archive["batch"]["batch_id"],
                "archive_ref": archive["archive_ref"], "normal_restart": True,
                "force_restart": True, "backup_restore": True,
                "revoke_elapsed_s": revoke_elapsed,
            }, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            failure = {
                "schema": "evalagent-w5-acceptance/v1", "status": "FAIL",
                "started_at": self.started_at, "failed_at": utcnow(),
                "error": f"{type(exc).__name__}: {exc}",
                "commands": self.commands, "http_calls": self.http_calls,
            }
            write_json(self.output / "failure.json", failure)
            print(json.dumps(failure, ensure_ascii=False, indent=2), file=sys.stderr)
            if self.restored_runtime is not None and (self.restored_runtime / "pids.json").is_file():
                self.wrapper(
                    "cleanup_stop_restored", "stop.ps1", "-Runtime", str(self.restored_runtime),
                    "-Force", allow_failure=True, timeout=45,
                )
            self.wrapper("cleanup_stop", "stop.ps1", "-Force", allow_failure=True, timeout=45)
            return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EvalAgent W5 clean-release acceptance")
    parser.add_argument("--root", type=Path, default=ROOT_DEFAULT)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--release-zip", type=Path, default=None)
    parser.add_argument("--acceptance-mode", choices=("isolated",), required=True,
                        help="explicitly select the isolated W5 fixture acceptance; never inferred for normal init")
    args = parser.parse_args(argv)
    return Acceptance(args.root, args.output, args.release_zip, args.acceptance_mode).run()


if __name__ == "__main__":
    raise SystemExit(main())
