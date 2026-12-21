"""Static + offline checks for the release/ ops layer on the A unified layout.

No real service is started, no network is contacted and no persistent credentials
are created: functional tests use pytest's temporary directories and let the
controller generate throw-away runtime accounts there only.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[3]
RELEASE = REPO / "release"
CONTROL = RELEASE / "control.py"
ACCEPTANCE = RELEASE / "acceptance.py"
VERIFY_EVIDENCE = RELEASE / "verify_evidence.py"
WRAPPERS = sorted((RELEASE / "wrappers").glob("*.ps1"))
A_WIKI_CONFIG = REPO / "data" / "wiki_e2e" / "agent.wiki.yaml"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = str(REPO / "src")
    return env


def _py(*args: str | Path, cwd: Path = REPO, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", *(str(arg) for arg in args)],
        cwd=cwd, env=_env(), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout, check=False,
    )


def _py_json(*args: str | Path, expected: int = 0, timeout: float = 120) -> dict:
    result = _py(*args, timeout=timeout)
    assert result.returncode == expected, (
        f"exit={result.returncode} expected={expected}\nstdout={result.stdout[-2000:]}\n"
        f"stderr={result.stderr[-2000:]}"
    )
    return json.loads(result.stdout)


def _control(*args: str | Path, expected: int = 0, timeout: float = 120) -> dict:
    return _py_json(CONTROL, *args, expected=expected, timeout=timeout)


def _ps(script: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    shell = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
    if not shell:
        pytest.skip("PowerShell is not available on this host")
    return subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(script), *args],
        cwd=REPO, env=_env(), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout, check=False,
    )


def _load_control():
    name = "release_control_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, CONTROL)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _init_runtime(tmp_path: Path, name: str = "runtime") -> tuple[Path, dict]:
    runtime = tmp_path / name
    result = _control(
        "init", "--root", REPO, "--runtime", runtime, "--formal-port", _free_port(),
        "--no-retest-config",
    )
    assert result["status"] == "INITIALIZED"
    return runtime, result


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Static layout / wrapper / template checks
# ---------------------------------------------------------------------------

def test_release_sources_use_a_unified_layout():
    files = sorted(
        path for path in RELEASE.rglob("*")
        if path.is_file() and (path.suffix in {".py", ".ps1", ".md", ".txt"} or path.name == ".gitignore")
        and "__pycache__" not in path.parts and "runtime" not in path.parts
    )
    assert len(files) >= 15
    forbidden = [
        "0-EvalAgent", "agent/src", "agent\\src", "agent/formal_server.py",
        "agent\\formal_server.py", "agent/release", "agent\\release", "runtime_deps",
        "services/openkb", "services\\openkb", "data/s4_candidates",
        "data\\s4_candidates", "s4_candidates", "18122", "19090", "probe_token.txt",
        "D:\\学习", "D:/学习",
        "Join-Path $PSScriptRoot \"release", "Join-Path $PSScriptRoot 'release",
        "Join-Path $PSScriptRoot \"runtime\"", "Join-Path $PSScriptRoot 'runtime'",
        "Join-Path $PSScriptRoot \".venv", "Join-Path $PSScriptRoot '.venv",
    ]
    hits = []
    for path in files:
        text = path.read_text(encoding="utf-8-sig")
        for token in forbidden:
            if token in text:
                hits.append((path.relative_to(RELEASE).as_posix(), token))
    assert hits == [], f"legacy layout references remain: {hits}"

    control_text = CONTROL.read_text(encoding="utf-8")
    for relative in (
        "formal_server.py", "scripts", "start_agent.ps1", "start_services.ps1",
        "install_b_assets.py", "data", "wiki_e2e", "agent.wiki.yaml",
        "requirements.txt", "pyproject.toml", "release", "runtime",
    ):
        assert relative in control_text

    # Old wrappers assumed $PSScriptRoot was the package root while living under
    # release/wrappers/.  New wrappers derive the A repo root exactly once.
    assert len(WRAPPERS) == 9
    for wrapper in WRAPPERS:
        text = wrapper.read_text(encoding="utf-8-sig")
        assert "..\\.." in text, wrapper.name
        assert text.count("$PSScriptRoot") == 1, f"{wrapper.name}: ambiguous PSScriptRoot usage"
        assert "$repoRoot" in text
        assert "$Root" in text and "$Python" in text
        if wrapper.name == "install.ps1":
            assert "pyproject.toml" in text and "install_b_assets.py" in text
            assert "requirements-release.txt" in text
        elif wrapper.name == "run_acceptance.ps1":
            assert "acceptance.py" in text and "退役" in text
        else:
            assert "release\\control.py" in text, wrapper.name
    assert "runtime/" in (RELEASE / ".gitignore").read_text(encoding="utf-8")
    req = (RELEASE / "requirements-release.txt").read_text(encoding="utf-8")
    assert "-r ../requirements.txt" in req
    assert "uvicorn==" not in req  # no second stale lock list in release/

    manifest = (RELEASE / "MANIFEST.md").read_text(encoding="utf-8")
    readme = (RELEASE / "templates" / "README_RELEASE_TEMPLATE.md").read_text(encoding="utf-8")
    for text in (manifest, readme):
        assert "formal_server.py" in text and "scripts/start_agent.ps1" in text
        assert "start_services.ps1" in text and "install_b_assets.py" in text
        assert "release/runtime" in text or "release\\runtime" in text
        assert "不宣称" in text or "不代表" in text or "不声明" in text
    assert "{{RELEASE_ID}}" not in readme and "BUILD_MANIFEST.json" not in readme


def test_ps1_files_have_utf8_bom_and_zero_parse_errors(tmp_path: Path):
    shell = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
    if not shell:
        pytest.skip("PowerShell is not available on this host")
    assert len(WRAPPERS) == 9
    for wrapper in WRAPPERS:
        raw = wrapper.read_bytes()
        assert raw[:3] == b"\xef\xbb\xbf", f"{wrapper.name} must start with UTF-8 BOM"

    probe = tmp_path / "parse_wrappers.ps1"
    probe.write_text(
        "\n".join([
            "$root = $env:RELEASE_TEST_ROOT",
            "$out = $env:RELEASE_TEST_OUT",
            "$result = @()",
            "foreach ($f in Get-ChildItem -LiteralPath (Join-Path $root 'release\\wrappers') -Filter '*.ps1' | Sort-Object Name) {",
            "  $tokens = $null",
            "  $errors = $null",
            "  $ast = [System.Management.Automation.Language.Parser]::ParseFile($f.FullName, [ref]$tokens, [ref]$errors)",
            "  $params = @()",
            "  if ($ast.ParamBlock) { $params = @($ast.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath }) }",
            "  $result += [pscustomobject]@{ name = $f.Name; errors = @($errors | ForEach-Object { $_.Message }); params = $params }",
            "}",
            "$json = ConvertTo-Json -InputObject $result -Depth 6 -Compress",
            "[System.IO.File]::WriteAllText($out, $json, (New-Object System.Text.UTF8Encoding($false)))",
        ]) + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "parse_result.json"
    env = _env()
    env["RELEASE_TEST_ROOT"] = str(REPO)
    env["RELEASE_TEST_OUT"] = str(out)
    completed = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(probe)],
        cwd=REPO, env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120, check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    results = json.loads(out.read_text(encoding="utf-8-sig"))
    if isinstance(results, dict):
        results = [results]
    assert len(results) == 9
    for item in results:
        assert item["errors"] == [], f"{item['name']}: {item['errors']}"
        assert "Root" in item["params"] and "Python" in item["params"], item
    by_name = {item["name"]: item for item in results}
    assert {"FormalPort", "AcceptanceMode", "DryRun", "NoRetestConfig"} <= set(by_name["init_runtime.ps1"]["params"])
    assert {"Mode", "Profile", "DryRun"} <= set(by_name["start.ps1"]["params"])
    assert {"Output", "WaitSeconds"} <= set(by_name["backup.ps1"]["params"])
    assert {"Backup", "Target"} <= set(by_name["restore.ps1"]["params"])
    assert {"AssetsSource", "WithServices", "SkipAssets", "CheckAssetsOnly"} <= set(by_name["install.ps1"]["params"])
    assert "ReleaseZip" in by_name["run_acceptance.ps1"]["params"]


def test_control_import_and_a_layout_paths():
    control = _load_control()
    assert control.ROOT == REPO
    assert control.REPO_ROOT == REPO
    assert control.DEFAULT_RUNTIME == RELEASE / "runtime"
    layout = control._layout(REPO)
    for key in ("formal_server", "serve_agent", "start_agent", "start_services",
                "install_assets", "asset_manifest", "agent_config", "fallback_config",
                "pyproject", "requirements", "source_package", "results"):
        assert layout[key].exists(), f"{key} -> {layout[key]}"
    assert control._missing_layout(REPO) == []
    assert control._missing_assets(REPO) == []
    assert control._resolve_agent_config(REPO, None) == A_WIKI_CONFIG.resolve()
    assert control._runtime_path(REPO, None) == (RELEASE / "runtime").resolve()
    assert control._missing_layout(REPO.parent)  # a directory that is not an A root
    assert control._missing_assets(REPO.parent)
    assert callable(control.cmd_init) and callable(control.cmd_start)
    assert callable(control.cmd_backup) and callable(control.cmd_restore)
    assert callable(control.cmd_health) and callable(control.cmd_stop)
    assert callable(control.cmd_doctor) and callable(control.cmd_init_accounts)
    assert callable(control.cmd_repair_snapshot)


def test_cli_help_and_invalid_paths_fail_closed(tmp_path: Path):
    help_text = _py(CONTROL, "--help")
    assert help_text.returncode == 0
    for command in ("init", "start", "stop", "health", "backup", "restore", "doctor"):
        assert command in help_text.stdout
    assert _py(ACCEPTANCE, "--help").returncode == 0
    assert _py(VERIFY_EVIDENCE, "--help").returncode == 0

    fake_root = tmp_path / "not-an-a-repo"
    fake_root.mkdir()
    missing_runtime = tmp_path / "missing-runtime"

    bad_root = _control(
        "init", "--root", fake_root, "--runtime", missing_runtime, "--no-retest-config",
        expected=2,
    )
    assert bad_root["status"] == "ERROR" and "A_LAYOUT_INCOMPLETE" in bad_root["error"]
    assert not missing_runtime.exists()

    bad_root_dry = _control(
        "init", "--root", fake_root, "--runtime", missing_runtime, "--dry-run", expected=2,
    )
    assert "A_LAYOUT_INCOMPLETE" in bad_root_dry["error"]

    uninitialized = _control("start", "--runtime", missing_runtime, expected=2)
    assert uninitialized["status"] == "ERROR" and "not initialized" in uninitialized["error"]
    assert not missing_runtime.exists()

    assert _control("health", "--runtime", missing_runtime, expected=2)["status"] == "ERROR"
    assert _control("stop", "--runtime", missing_runtime, expected=2)["status"] == "ERROR"
    backup_missing = _control(
        "backup", "--runtime", missing_runtime, "--output", tmp_path / "x.zip", expected=2,
    )
    assert backup_missing["status"] == "ERROR"

    restore_missing = _control(
        "restore", "--backup", tmp_path / "no-such.zip", "--target", tmp_path / "target",
        expected=1,
    )
    assert restore_missing["status"] == "RESTORE_FAILED"
    assert not (tmp_path / "target").exists()

    isolated_runtime = tmp_path / "isolated-runtime"
    refused = _control(
        "init", "--root", REPO, "--runtime", isolated_runtime,
        "--acceptance-mode", "isolated", expected=2,
    )
    assert refused["status"] == "UNSUPPORTED"
    assert "W5_ISOLATED_FIXTURE_UNSUPPORTED" in refused["error"]
    assert not isolated_runtime.exists()

    legacy_acceptance = _py_json(
        ACCEPTANCE, "--acceptance-mode", "isolated", "--output", tmp_path / "out", expected=2,
    )
    assert legacy_acceptance["status"] == "UNSUPPORTED"
    assert legacy_acceptance["started_services"] is False
    assert not (tmp_path / "out").exists()

    legacy_verify = _py_json(
        VERIFY_EVIDENCE, "--release-zip", tmp_path / "x.zip", "--evidence", tmp_path / "e.json",
        expected=2,
    )
    assert legacy_verify["status"] == "UNSUPPORTED"
    assert legacy_verify["read_evidence"] is False


# ---------------------------------------------------------------------------
# Functional core: empty init, dry-run, backup/restore (temp dirs only)
# ---------------------------------------------------------------------------

def test_init_empty_formal_runtime_and_start_dry_run(tmp_path: Path):
    runtime = tmp_path / "runtime"
    port = _free_port()
    created = _control(
        "init", "--root", REPO, "--runtime", runtime, "--formal-port", port,
        "--no-retest-config",
    )
    assert created["status"] == "INITIALIZED"
    assert created["layout"] == "a-unified"
    assert created["acceptance_mode"] == "formal"
    assert created["profile"] == "formal"
    assert created["seeded_w5_fixture"] is False
    assert created["seeds_business_fixture"] is False
    assert created["business_proposal_count"] == 0
    assert created["formal_port"] == port
    assert created["target_id"] == "wiki_zh"
    assert all(value == 0 for value in created["business_counts"].values())

    config = json.loads((runtime / "config.json").read_text(encoding="utf-8"))
    assert config["schema"] == "evalagent-release-runtime/v2"
    assert config["layout"] == "a-unified"
    assert config["root"] == str(REPO)
    assert config["runtime"] == str(runtime.resolve())
    assert config["retest_config"] is None
    assert config["agent_config"] == "data/wiki_e2e/agent.wiki.yaml"
    assert config["entrypoints"]["formal_server"] == "formal_server.py"

    accounts = json.loads((runtime / "accounts.json").read_text(encoding="utf-8"))
    assert {item["username"] for item in accounts} == {"QA1", "Ops1"}
    assert {item["role"] for item in accounts} == {"quality", "ops"}
    assert all(item["approver"] is True for item in accounts)
    # The generated passwords must never be printed by init.
    serialized = json.dumps(created, ensure_ascii=False)
    for item in accounts:
        assert item["password"] not in serialized
    assert (runtime / "formal.sqlite.evidence").is_dir()
    assert not (runtime / "pids.json").exists()
    assert not (runtime / "logs" / "formal.log").exists()

    with closing(sqlite3.connect(runtime / "formal.sqlite")) as conn:
        for table in ("change_request", "change_approval", "proposal_lifecycle_event", "evidence"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if "handoff_proposal_draft" in tables:
            assert conn.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0] == 0

    again = _control("init", "--root", REPO, "--runtime", runtime, expected=2)
    assert again["status"] == "ERROR" and "RUNTIME_NON_EMPTY" in again["error"]

    dry = _control("start", "--root", REPO, "--runtime", runtime, "--dry-run")
    assert dry["status"] == "DRY_RUN" and dry["mode"] == "formal_server"
    assert dry["profile"] == "formal"
    command = dry["command"]
    joined = " ".join(command)
    assert command[1:3] == ["-B", str((REPO / "formal_server.py").resolve())]
    assert "--profile" in command and command[command.index("--profile") + 1] == "formal"
    assert "--config" in command and Path(command[command.index("--config") + 1]) == A_WIKI_CONFIG.resolve()
    assert "--port" in command and command[command.index("--port") + 1] == str(port)
    assert "--host" in command and command[command.index("--host") + 1] == "127.0.0.1"
    assert "--retest-config" not in command
    assert "formal_server.py" in joined and not (runtime / "pids.json").exists()

    isolated_dry = _control(
        "start", "--root", REPO, "--runtime", runtime, "--profile", "isolated", "--dry-run",
    )
    assert isolated_dry["profile"] == "isolated"
    assert isolated_dry["command"][isolated_dry["command"].index("--profile") + 1] == "isolated"

    stopped = _control("stop", "--root", REPO, "--runtime", runtime)
    assert stopped["status"] == "ALREADY_STOPPED"
    unhealthy = _control("health", "--root", REPO, "--runtime", runtime, expected=1)
    assert unhealthy["status"] == "UNHEALTHY"
    assert unhealthy["formal_http"] == 0 and unhealthy["formal_pid_alive"] is False
    assert not (runtime / "pids.json").exists()

    # -fresh re-creates only a recognised runtime; the runtime is already empty of pid files.
    new_port = _free_port()
    recreated = _control(
        "init", "--root", REPO, "--runtime", runtime, "--formal-port", new_port,
        "--no-retest-config", "--fresh",
    )
    assert recreated["status"] == "INITIALIZED"
    assert json.loads((runtime / "config.json").read_text(encoding="utf-8"))["formal_port"] == new_port


def test_backup_restore_roundtrip_validates_evidence_and_tamper(tmp_path: Path):
    runtime, _ = _init_runtime(tmp_path)
    evidence_dir = runtime / "formal.sqlite.evidence"
    payload = evidence_dir / "controlled.json"
    payload.write_text('{"note":"controlled evidence payload"}', encoding="utf-8")
    payload_sha = _sha256(payload)
    with closing(sqlite3.connect(runtime / "formal.sqlite")) as conn:
        conn.execute(
            "INSERT INTO evidence (evidence_code, evidence_type, title, detail, payload_ref, "
            "payload_digest, created_at) VALUES (?,?,?,?,?,?,?)",
            ("EV-REL-1", "metric", "release backup test", "controlled evidence",
             str(payload), payload_sha, "2026-12-21"),
        )
        conn.commit()

    backups = tmp_path / "backups"
    archive = backups / "runtime.zip"
    backed = _control("backup", "--root", REPO, "--runtime", runtime, "--output", archive)
    assert backed["status"] == "BACKED_UP"
    assert backed["schema"] == "evalagent-release-backup/v3"
    assert backed["layout"] == "a-unified"
    assert archive.is_file() and archive.with_name("runtime.zip.sha256").is_file()
    assert backed["sha256"] == _sha256(archive)
    assert archive.with_name("runtime.zip.sha256").read_text(encoding="utf-8").split()[0] == backed["sha256"]
    manifest = backed["manifest"]
    files = manifest["files"]
    assert "runtime/formal.sqlite" in files
    assert "runtime/formal.sqlite.evidence/controlled.json" in files
    assert "runtime/config.json" in files and "runtime/accounts.json" in files
    assert "runtime/calibration.json" in files
    assert not any(name.endswith("pids.json") or "/logs/" in name for name in files)
    with zipfile.ZipFile(archive) as zf:
        assert "runtime/formal.sqlite.evidence/controlled.json" in zf.namelist()
        assert "backup_manifest.json" in zf.namelist()
    assert manifest["schema"] == "evalagent-release-backup/v3"

    overwrite = _control("backup", "--root", REPO, "--runtime", runtime, "--output", archive, expected=2)
    assert overwrite["status"] == "BACKUP_FAILED"
    inside = _control(
        "backup", "--root", REPO, "--runtime", runtime, "--output", runtime / "inside.zip",
        expected=2,
    )
    assert "outside the runtime" in inside["error"]

    target = tmp_path / "restored-target"
    restored = _control(
        "restore", "--root", REPO, "--backup", archive, "--target", target, timeout=180,
    )
    assert restored["status"] == "RESTORED"
    restored_runtime = target / "runtime"
    assert restored["restored_runtime"] == str(restored_runtime)
    assert restored["release_root_used_for_code"] == str(REPO)
    restored_config = json.loads((restored_runtime / "config.json").read_text(encoding="utf-8"))
    assert restored_config["root"] == str(REPO)
    assert restored_config["runtime"] == str(restored_runtime)
    assert restored["receipt"]["schema"] == "evalagent-release-restore-receipt/v2"
    assert restored["receipt"]["release_root_used_for_code"] == str(REPO)
    assert restored["receipt"]["source_backup_sha256"] == backed["sha256"]

    with closing(sqlite3.connect(restored_runtime / "formal.sqlite")) as conn:
        ref, digest = conn.execute(
            "SELECT payload_ref, payload_digest FROM evidence WHERE evidence_code='EV-REL-1'"
        ).fetchone()
        assert conn.execute("SELECT count(*) FROM change_request").fetchone()[0] == 0
    assert digest == payload_sha
    assert Path(ref) == (restored_runtime / "formal.sqlite.evidence" / "controlled.json").resolve()
    assert Path(ref).is_file() and _sha256(Path(ref)) == payload_sha
    assert (restored_runtime / "formal.sqlite.evidence" / "controlled.json").read_bytes() == payload.read_bytes()
    # Restored runtime is a valid A-layout runtime that the controller accepts.
    assert _control("stop", "--root", REPO, "--runtime", restored_runtime)["status"] == "ALREADY_STOPPED"
    dry = _control("start", "--root", REPO, "--runtime", restored_runtime, "--dry-run")
    assert dry["status"] == "DRY_RUN"
    assert dry["command"][dry["command"].index("--port") + 1] == str(
        json.loads((runtime / "config.json").read_text(encoding="utf-8"))["formal_port"]
    )

    # Restore target must be absent/empty; no partial target on refusal.
    non_empty = tmp_path / "non-empty-target"
    non_empty.mkdir()
    (non_empty / "keep.txt").write_text("keep", encoding="utf-8")
    refused = _control(
        "restore", "--root", REPO, "--backup", archive, "--target", non_empty, expected=2,
    )
    assert refused["status"] == "ERROR"
    assert (non_empty / "keep.txt").is_file()

    # Tampered member (no sidecar) must fail inventory/digest validation and leave no target.
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(tampered, "w") as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "runtime/calibration.json":
                data = data.replace(b"v1", b"v2", 1)
            dst.writestr(info, data)
    bad_target = tmp_path / "bad-target"
    bad = _control(
        "restore", "--root", REPO, "--backup", tampered, "--target", bad_target, expected=1,
    )
    assert bad["status"] == "RESTORE_FAILED"
    assert not bad_target.exists()


def test_wrappers_resolve_a_root_and_dry_run(tmp_path: Path):
    shell = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
    if not shell:
        pytest.skip("PowerShell is not available on this host")
    runtime = tmp_path / "wrapper-runtime"
    planned = _ps(
        RELEASE / "wrappers" / "init_runtime.ps1", "-Root", str(REPO), "-Runtime", str(runtime),
        "-NoRetestConfig", "-DryRun",
    )
    assert planned.returncode == 0, planned.stderr[-2000:]
    plan = json.loads(planned.stdout)
    assert plan["status"] == "DRY_RUN" and plan["root"] == str(REPO)
    assert not runtime.exists()

    _control("init", "--root", REPO, "--runtime", runtime, "--formal-port", _free_port(),
             "--no-retest-config")
    started = _ps(
        RELEASE / "wrappers" / "start.ps1", "-Root", str(REPO), "-Runtime", str(runtime), "-DryRun",
    )
    assert started.returncode == 0, started.stderr[-2000:]
    start_plan = json.loads(started.stdout)
    assert start_plan["status"] == "DRY_RUN" and start_plan["profile"] == "formal"
    assert "--profile" in start_plan["command"]

    stopped = _ps(RELEASE / "wrappers" / "stop.ps1", "-Root", str(REPO), "-Runtime", str(runtime))
    assert stopped.returncode == 0, stopped.stderr[-2000:]
    assert json.loads(stopped.stdout)["status"] == "ALREADY_STOPPED"

    missing = _ps(
        RELEASE / "wrappers" / "healthcheck.ps1", "-Root", str(REPO),
        "-Runtime", str(tmp_path / "no-runtime"),
    )
    assert missing.returncode == 2
    assert json.loads(missing.stdout)["status"] == "ERROR"

    retired = _ps(
        RELEASE / "wrappers" / "run_acceptance.ps1", "-Root", str(REPO),
        "-Output", str(tmp_path / "out"), "-AcceptanceMode", "offline",
    )
    assert retired.returncode == 2
    assert json.loads(retired.stdout)["status"] == "UNSUPPORTED"
    assert not (tmp_path / "out").exists()

    legacy_zip = _ps(
        RELEASE / "wrappers" / "run_acceptance.ps1", "-Root", str(REPO),
        "-Output", str(tmp_path / "out"), "-ReleaseZip", str(tmp_path / "x.zip"),
    )
    assert legacy_zip.returncode == 2
    assert "退役" in (legacy_zip.stderr + legacy_zip.stdout)

    demo_plan = _ps(
        RELEASE / "wrappers" / "start.ps1", "-Root", str(REPO), "-Mode", "demo", "-DryRun",
        "-DemoPort", "8001",
    )
    assert demo_plan.returncode == 0, demo_plan.stderr[-2000:]
    assert "scripts\\start_agent.ps1" in demo_plan.stdout
