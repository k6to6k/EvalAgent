"""Derived W5 evidence verifier: zip digests, logs, command exits and raw states."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any
import argparse
import json
import sys
import zipfile


def sha_bytes(raw: bytes) -> str:
    return sha256(raw).hexdigest()


def sha_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def verify(zip_path: Path, evidence_path: Path) -> dict[str, Any]:
    failures: list[str] = []

    def check(condition: bool, message: str) -> None:
        if not condition:
            failures.append(message)

    evidence_path = evidence_path.resolve()
    output_dir = evidence_path.parent
    try:
        ev = load(evidence_path)
    except Exception as exc:
        return {"status": "FAIL", "failures": [f"evidence unreadable: {type(exc).__name__}: {exc}"]}
    check(ev.get("schema") == "evalagent-w5-acceptance/v1", "evidence schema")
    check(ev.get("status") == "PASS", "evidence status is not PASS")
    check(isinstance(ev.get("started_at"), str) and isinstance(ev.get("finished_at"), str),
          "evidence missing start/finish timestamps")
    zip_path = zip_path.resolve()
    if not zip_path.is_file():
        return {"status": "FAIL", "failures": [*failures, f"release zip missing: {zip_path}"]}
    actual_zip_sha = sha_file(zip_path)
    sidecar = zip_path.with_name(zip_path.name + ".sha256")
    check(sidecar.is_file(), "release zip .sha256 sidecar missing")
    if sidecar.is_file():
        first = sidecar.read_text(encoding="utf-8").strip().split()
        check(bool(first) and first[0] == actual_zip_sha, "release zip SHA-256 sidecar mismatch")
        check(len(first) >= 2 and first[1] == zip_path.name, "release zip sidecar filename mismatch")
    recorded_zip = (ev.get("release") or {}).get("zip") or {}
    check(recorded_zip.get("sha256") == actual_zip_sha, "evidence zip SHA-256 != actual zip")
    check(recorded_zip.get("filename") == zip_path.name, "evidence zip filename mismatch")
    check(recorded_zip.get("sha256_sidecar_matches") is True, "acceptance did not verify zip sidecar")
    artifacts = ev.get("artifacts") or {}
    for relative, expected in artifacts.items():
        check(isinstance(relative, str) and not Path(relative).is_absolute() and ".." not in Path(relative).parts,
              f"unsafe artifact path {relative!r}")
        path = output_dir / relative
        check(path.is_file(), f"artifact missing: {relative}")
        if path.is_file():
            check(sha_file(path) == expected, f"artifact digest mismatch: {relative}")
    for folder in ("logs", "raw"):
        for path in (output_dir / folder).glob("*"):
            if path.is_file():
                rel = path.relative_to(output_dir).as_posix()
                check(rel in artifacts, f"unlisted artifact (possible tamper/extra log): {rel}")
    # Zip structure, build manifest, every packaged file.
    manifest: dict[str, Any] = {}
    try:
        with zipfile.ZipFile(zip_path) as archive:
            bad = archive.testzip()
            check(bad is None, f"zip CRC failure: {bad}")
            names = archive.namelist()
            check(len(names) == len(set(names)), "zip contains duplicate entries")
            for name in names:
                check(not name.startswith("/") and ".." not in Path(name).parts,
                      f"unsafe zip entry: {name}")
            check("BUILD_MANIFEST.json" in names, "zip missing BUILD_MANIFEST.json")
            check("SHA256SUMS" in names, "zip missing SHA256SUMS")
            manifest = json.loads(archive.read("BUILD_MANIFEST.json").decode("utf-8"))
            files = manifest.get("files") or {}
            check(isinstance(files, dict) and len(files) > 50, "build manifest file set too small/invalid")
            for relative, meta in files.items():
                try:
                    raw = archive.read(relative)
                except KeyError:
                    failures.append(f"zip missing manifest file: {relative}")
                    continue
                check(sha_bytes(raw) == meta.get("sha256"), f"zip member digest mismatch: {relative}")
                check(len(raw) == meta.get("size"), f"zip member size mismatch: {relative}")
            # SHA256SUMS must cover every payload file + BUILD_MANIFEST itself.
            sums: dict[str, str] = {}
            for line in archive.read("SHA256SUMS").decode("utf-8").splitlines():
                parts = line.strip().split()
                if len(parts) == 2:
                    sums[parts[1].lstrip("*")] = parts[0]
            for relative in files:
                check(sums.get(relative) == files[relative].get("sha256"),
                      f"SHA256SUMS mismatch for {relative}")
            check(sums.get("BUILD_MANIFEST.json") == sha_bytes(archive.read("BUILD_MANIFEST.json")),
                  "SHA256SUMS mismatch for BUILD_MANIFEST.json")
            baseline_in_zip = json.loads(archive.read("data/s4_candidates/baseline_metadata.json"))
            version_in_zip = json.loads(archive.read("VERSION.json"))
    except Exception as exc:
        check(False, f"release zip/manifests unreadable: {type(exc).__name__}: {exc}")
        baseline_in_zip = version_in_zip = {}

    release = ev.get("release") or {}
    root = Path(str(release.get("root", ""))).resolve()
    check(root.is_dir(), f"clean release root missing: {root}")
    if root.is_dir():
        for relative, meta in (manifest.get("files") or {}).items():
            path = root / relative
            check(path.is_file(), f"extracted release file missing: {relative}")
            if path.is_file():
                check(sha_file(path) == meta.get("sha256"), f"extracted release file tampered: {relative}")
        try:
            version_disk = load(root / "VERSION.json")
            check(version_disk == version_in_zip, "extracted VERSION.json differs from zip")
        except Exception as exc:
            check(False, f"extracted VERSION.json unreadable: {exc}")
    check(release.get("build_id") == version_in_zip.get("build_id"), "evidence build_id mismatch")
    check(release.get("version") == version_in_zip.get("version"), "evidence version mismatch")
    # Actual imported modules must be under the extracted release or its venv.
    doctor = ev.get("doctor") or {}
    check(doctor.get("clean_imports_ok") is True, "doctor clean_imports_ok is not true")
    check(doctor.get("all_modules_under_release_or_venv") is True, "module confinement flag false")
    venv_root = Path(str(doctor.get("python", ""))).resolve().parent.parent
    for name, raw_path in (doctor.get("agent_modules") or {}).items():
        path = Path(str(raw_path)).resolve()
        check(path.is_file() and (path.is_relative_to(root) or path.is_relative_to(venv_root)),
              f"agent module outside release/venv: {name}={path}")
    for key in ("probe_module", "metrics_dependency_module"):
        raw_path = doctor.get(key)
        check(bool(raw_path), f"doctor missing {key}")
        path = Path(str(raw_path)).resolve()
        check(path.is_file() and path.is_relative_to(root),
              f"{key} outside extracted release: {path}")
    # Command logs: every required wrapper has a log, sentinel exit 0, stderr recorded.
    commands = ev.get("commands") or []
    steps = {}
    for entry in commands:
        step = entry.get("step")
        steps[step] = entry
        check(entry.get("exit_code") == 0, f"command nonzero: {step}={entry.get('exit_code')}")
        check(isinstance(entry.get("args"), list) and all(
            "password" not in str(arg).lower() and "bearer " not in str(arg).lower()
            for arg in entry.get("args", [])
        ), f"command args contain credential-like values: {step}")
        for kind in ("stdout", "stderr"):
            relative = entry.get(kind)
            path = output_dir / str(relative or "")
            check(bool(relative) and path.is_file(), f"missing {kind} log for {step}: {relative}")
            if path.is_file():
                check(artifacts.get(str(relative).replace("\\", "/")) == sha_file(path),
                      f"{kind} log digest not matched in artifacts: {step}")
        if path_stdout := output_dir / str(entry.get("stdout", "")):
            if path_stdout.is_file():
                sentinel = None
                for line in path_stdout.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.startswith("[COMMAND_EXIT] "):
                        try:
                            sentinel = json.loads(line.removeprefix("[COMMAND_EXIT] "))
                        except ValueError:
                            pass
                check(isinstance(sentinel, dict) and sentinel.get("step") == step
                      and sentinel.get("exit_code") == entry.get("exit_code") == 0,
                      f"exit sentinel missing/tampered for {step}")
    required_steps = {
        "doctor", "init_runtime", "start_initial", "health_initial", "stop_graceful",
        "start_after_normal", "health_after_normal", "stop_force", "start_after_force",
        "health_after_force", "backup", "stop_before_restore", "restore", "start_restored",
        "stop_restored",
    }
    check(required_steps <= set(steps), f"required commands missing: {sorted(required_steps - set(steps))}")
    # Raw scenario states are re-derived here, not trusted from summary labels.
    raw_required = {
        "state_initial.json", "state_after_first_sign.json", "state_after_second_sign.json",
        "state_after_revoke.json", "state_after_replay.json", "state_after_normal_restart.json",
        "state_after_force_restart.json", "state_restored_runtime.json", "retest_run_document.json",
        "http_revoke.json", "http_approve_first.json", "http_approve_second.json",
        "http_retest_manual_replay.json", "http_detail_after_normal.json",
        "http_detail_after_force.json", "http_detail_restored.json",
    }
    for name in raw_required:
        check(f"raw/{name}" in artifacts and (output_dir / "raw" / name).is_file(),
              f"required raw evidence missing: {name}")
    try:
        raw = lambda name: load(output_dir / "raw" / name)  # noqa: E731
        s0, s1, s2 = raw("state_initial.json"), raw("state_after_first_sign.json"), raw("state_after_second_sign.json")
        sr, sp = raw("state_after_revoke.json"), raw("state_after_replay.json")
        sn, sf, srest = raw("state_after_normal_restart.json"), raw("state_after_force_restart.json"), raw("state_restored_runtime.json")
        run_doc = raw("retest_run_document.json")
        baseline_meta = baseline_in_zip
        baseline_values = {k: v["value"] for k, v in baseline_meta["metrics"].items()}
        check(s0["change"]["status"] == "pending" and s0["target_judge_version"] == "v1", "initial state")
        check(s0["counts"]["rollback_recovery_archive"] == 0 and s0["counts"]["implementation_applied"] == 0,
              "initial archive/implementation count")
        check(s1["target_judge_version"] == "v1" and s1["counts"]["implementation_applied"] == 0
              and s1["change"]["current_approvals"] == 1 and s1["change"]["status"] == "partially_approved",
              "first sign must not apply")
        check(s2["change"]["status"] == "APPLIED" and s2["target_judge_version"] == "v2"
              and s2["target_version_digest"] != s0["target_version_digest"]
              and s2["counts"]["implementation_applied"] == 1, "second sign real apply")
        applied = [event["receipt"] for event in s2["implementation"] if event["resulting_status"] == "APPLIED"]
        check(len(applied) == 1 and applied[0]["before_version"] == s0["target_version_digest"]
              and applied[0]["after_version"] == s2["target_version_digest"], "applied receipt versions")
        actors = [(row.get("approver"), row.get("approver_title"), row.get("decision")) for row in s2["approvals"]]
        check(len(actors) == 2 and {row[0] for row in actors} == {"QA1", "Ops1"}
              and {row[1] for row in actors} == {"quality", "ops"}
              and all(row[2] == "approved" for row in actors), f"independent signatures: {actors}")
        archive = sr["archive"][0] if sr["archive"] else {}
        check(sr["target_judge_version"] == "v1"
              and sr["target_version_digest"] == s0["target_version_digest"], "rollback target restored")
        expected_counts = {
            "rollback_recovery_archive": 1, "evolution_archive": 0, "approval_events": 2,
            "change_approval_rows": 2, "implementation_applied": 1, "rollback_succeeded": 1,
            "verification_rollback_requests": 1,
        }
        for key, value in expected_counts.items():
            check(sr["counts"].get(key) == value, f"post-revoke count {key}: {sr['counts'].get(key)} != {value}")
        check(sr["counts"].get("verification_observations", 0) >= 1, "missing verification observation")
        check(archive.get("verdict") == "recovery_verified"
              and archive.get("kind") == "rollback_recovery_not_gain", "recovery archive verdict/kind")
        check(archive.get("source_run_id") != baseline_meta["run_id"]
              and archive.get("batch_id") != baseline_meta["batch_id"], "retest must be new RUN/batch")
        check(len(sr["ledger"]) == 1 and sr["ledger"][0]["status"] == "completed"
              and sr["ledger"][0]["run_id"] == archive.get("source_run_id")
              and sr["ledger"][0]["batch_id"] == archive.get("batch", {}).get("batch_id"),
              "provider ledger binding")
        check(len(sr["run_files"]) == 1 and sr["run_files"][0]["run_id"] == archive.get("source_run_id")
              and run_doc.get("run_id") == archive.get("source_run_id")
              and run_doc.get("trigger_level") == "T2" and run_doc.get("formal") is True,
              "new RUN JSON/ledger binding")
        metrics = {m["metric_id"]: m for m in archive.get("batch", {}).get("metrics", [])}
        check(set(metrics) == {"recall_in_domain", "ndcg"}, "archive metric set")
        for key, base_value in baseline_values.items():
            item = metrics.get(key, {})
            check(abs(float(item.get("value", -999)) - float(base_value)) < 1e-12,
                  f"retest metric {key} differs from restored baseline")
            check(item.get("status") == "MEASURABLE", f"retest metric {key} not MEASURABLE")
        check(sp["counts"] == sr["counts"] and len(sp["ledger"]) == 1 and len(sp["run_files"]) == 1
              and sp["archive"][0]["archive_ref"] == archive.get("archive_ref"), "idempotent replay state")
        for label, state in (("normal", sn), ("force", sf)):
            check(state["counts"] == sr["counts"], f"{label} restart counts changed")
            check(len(state["archive"]) == 1 and state["archive"][0]["archive_ref"] == archive.get("archive_ref"),
                  f"{label} restart archive not read back")
            check(state["target_version_digest"] == s0["target_version_digest"], f"{label} target version changed")
            check(len(state["ledger"]) == 1 and len(state["run_files"]) == 1, f"{label} duplicate task/run")
            detail = raw(f"http_detail_after_{label}.json")
            check(detail["status"] == 200
                  and detail["response"]["data"]["rollback_recovery"]["archive_ref"] == archive.get("archive_ref")
                  and detail["response"]["data"]["current_approvals"] == 2,
                  f"{label} HTTP detail readback")
        check(srest["counts"] == sr["counts"] and len(srest["archive"]) == 1
              and srest["archive"][0]["archive_ref"] == archive.get("archive_ref")
              and srest["target_version_digest"] == s0["target_version_digest"], "restored runtime state")
        check(len(srest["ledger"]) == 1
              and Path(srest["ledger"][0]["out_dir"]) != Path(sr["ledger"][0]["out_dir"])
              and "restored_runtime" in Path(srest["ledger"][0]["out_dir"]).parts
              and Path(srest["ledger"][0]["out_dir"]).is_absolute(),
              "restored ledger out_dir not rewritten")
        check(all(abs(float(evidence_value) - float(ev["flow"]["after_revoke"]["metrics"][key])) < 1e-12
                  for key, evidence_value in ((key, metrics[key]["value"]) for key in ("recall_in_domain", "ndcg"))),
              "summary metrics differ from raw archive")
        check(ev["flow"]["after_revoke"]["source_run_id"] == archive.get("source_run_id")
              and ev["flow"]["after_revoke"]["archive_ref"] == archive.get("archive_ref")
              and ev["flow"]["after_revoke"]["counts"] == sr["counts"], "summary flow differs from raw state")
        for label in ("normal", "force"):
            restarter = ev["restarts"][label]["stop"]
            expected_method = "graceful_ctrl_break" if label == "normal" else "force_terminate"
            check(restarter["all_stopped"] is True
                  and all(item["method"] == expected_method for item in restarter["services"].values()),
                  f"{label} stop mode not derived as {expected_method}")
        http_revoke = raw("http_revoke.json")
        check(http_revoke["status"] == 200
              and http_revoke["response"]["data"]["status"] == "SUCCEEDED"
              and http_revoke["response"]["data"]["retest_state"] == "ARCHIVED", "HTTP revoke result")
        check(raw("http_approve_first.json")["response"]["data"]["status"] == "partially_approved"
              and raw("http_approve_second.json")["response"]["data"]["status"] == "APPLIED",
              "HTTP approval states")
        check(raw("http_retest_manual_replay.json")["response"]["data"]["status"] == "ROLLED_BACK_ARCHIVED",
              "manual retest replay")
        check(ev["backup_restore"].get("tested") is True
              and ev["backup_restore"].get("restored_started_healthy_and_read_archive") is True
              and ev["backup_restore"].get("restored_counts_match") is True
              and ev["backup_restore"].get("restored_ledger_paths_rewritten") is True, "backup/restore result")
    except Exception as exc:
        check(False, f"raw scenario derivation failed: {type(exc).__name__}: {exc}")
    summary = {
        "status": "PASS" if not failures else "FAIL",
        "checked": {
            "zip_sha256": actual_zip_sha, "manifest_file_count": len(manifest.get("files") or {}),
            "artifact_count": len(artifacts), "command_count": len(commands),
            "http_call_count": len(ev.get("http_calls") or []),
        },
        "failures": failures,
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Derived verifier for W5 release acceptance evidence")
    parser.add_argument("--release-zip", required=True, type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args(argv)
    result = verify(args.release_zip, args.evidence)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
