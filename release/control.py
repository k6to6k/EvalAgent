"""Optional release operations controller for the A unified repository layout.

``release/`` is an optional, isolated operations layer that lives inside the
normal OpenKB-Eval repository.  It is not a standalone package and it does not
change the default ``serve_agent.py`` / ``formal_server.py`` entry points.  The
controller resolves every code path from one explicit A repository root:

* ``formal_server.py`` / ``serve_agent.py`` at the repository root;
* ``scripts/start_agent.ps1``, ``scripts/start_services.ps1`` and
  ``scripts/integration/install_b_assets.py`` for A's main entry points;
* ``src/openkb_eval`` for the Python package, ``data/wiki_e2e/agent.yaml``
  (or ``config/agent.yaml``) for the agent profile and ``results/`` for the
  shared model/evaluation state;
* an optional repository-root ``.venv`` (wrappers prefer it, otherwise
  ``$env:PYTHON`` / ``python``).

What this layer owns
--------------------
Only the mutable state inside one ``runtime`` directory (default
``release/runtime``): an empty formal business database, generated server-side
accounts, a reversible judge-calibration target, the formal management service
process (authenticated, server-side sessions), health checks, consistent
backups and pre-validated restores, plus the audited snapshot-repair utility.
The Probe/Metric/Catalog stack remains owned by A's ``scripts/start_services.ps1``
and is never copied into or hidden inside this runtime.

Safety properties kept from the previous release controller
-----------------------------------------------------------
* normal ``init`` creates an **empty** formal database: no proposal, event,
  approval, evidence or acceptance fixture is seeded;
* the default server profile is ``formal`` and ``formal_server.py`` remains
  fail-closed when live capabilities are missing; ``--profile isolated`` is an
  explicit local authenticated smoke option and never claims live readiness;
* the old W5 isolated acceptance fixture/command is refused with a concrete
  explanation instead of being silently mocked;
* backups hold a consistent quiescent snapshot (SQLite backup API + file
  copies), verify evidence ownership/digests, and restores validate everything
  in a staging directory before atomically enabling the target;
* credentials live only in the runtime directory (git-ignored) and are never
  printed or written to release templates.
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
import urllib.parse
import urllib.request
import zipfile

# Repository root (the A unified tree that contains formal_server.py).
ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT
# Runtime state is isolated under release/ and never mixed into A's result data.
DEFAULT_RUNTIME = ROOT / "release" / "runtime"
DEFAULT_HOST = "127.0.0.1"
RUNTIME_SCHEMA = "evalagent-release-runtime/v2"
RUNTIME_LAYOUT = "a-unified"
BACKUP_SCHEMA = "evalagent-release-backup/v3"
RESTORE_RECEIPT_SCHEMA = "evalagent-release-restore-receipt/v2"
DEFAULT_AGENT_CONFIG_REL = Path("data") / "wiki_e2e" / "agent.yaml"
FALLBACK_AGENT_CONFIG_REL = Path("config") / "agent.yaml"
DEFAULT_RETEST_CONFIG_REL = Path("config") / "retest.json"
DEFAULT_RETRIEVAL_CONFIG_REL = Path("results") / "wiki_retrieval_config.json"
DEFAULT_FORMAL_PORT = 8122  # formal_server.py default; init uses a free port unless asked


class ReleaseError(RuntimeError):
    """Expected fail-closed controller error with a user-facing message."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


def _http_probe(url: str, timeout: float) -> tuple[int, Any, str | None]:
    """One health request that distinguishes timeout, refusal and HTTP errors."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            raw = response.read()
            try:
                data = json.loads(raw) if raw else None
            except (ValueError, UnicodeDecodeError):
                data = None
            return int(response.status), data, None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            data = json.loads(raw) if raw else None
        except Exception:
            data = None
        return int(exc.code), data, f"http_{exc.code}"
    except (TimeoutError, socket.timeout):
        return 0, None, "timeout"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return 0, None, "timeout"
        return 0, None, "connection"
    except Exception as exc:  # noqa: BLE001 - probe must never crash startup
        return 0, None, type(exc).__name__


def _wait_health(
    url: str,
    timeout: float,
    process: subprocess.Popen | None = None,
    *,
    request_timeout: float | None = None,
    retry_interval: float | None = None,
    max_attempts: int | None = None,
) -> dict[str, Any]:
    """Wait for process liveness with explicit cold-start/one-shot/retry budgets.

    Three different things are recorded separately:
    * cold-start budget (``timeout`` seconds overall);
    * one-shot request timeout (default 10 s, above the measured 7.62 s cold
      capability probe; the old fixed 2 s made a healthy slow server look dead);
    * retry count / interval (bounded attempts, never an unbounded loop).

    ``failure_kind`` is one of ``ok``, ``process_exited``, ``timeout``,
    ``connection``, ``http_error``, ``attempt_limit`` or ``budget``.
    """
    startup_budget = max(0.1, float(timeout))
    single = max(
        0.2,
        float(
            request_timeout
            if request_timeout is not None
            else os.environ.get("OPENKB_CTL_HEALTH_REQUEST_TIMEOUT_S", "10") or 10
        ),
    )
    interval = max(
        0.0,
        float(
            retry_interval
            if retry_interval is not None
            else os.environ.get("OPENKB_CTL_HEALTH_RETRY_INTERVAL_S", "0.5") or 0.5
        ),
    )
    attempts_cap = int(
        max_attempts
        if max_attempts is not None
        else os.environ.get("OPENKB_CTL_HEALTH_MAX_ATTEMPTS", "60") or 60
    )
    attempts_cap = max(1, attempts_cap)
    started = time.monotonic()
    deadline = started + startup_budget
    attempts = 0
    last_status = 0
    last_data: Any = None
    last_error: str | None = None
    exit_code: int | None = None
    while attempts < attempts_cap and time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            exit_code = process.poll()
            return {
                "healthy": False, "data": last_data, "failure_kind": "process_exited",
                "exit_code": exit_code, "attempts": attempts, "last_status": last_status,
                "last_error": "process exited before health check",
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                "startup_budget_s": startup_budget, "request_timeout_s": single,
                "retry_interval_s": interval, "max_attempts": attempts_cap,
            }
        remaining = max(0.05, deadline - time.monotonic())
        attempts += 1
        status, data, error = _http_probe(url, timeout=min(single, remaining))
        last_status, last_data, last_error = status, data, error
        if status == 200:
            return {
                "healthy": True, "data": data, "failure_kind": "ok",
                "attempts": attempts, "last_status": status, "last_error": None,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                "startup_budget_s": startup_budget, "request_timeout_s": single,
                "retry_interval_s": interval, "max_attempts": attempts_cap,
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
    if attempts >= attempts_cap and time.monotonic() < deadline:
        failure_kind = "attempt_limit"
    elif last_error == "timeout":
        failure_kind = "timeout"
    elif last_error == "connection":
        failure_kind = "connection"
    elif last_status and last_status != 200:
        failure_kind = "http_error"
    else:
        failure_kind = "budget"
    return {
        "healthy": False, "data": last_data, "failure_kind": failure_kind,
        "attempts": attempts, "last_status": last_status, "last_error": last_error,
        "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
        "startup_budget_s": startup_budget, "request_timeout_s": single,
        "retry_interval_s": interval, "max_attempts": attempts_cap,
    }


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


# ---------------------------------------------------------------------------
# A unified layout / root resolution
# ---------------------------------------------------------------------------

def _layout(root: Path) -> dict[str, Path]:
    """Return the A unified-layout paths this layer depends on (repo-relative)."""
    root = Path(root).resolve()
    return {
        "formal_server": root / "formal_server.py",
        "serve_agent": root / "serve_agent.py",
        "start_agent": root / "scripts" / "start_agent.ps1",
        "start_services": root / "scripts" / "start_services.ps1",
        "install_assets": root / "scripts" / "integration" / "install_b_assets.py",
        "asset_manifest": root / "scripts" / "integration" / "b_assets_manifest.json",
        "agent_config": root / DEFAULT_AGENT_CONFIG_REL,
        "fallback_config": root / FALLBACK_AGENT_CONFIG_REL,
        "pyproject": root / "pyproject.toml",
        "requirements": root / "requirements.txt",
        "source_package": root / "src" / "openkb_eval" / "__init__.py",
        "results": root / "results",
        "kb_chunks": root / "kb" / "wiki_zh" / "chunks.jsonl",
        "kb_vectors": root / "kb" / "wiki_zh" / "vectors.npy",
        "model_bin": root / "models" / "bge-base-zh-v1.5" / "pytorch_model.bin",
        "qa_d3": root / "data" / "replay" / "adapter-20261208" / "eval" / "datasets" / "QA-D3" / "cases.jsonl",
        "venv": root / ".venv",
        "venv_python": root / ".venv" / "Scripts" / "python.exe",
    }


_LAYOUT_DESCRIPTIONS = {
    "formal_server": "A 根 formal_server.py（认证正式入口）",
    "serve_agent": "A 根 serve_agent.py（本地演示入口）",
    "start_agent": "scripts/start_agent.ps1（A 主启动入口）",
    "start_services": "scripts/start_services.ps1（A 探针/指标/目录三服务入口）",
    "install_assets": "scripts/integration/install_b_assets.py（A 资产安装脚本）",
    "asset_manifest": "scripts/integration/b_assets_manifest.json（资产清单）",
    "agent_config": "data/wiki_e2e/agent.yaml（默认 wiki profile）",
    "fallback_config": "config/agent.yaml（通用 agent 配置）",
    "pyproject": "pyproject.toml（A 依赖声明）",
    "requirements": "requirements.txt（A 部署依赖）",
    "source_package": "src/openkb_eval/__init__.py（A 运行库）",
    "results": "results/（A 校准/检索配置与模型产物）",
    "kb_chunks": "kb/wiki_zh/chunks.jsonl（探针语料资产）",
    "kb_vectors": "kb/wiki_zh/vectors.npy（探针向量资产）",
    "model_bin": "models/bge-base-zh-v1.5/pytorch_model.bin（嵌入模型资产）",
    "qa_d3": "data/replay/adapter-20261208/eval/datasets/QA-D3/cases.jsonl（回放题集资产）",
    "venv": ".venv（install.ps1 创建的仓库级虚拟环境）",
    "venv_python": ".venv/Scripts/python.exe（仓库级虚拟环境解释器）",
}


def _required_layout_keys() -> tuple[str, ...]:
    return (
        "formal_server", "serve_agent", "start_agent", "start_services",
        "install_assets", "asset_manifest", "agent_config", "fallback_config",
        "pyproject", "requirements", "source_package", "results",
    )


def _asset_keys() -> tuple[str, ...]:
    return ("kb_chunks", "kb_vectors", "model_bin", "qa_d3")


def _missing_layout(root: Path) -> list[dict[str, str]]:
    layout = _layout(root)
    missing = []
    for key in _required_layout_keys():
        path = layout[key]
        ok = path.is_dir() if key == "results" else path.is_file()
        if not ok:
            missing.append({"key": key, "path": str(path), "expected": _LAYOUT_DESCRIPTIONS[key]})
    return missing


def _missing_assets(root: Path) -> list[dict[str, str]]:
    layout = _layout(root)
    missing = []
    for key in _asset_keys():
        path = layout[key]
        if not path.is_file():
            missing.append({"key": key, "path": str(path), "expected": _LAYOUT_DESCRIPTIONS[key]})
    return missing


def _validate_layout(root: Path) -> None:
    missing = _missing_layout(root)
    if missing:
        names = ", ".join(item["key"] for item in missing)
        raise ReleaseError(
            f"A_LAYOUT_INCOMPLETE: 仓库根 {root} 缺少 A 统一布局文件：{names}。"
            "请用 --root 指向含 formal_server.py、scripts/、src/、data/wiki_e2e/ 的整合仓库根。"
        )


def _runtime_path(root: Path, runtime: Path | None) -> Path:
    return (runtime if runtime is not None else Path(root).resolve() / "release" / "runtime").resolve()


def _assert_safe_fresh(runtime: Path, root: Path) -> None:
    """--fresh may only remove a runtime known to belong to this layer."""
    config_path = runtime / "config.json"
    recognized = False
    if config_path.is_file():
        try:
            recognized = _read_json(config_path).get("schema") == RUNTIME_SCHEMA
        except Exception:
            recognized = False
    allowed = recognized or runtime.is_relative_to(root.resolve() / "release")
    if not allowed:
        raise ReleaseError(
            "REFUSE_FRESH_DELETE: --fresh 只清理本层 runtime（含本层 config.json）或 release/ 下的目录；"
            f"拒绝删除未知目录 {runtime}"
        )


def _prepare_runtime(runtime: Path, root: Path, fresh: bool) -> None:
    if runtime == root.resolve() or runtime.parent == runtime or root.resolve().is_relative_to(runtime):
        raise ReleaseError(f"REFUSE_RUNTIME_PATH: runtime 不能是仓库根或仓库根的上级：{runtime}")
    if runtime.exists() and any(runtime.iterdir()):
        if not fresh:
            raise ReleaseError("RUNTIME_NON_EMPTY: runtime 目录非空；请换路径或显式使用 --fresh")
        _assert_safe_fresh(runtime, root)
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True, exist_ok=True)


def _a_src(root: Path) -> Path:
    src = root.resolve() / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    return src


def _resolve_agent_config(root: Path, value: str | Path | None) -> Path:
    if value is None or str(value).strip() == "":
        primary = root / DEFAULT_AGENT_CONFIG_REL
        fallback = root / FALLBACK_AGENT_CONFIG_REL
        candidate = primary if primary.is_file() else fallback
    else:
        raw = Path(value)
        candidate = raw if raw.is_absolute() else root / raw
    candidate = candidate.resolve()
    if not candidate.is_file():
        raise ReleaseError(f"AGENT_CONFIG_NOT_FOUND: {candidate}")
    if not candidate.is_relative_to(root.resolve()):
        raise ReleaseError(f"AGENT_CONFIG_OUTSIDE_ROOT: {candidate}（必须在 A 仓库根内）")
    return candidate


def _read_agent_settings_summary(config_path: Path) -> dict[str, Any]:
    try:
        import yaml
    except Exception as exc:  # pragma: no cover - dependency present in A venv
        raise ReleaseError(f"AGENT_CONFIG_UNREADABLE: PyYAML 不可用：{exc}") from exc
    try:
        doc = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        raise ReleaseError(f"AGENT_CONFIG_INVALID: {type(exc).__name__}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ReleaseError("AGENT_CONFIG_INVALID: 顶层必须是 YAML 映射")
    services = doc.get("services") if isinstance(doc.get("services"), dict) else {}
    target = str(services.get("target") or "").strip()
    probe = services.get("probe") if isinstance(services.get("probe"), dict) else {}
    return {
        "target_id": target or "wiki_zh",
        "probe_base_url": str(probe.get("base_url") or "").strip() or None,
        "version": doc.get("version"),
    }


def _resolve_retest_config(
    root: Path, value: str | Path | None, *, auto: bool = True,
) -> Path | None:
    if value is None or str(value).strip() == "":
        if not auto:
            return None
        candidate = root / DEFAULT_RETEST_CONFIG_REL
        if not candidate.is_file():
            return None
    else:
        raw = Path(value)
        candidate = raw if raw.is_absolute() else root / raw
    candidate = candidate.resolve()
    if not candidate.is_file():
        raise ReleaseError(f"RETEST_CONFIG_NOT_FOUND: {candidate}")
    try:
        cfg = _read_json(candidate)
    except Exception as exc:
        raise ReleaseError(f"RETEST_CONFIG_INVALID: {type(exc).__name__}: {exc}") from exc
    if not isinstance(cfg, dict):
        raise ReleaseError("RETEST_CONFIG_INVALID: 必须是 JSON 对象")
    return candidate


def _normalize_retest_config(path: Path, root: Path) -> dict[str, Any]:
    """Resolve relative target paths for a self-contained backup copy.

    A's HTTP retest config is conventionally stored in ``<root>/config/*.json``
    and resolves relative target paths against ``<root>``.  The backup copy
    lives under the runtime, so path fields are frozen to absolute values here
    and re-anchored to the current A root on restore.
    """
    cfg = _read_json(path)
    if not isinstance(cfg, dict):
        raise ReleaseError("RETEST_CONFIG_INVALID: 必须是 JSON 对象")
    # Share the exact env-expansion/anchor semantics used by the runtime and
    # baseline precheck.  A machine-specific path or an unresolved ${VAR} must
    # not be frozen into a backup as a literal relative path.
    try:
        from openkb_eval.evolve.report_store_retest import resolve_retest_config_paths
        return resolve_retest_config_paths(cfg, config_path=path, base_dir=root)
    except Exception as exc:
        raise ReleaseError(f"RETEST_CONFIG_INVALID: {type(exc).__name__}: {exc}") from exc


def _service_env(root: Path, config: dict[str, Any] | None = None) -> dict[str, str]:
    """Child environment for the A entry: operator env + A .env, no dev PYTHONPATH."""
    env = dict(os.environ)
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE",
                "VIRTUAL_ENV", "CONDA_PREFIX"):
        env.pop(key, None)
    for key in list(env):
        if key.upper().endswith("_FAULT_POINT"):
            env.pop(key, None)
    dotenv_path = root / ".env"
    if dotenv_path.is_file():
        try:
            from dotenv import dotenv_values
            for key, value in dotenv_values(dotenv_path).items():
                if value is not None and key not in env:
                    env[key] = value
        except Exception:
            # A .env is optional convenience; malformed/unreadable files do not
            # turn into a silent capability success — the server still checks.
            pass
    # The A package is always imported from this repository root, never from a
    # developer PYTHONPATH that happened to be set in the caller.
    env["PYTHONPATH"] = str(root.resolve() / "src")
    env["PYTHONUTF8"] = "1"
    if config:
        retrieval = config.get("retrieval_config")
        if retrieval:
            env["OPENKB_RETRIEVAL_CONFIG"] = str((Path(str(config.get("runtime") or root)) / str(retrieval)).resolve())
    # Outbound LLM calls in the live diagnosis may only carry desensitized
    # metric statistics / evidence identifiers, never raw question or document
    # bodies.  The probe summary renderer honours this flag.
    env["OPENKB_EVAL_OUTBOUND_EVIDENCE_ONLY"] = "1"
    if config:
        env["OPENKB_EVAL_LLM_AUDIT_DIR"] = str(
            (Path(str(config.get("runtime") or root)) / "llm_outbound").resolve()
        )
    return env


# ---------------------------------------------------------------------------
# A runtime initialization
# ---------------------------------------------------------------------------

def _initial_calibration() -> dict[str, Any]:
    return {
        "judge_version": "v1",
        "prompt_version": "p1",
        "canary_band": {"lower": 0.80, "upper": 1.0},
        "iaa_kappa": 0.65,
    }


def _default_retrieval_state() -> dict[str, Any]:
    return {
        "multi_hop_mode": "single_shot",
        "per_doc_dedup": False,
        "query_decomposition": False,
        "rerank_enabled": False,
        "retrieve_top_k": 5,
    }


def _materialize_retrieval_target(runtime: Path, root: Path) -> Path:
    """Copy/initialize an isolated retrieval target inside the runtime."""
    target = runtime / "targets" / "wiki_retrieval_config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    source = root / DEFAULT_RETRIEVAL_CONFIG_REL
    if source.is_file() and not target.exists():
        try:
            state = _read_json(source)
            if not isinstance(state, dict):
                state = _default_retrieval_state()
        except Exception:
            state = _default_retrieval_state()
    else:
        state = _read_json(target) if target.is_file() else _default_retrieval_state()
    target.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def _materialize_retest_config(
    source: Path, runtime: Path, root: Path, retrieval_target: Path,
) -> tuple[Path, dict[str, Any]]:
    """Write a runtime-local retest config bound to the runtime target."""
    cfg = _read_json(source)
    if not isinstance(cfg, dict):
        raise ReleaseError("RETEST_CONFIG_INVALID: 必须是 JSON 对象")
    kind = str(cfg.get("kind") or "http").strip()
    try:
        from openkb_eval.evolve.report_store_retest import resolve_retest_config_paths
        cfg = resolve_retest_config_paths(cfg, config_path=source, base_dir=root)
    except Exception as exc:
        raise ReleaseError(f"RETEST_CONFIG_INVALID: {type(exc).__name__}: {exc}") from exc
    if kind == "http":
        current = cfg.get("current_version")
        if isinstance(current, dict) and current.get("kind") == "retrieval_config":
            current = dict(current)
            current["path"] = str(retrieval_target.resolve())
            cfg["current_version"] = current
    elif kind == "report_store_runner":
        cfg["retests_dir"] = str((runtime / "retests").resolve())
        current = cfg.get("current_version")
        if isinstance(current, dict) and current.get("kind") == "retrieval_config":
            current = dict(current)
            current["path"] = str(retrieval_target.resolve())
            cfg["current_version"] = current
        for key in ("baseline_store", "qa_path", "adapter_config", "dependency_root", "runner_script"):
            raw = cfg.get(key)
            if isinstance(raw, str) and raw.strip():
                p = Path(raw)
                cfg[key] = str((p if p.is_absolute() else root / p).resolve())
    else:
        raise ReleaseError(f"RETEST_KIND_UNSUPPORTED: {kind}")
    destination = runtime / "retest_config.json"
    destination.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return destination, cfg


def _initialize_empty_formal(
    root: Path, db_path: Path, *, config_path: Path | None = None,
) -> None:
    """Create schema + catalog only: never seed events, proposals or evidence."""
    _a_src(root)
    from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL
    from openkb_eval.evolve.formal_assembly import ensure_runtime_catalog

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.executescript(DEFAULT_DDL.read_text(encoding="utf-8"))
            conn.row_factory = sqlite3.Row
            ensure_runtime_catalog(conn, root=root, config_path=config_path)
    finally:
        conn.close()


def _count_rows(db_path: Path, tables: tuple[str, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    with closing(sqlite3.connect(db_path)) as conn:
        for table in tables:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,),
            ).fetchone()
            counts[table] = (
                int(conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]) if exists else 0
            )
    return counts


def _new_accounts() -> list[dict[str, Any]]:
    return [
        {"username": "QA1", "password": secrets.token_urlsafe(24), "role": "quality", "approver": True},
        {"username": "Ops1", "password": secrets.token_urlsafe(24), "role": "ops", "approver": True},
    ]


def cmd_init(
    root: Path, runtime: Path, formal_port: int | None = None, *,
    profile: str = "formal", acceptance_mode: str = "formal",
    agent_config: str | Path | None = None,
    retest_config: str | Path | None = None, no_retest_config: bool = False,
    judge_consumer_url: str | None = None,
    shared_path: str | Path | None = None, shared_run: str | None = None,
    max_rounds: int | None = None,
    fresh: bool = False, dry_run: bool = False,
) -> int:
    root = Path(root).resolve()
    runtime = Path(runtime).resolve()
    if acceptance_mode != "formal":
        print(json.dumps({
            "status": "UNSUPPORTED",
            "error": (
                "W5_ISOLATED_FIXTURE_UNSUPPORTED: 原 B 发布包的 W5/S4 隔离验收夹具不在 A 统一布局中，"
                "本层不再 seed 该夹具，也不把旧验收模式静默映射为新行为。默认 formal 初始化只创建空业务库；"
                "如需本地认证服务冒烟，请使用 --profile isolated（不 seed 任何提案，不声称 W5/G7 验收）。"
            ),
            "acceptance_mode": acceptance_mode,
            "supported_acceptance_modes": ["formal"],
        }, ensure_ascii=False, indent=2))
        return 2
    if profile not in {"formal", "isolated"}:
        raise ReleaseError(f"PROFILE_INVALID: {profile}")
    _validate_layout(root)
    agent_path = _resolve_agent_config(root, agent_config)
    settings = _read_agent_settings_summary(agent_path)
    retest_path = _resolve_retest_config(root, retest_config, auto=not no_retest_config)
    if judge_consumer_url:
        parsed = urllib.parse.urlsplit(judge_consumer_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ReleaseError("JUDGE_CONSUMER_URL_INVALID: 必须是 http(s) URL")
    if formal_port is None or int(formal_port) <= 0:
        formal_port = _free_port()
    formal_port = int(formal_port)
    if not 1 <= formal_port <= 65535:
        raise ReleaseError(f"FORMAL_PORT_INVALID: {formal_port}")
    if runtime == root or runtime.parent == runtime or root.is_relative_to(runtime):
        raise ReleaseError(f"REFUSE_RUNTIME_PATH: runtime 不能是仓库根或仓库根的上级：{runtime}")
    missing_assets = _missing_assets(root)
    plan = {
        "status": "DRY_RUN",
        "root": str(root),
        "runtime": str(runtime),
        "layout": RUNTIME_LAYOUT,
        "profile": profile,
        "host": DEFAULT_HOST,
        "formal_port": formal_port,
        "agent_config": agent_path.relative_to(root).as_posix(),
        "target_id": settings["target_id"],
        "retest_config": str(retest_path) if retest_path else None,
        "shared_path": str(Path(shared_path).resolve()) if shared_path else None,
        "shared_run": shared_run or None,
        "max_rounds": int(max_rounds) if max_rounds is not None else None,
        "judge_consumer_url": judge_consumer_url or None,
        "acceptance_mode": acceptance_mode,
        "seeds_business_fixture": False,
        "assets_ready": not missing_assets,
        "missing_assets": [item["key"] for item in missing_assets],
        "note": (
            "init 只创建空 formal 业务库、运行账号、校准目标与配置；"
            "不会插入提案/事件/证据，也不会复制探针代码或种子数据。"
        ),
    }
    if dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    _prepare_runtime(runtime, root, fresh)
    (runtime / "logs").mkdir(parents=True, exist_ok=True)
    accounts = _new_accounts()
    _write_json(runtime / "accounts.json", accounts)
    _write_json(runtime / "calibration.json", _initial_calibration())
    retrieval_target = _materialize_retrieval_target(runtime, root)
    runtime_retest: Path | None = None
    if retest_path is not None:
        runtime_retest, _ = _materialize_retest_config(
            retest_path, runtime, root, retrieval_target,
        )
    db_name = "formal.sqlite"
    db_path = runtime / db_name
    _initialize_empty_formal(root, db_path, config_path=agent_path)
    evidence_dir = runtime / (db_name + ".evidence")
    evidence_dir.mkdir(parents=True, exist_ok=True)
    counts = _count_rows(
        db_path,
        ("change_request", "change_approval", "proposal_lifecycle_event",
         "evidence", "handoff_proposal_draft"),
    )
    if any(counts.values()):
        raise ReleaseError(f"INIT_NOT_EMPTY: 期望空业务库，实际计数 {counts}")
    config: dict[str, Any] = {
        "schema": RUNTIME_SCHEMA,
        "layout": RUNTIME_LAYOUT,
        "root": str(root),
        "runtime": str(runtime),
        "host": DEFAULT_HOST,
        "formal_port": formal_port,
        "profile": profile,
        "db": db_name,
        "accounts": "accounts.json",
        "calibration": "calibration.json",
        "retrieval_config": "targets/wiki_retrieval_config.json",
        "retest_config": runtime_retest.name if runtime_retest else None,
        "agent_config": agent_path.relative_to(root).as_posix(),
        "target_id": settings["target_id"],
        "shared_path": str(Path(shared_path).resolve()) if shared_path else None,
        "shared_run": shared_run or None,
        "max_rounds": int(max_rounds) if max_rounds is not None else None,
        "judge_consumer_url": judge_consumer_url or None,
        "session_ttl_seconds": 8 * 3600,
        "entrypoints": {
            "formal_server": "formal_server.py",
            "serve_agent": "serve_agent.py",
            "start_agent": "scripts/start_agent.ps1",
            "start_services": "scripts/start_services.ps1",
            "install_assets": "scripts/integration/install_b_assets.py",
        },
    }
    _write_json(runtime / "config.json", config)
    warnings: list[str] = []
    if missing_assets:
        warnings.append(
            "ASSETS_MISSING: " + ", ".join(item["key"] for item in missing_assets)
            + "；正式 profile 启动前请运行 install.ps1（可带 -AssetsSource）安装 A 资产。"
        )
    print(json.dumps({
        "status": "INITIALIZED",
        "schema": RUNTIME_SCHEMA,
        "layout": RUNTIME_LAYOUT,
        "root": str(root),
        "runtime": str(runtime),
        "profile": profile,
        "host": DEFAULT_HOST,
        "formal_port": formal_port,
        "acceptance_mode": acceptance_mode,
        "seeded_w5_fixture": False,
        "seeds_business_fixture": False,
        "business_proposal_count": 0,
        "business_counts": counts,
        "agent_config": config["agent_config"],
        "target_id": config["target_id"],
        "retrieval_config": str(retrieval_target),
        "retest_config": config["retest_config"],
        "assets_ready": not missing_assets,
        "missing_assets": [item["key"] for item in missing_assets],
        "accounts_file": str(runtime / "accounts.json"),
        "credentials": "generated in runtime only; passwords are not printed",
        "warnings": warnings,
        "note": (
            "Normal formal initialization created an empty business database; no acceptance fixture, "
            "proposal, event, approval or evidence was seeded. Missing live capabilities are reported "
            "by formal_server.py --profile formal instead of being replaced by a fixture."
        ),
    }, ensure_ascii=False, indent=2))
    return 0


def _load_config(runtime: Path) -> dict[str, Any]:
    runtime = Path(runtime).resolve()
    path = runtime / "config.json"
    if not path.is_file():
        raise FileNotFoundError(f"runtime is not initialized: {runtime}")
    config = _read_json(path)
    if not isinstance(config, dict):
        raise ReleaseError(f"RUNTIME_CONFIG_INVALID: {path}")
    if config.get("schema") != RUNTIME_SCHEMA or config.get("layout") != RUNTIME_LAYOUT:
        raise ReleaseError(
            "UNSUPPORTED_RUNTIME_CONFIG: 该 runtime 不是 A 统一布局的 release 运行目录；"
            "旧 B 发布包 runtime 请回退旧发布包使用，本层不静默兼容。"
        )
    return config


def _pidfile(runtime: Path) -> Path:
    return runtime / "pids.json"


def _read_pids(runtime: Path) -> dict[str, Any]:
    path = _pidfile(runtime)
    return _read_json(path) if path.is_file() else {}


def _agent_config_abs(root: Path, config: dict[str, Any]) -> Path:
    raw = Path(str(config.get("agent_config") or DEFAULT_AGENT_CONFIG_REL))
    candidate = (raw if raw.is_absolute() else root / raw).resolve()
    if not candidate.is_file():
        raise ReleaseError(f"AGENT_CONFIG_NOT_FOUND: {candidate}")
    return candidate


def _retest_config_abs(config: dict[str, Any]) -> Path | None:
    if not config.get("retest_config"):
        return None
    path = Path(str(config["retest_config"]))
    return path if path.is_absolute() else (Path(str(config.get("runtime") or "")) / path)


def _formal_command(root: Path, runtime: Path, config: dict[str, Any], profile: str) -> list[str]:
    agent_config = _agent_config_abs(root, config)
    retrieval: Path | None = None
    if config.get("retrieval_config"):
        retrieval = runtime / str(config["retrieval_config"])
    command = [
        sys.executable, "-B", str(root / "formal_server.py"),
        "--db", str(runtime / str(config["db"])),
        "--accounts", str(runtime / str(config["accounts"])),
        "--calibration", str(runtime / str(config["calibration"])),
        "--target-id", str(config.get("target_id") or "wiki_zh"),
        "--host", str(config.get("host") or DEFAULT_HOST),
        "--port", str(config["formal_port"]),
        "--profile", profile,
        "--config", str(agent_config),
        "--evidence-dir", str(runtime / (str(config["db"]) + ".evidence")),
    ]
    if retrieval is not None and retrieval.is_file():
        command += ["--retrieval-config", str(retrieval)]
    if config.get("shared_path"):
        command += ["--shared-path", str(config["shared_path"])]
    if config.get("shared_run"):
        command += ["--shared-run", str(config["shared_run"])]
    if config.get("rules_path"):
        command += ["--rules-path", str(config["rules_path"])]
    if config.get("max_rounds") is not None:
        command += ["--max-rounds", str(config["max_rounds"])]
    retest = _retest_config_abs(config)
    if retest is not None:
        command += ["--retest-config", str(retest)]
    if config.get("judge_consumer_url"):
        command += ["--judge-consumer-url", str(config["judge_consumer_url"])]
    if isinstance(config.get("session_ttl_seconds"), (int, float)):
        command += ["--session-ttl-seconds", str(config["session_ttl_seconds"])]
    return command


def _formal_url(config: dict[str, Any]) -> str:
    host = str(config.get("host") or DEFAULT_HOST)
    return f"http://{host}:{config['formal_port']}"


def cmd_start(
    root: Path, runtime: Path, *, profile: str | None = None, dry_run: bool = False,
) -> int:
    root = Path(root).resolve()
    runtime = Path(runtime).resolve()
    config = _load_config(runtime)
    _validate_layout(root)
    selected = (profile or str(config.get("profile") or "formal")).strip()
    if selected not in {"formal", "isolated"}:
        raise ReleaseError(f"PROFILE_INVALID: {selected}（支持 formal / isolated）")
    agent_config = _agent_config_abs(root, config)
    for key in ("db", "accounts", "calibration"):
        path = runtime / str(config.get(key) or "")
        if not path.is_file():
            raise ReleaseError(f"START_PRECONDITION_MISSING: {key} -> {path}")
    retrieval = runtime / str(config.get("retrieval_config") or "targets/wiki_retrieval_config.json")
    if not retrieval.is_file():
        raise ReleaseError(f"START_PRECONDITION_MISSING: retrieval_config -> {retrieval}")
    evidence_dir = runtime / (str(config["db"]) + ".evidence")
    if not evidence_dir.is_dir():
        raise ReleaseError(f"START_PRECONDITION_MISSING: evidence directory -> {evidence_dir}")
    retest = _retest_config_abs(config)
    if retest is not None and not retest.is_file():
        raise ReleaseError(f"START_PRECONDITION_MISSING: retest config -> {retest}")
    command = _formal_command(root, runtime, config, selected)
    missing_assets = _missing_assets(root)
    plan = {
        "status": "DRY_RUN",
        "mode": "formal_server",
        "root": str(root),
        "runtime": str(runtime),
        "profile": selected,
        "formal_url": _formal_url(config),
        "command": command,
        "cwd": str(root),
        "agent_config": str(agent_config),
        "retrieval_config": str(retrieval),
        "retest_config": str(retest) if retest else None,
        "assets_ready": not missing_assets,
        "missing_assets": [item["key"] for item in missing_assets],
        "dotenv_present": (root / ".env").is_file(),
        "note": (
            "dry-run 只打印将要启动的 A formal_server.py 命令；不启动进程、不写 PID、不访问网络。"
        ),
    }
    if dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    if selected == "formal" and missing_assets:
        print(json.dumps({
            "status": "START_FAILED",
            "error": "ASSETS_MISSING: 正式 profile 需要 A 资产齐备；请先运行 install.ps1 安装资产。",
            "missing_assets": [item["key"] for item in missing_assets],
            "hint": "只做本地认证冒烟可显式使用 --profile isolated（不声称 live_ready 或 G7）。",
        }, ensure_ascii=False, indent=2))
        return 2

    pids = _read_pids(runtime)
    logs = runtime / "logs"
    logs.mkdir(exist_ok=True)
    env_base = _service_env(root, config)
    started: dict[str, Any] = {}
    formal_process: subprocess.Popen | None = None
    existing = pids.get("formal") if isinstance(pids.get("formal"), dict) else None
    existing_pid = existing.get("pid") if isinstance(existing, dict) else None
    if not (isinstance(existing_pid, int) and _pid_alive(existing_pid)):
        log = (logs / "formal.log").open("ab")
        try:
            formal_process = subprocess.Popen(
                command, cwd=root, env=env_base, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        finally:
            log.close()
        started["formal"] = formal_process.pid
        pids["formal"] = {
            "pid": formal_process.pid,
            "started_at": utcnow(),
            "profile": selected,
            "command": [str(Path(command[0]).name), *command[1:]],
        }
        _write_json(_pidfile(runtime), pids)
    startup_budget = float(os.environ.get("OPENKB_CTL_STARTUP_BUDGET_S", "60") or 60)
    probe = _wait_health(
        f"{_formal_url(config)}/api/v1/health", startup_budget, formal_process,
        request_timeout=float(os.environ.get("OPENKB_CTL_HEALTH_REQUEST_TIMEOUT_S", "10") or 10),
        retry_interval=float(os.environ.get("OPENKB_CTL_HEALTH_RETRY_INTERVAL_S", "0.5") or 0.5),
        max_attempts=int(os.environ.get("OPENKB_CTL_HEALTH_MAX_ATTEMPTS", "60") or 60),
    )
    healthy = bool(probe["healthy"])
    health = probe.get("data")
    failure_kind = str(probe.get("failure_kind") or "unknown")
    live_ready = bool(health.get("live_ready")) if isinstance(health, dict) else False
    if selected == "formal" and healthy and not live_ready:
        # A formal profile must never be reported RUNNING without live readiness.
        healthy = False
        failure_kind = "not_live_ready"
    if not healthy:
        friendly = {
            "process_exited": "进程在就绪前退出（失效退出）",
            "timeout": "冷启动预算内健康请求超时（单次超时）",
            "connection": "端口未监听或连接被拒绝",
            "http_error": "健康端点返回非 200",
            "attempt_limit": "达到重试上限仍未就绪",
            "budget": "冷启动预算耗尽",
            "not_live_ready": "进程存活，但依赖能力未就绪（live_ready=false）",
        }.get(failure_kind, failure_kind)
        result = {
            "status": "START_FAILED",
            "failure_kind": failure_kind,
            "failure": friendly,
            "health_probe": probe,
            "profile": selected,
            "runtime": str(runtime),
            "formal_healthy": healthy,
            "health": health,
            "started_new": started,
            "pids": pids,
            "hint": (
                "formal profile 在缺少真实配置/令牌/探针/指标/LLM/judge_consumer 时会 fail-closed；"
                "查看 runtime/logs/formal.log；不要用虚构证据替代。"
                if selected == "formal" else
                "isolated 仅用于本地认证服务冒烟；确认端口与 runtime/logs/formal.log。"
            ),
            "formal_log_tail": (
                (logs / "formal.log").read_text(encoding="utf-8", errors="replace")[-3000:]
                if (logs / "formal.log").exists() else ""
            ),
        }
        _write_json(runtime / "last_start.json", {"at": utcnow(), **result})
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1
    _write_json(runtime / "last_start.json", {
        "at": utcnow(), "started_new": started, "pids": pids,
        "profile": selected, "formal_health": health, "health_probe": probe,
    })
    print(json.dumps({
        "status": "RUNNING",
        "root": str(root),
        "runtime": str(runtime),
        "profile": selected,
        "started_new": started,
        "formal_url": _formal_url(config),
        "formal_health": health,
        "live_ready": live_ready,
        "health_probe": probe,
        "managed_services": ["formal"],
        "note": (
            "本层只管理 formal_server.py；A 的探针/指标/目录三服务由 scripts/start_services.ps1 独立管理，"
            "不在本 runtime 的 PID/备份范围内。"
        ),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_stop(runtime: Path, force: bool) -> int:
    runtime = Path(runtime).resolve()
    _load_config(runtime)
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
    runtime = Path(runtime).resolve()
    config = _load_config(runtime)
    pids = _read_pids(runtime)
    profile = str(config.get("profile") or "formal")
    formal_status, formal_data = _http_json(f"{_formal_url(config)}/api/v1/health")
    calibration_version = None
    try:
        calibration_version = _read_json(runtime / str(config["calibration"])).get("judge_version")
    except Exception:
        calibration_version = None
    pid = pids.get("formal", {}).get("pid") if isinstance(pids.get("formal"), dict) else None
    pid_alive = isinstance(pid, int) and _pid_alive(pid)
    live_ready = bool(formal_data.get("live_ready")) if isinstance(formal_data, dict) else False
    healthy = formal_status == 200 and pid_alive
    if profile == "formal" and not live_ready:
        healthy = False
    result = {
        "status": "HEALTHY" if healthy else "UNHEALTHY",
        "runtime": str(runtime),
        "profile": profile,
        "profile_reported_by_server": formal_data.get("profile") if isinstance(formal_data, dict) else None,
        "formal_http": formal_status,
        "formal_health": formal_data,
        "live_ready": live_ready,
        "missing_capabilities": (
            formal_data.get("missing_capabilities") if isinstance(formal_data, dict) else None
        ),
        "formal_pid": pid,
        "formal_pid_alive": pid_alive,
        "target_judge_version": calibration_version,
        "pids": pids,
        "checked_at": utcnow(),
        "note": (
            "formal profile 只有在 HTTP 200、PID 存活且 live_ready=true 时才报告 HEALTHY；"
            "isolated 只表示本地认证服务可达，不代表 live 能力就绪。"
        ),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if healthy else 1


# ---------------------------------------------------------------------------
# Consistent backup v3 / restore
# ---------------------------------------------------------------------------

def _sqlite_backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)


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


def _backup_locked(root: Path, runtime: Path, config: dict[str, Any], output: Path) -> int:
    stage = output.parent / f".{output.name}.stage-{secrets.token_hex(4)}"
    stage.mkdir()
    try:
        db_name = str(config["db"])
        formal = runtime / db_name
        calibration = runtime / str(config.get("calibration", "calibration.json"))
        operations = Path(str(calibration) + ".operations.sqlite3")
        evidence_dir = runtime / (db_name + ".evidence")
        if not formal.is_file() or not calibration.is_file() or not evidence_dir.is_dir():
            raise ValueError(
                "BACKUP_REQUIRED_COMPONENT_MISSING: formal database, calibration or evidence directory"
            )
        archival = _formal_has_recovery_archive(formal)
        retest_path = _retest_config_abs(config)
        retest_cfg: dict[str, Any] | None = None
        if retest_path is not None:
            if not retest_path.is_file():
                raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: retest configuration")
            retest_cfg = _normalize_retest_config(retest_path, root)
        retest_kind = str((retest_cfg or {}).get("kind") or "http").strip()
        ledger = runtime / "retests" / "retest_ledger.sqlite3"
        if archival and retest_kind == "report_store_runner" and not ledger.is_file():
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: archived recovery has no retest ledger")
        if retest_kind == "report_store_runner" and retest_cfg is not None:
            retests_dir = Path(str(retest_cfg.get("retests_dir") or runtime / "retests")).resolve()
            if not retests_dir.is_relative_to(runtime):
                raise ValueError("BACKUP_RETEST_RETESTS_OUTSIDE_RUNTIME: 复测账本目录不在 runtime 内")

        sources: dict[str, Path] = {}
        payloads: dict[str, bytes] = {}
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

        # Runtime-owned controlled targets (retrieval config etc.) are part of
        # the consistent recovery point when they live inside the runtime.  A
        # legacy external repository target stays outside and is reported as
        # such by the restore receipt.
        target_candidates: list[Path] = []
        raw_retrieval = config.get("retrieval_config")
        if raw_retrieval:
            target_candidates.append(runtime / str(raw_retrieval))
        if isinstance(retest_cfg, dict):
            current_target = retest_cfg.get("current_version")
            if isinstance(current_target, dict) and current_target.get("path"):
                target_candidates.append(Path(str(current_target["path"])))
        seen_targets: set[Path] = set()
        for candidate in target_candidates:
            resolved = candidate.resolve()
            if resolved in seen_targets or not resolved.is_file():
                continue
            seen_targets.add(resolved)
            if resolved.is_relative_to(runtime):
                add(str(resolved.relative_to(runtime)), resolved, "target_and_operations")
        operation_ledgers: list[Path] = []
        for candidate in [operations] + [
            Path(str(path) + ".operations.sqlite3") for path in target_candidates
        ]:
            resolved = candidate.resolve()
            if resolved not in operation_ledgers and resolved.is_file() and resolved.is_relative_to(runtime):
                operation_ledgers.append(resolved)
        if _formal_requires_operations(formal) and not operation_ledgers:
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: active operations ledger")

        for name, component in (
            ("config.json", "management_state"), ("accounts.json", "management_state"),
        ):
            path = runtime / name
            if not path.is_file():
                raise ValueError(f"BACKUP_REQUIRED_COMPONENT_MISSING: {name}")
            add(name, path, component)
        audit_path = runtime / "recovery_manual_actions.json"
        if audit_path.is_file():
            add("recovery_manual_actions.json", audit_path, "management_state")
        add(db_name, formal, "formal_database", sqlite=True)
        add(str(calibration.relative_to(runtime)), calibration, "target_and_operations")
        for ledger in operation_ledgers:
            add(str(ledger.relative_to(runtime)), ledger, "target_and_operations", sqlite=True)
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
                add(str(payload.relative_to(runtime)), payload, "controlled_evidence")
            if expected and sha256_file(payload) != expected:
                raise ValueError(f"BACKUP_EVIDENCE_DIGEST_MISMATCH: {table} {payload.name}")

        retests_dir = runtime / "retests"
        if retests_dir.is_dir():
            for path in sorted(retests_dir.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    add(str(path.relative_to(runtime)), path, "retests_and_assets",
                        sqlite=path.suffix.lower() in {".sqlite", ".sqlite3", ".db"})
        if retest_cfg is not None:
            retest_arc = "runtime/recovery_assets/retest_config.json"
            payloads[retest_arc] = json.dumps(
                retest_cfg, ensure_ascii=False, indent=2,
            ).encode("utf-8")
            components["retests_and_assets"].append(retest_arc)
            if retest_kind == "report_store_runner":
                baseline = Path(str(retest_cfg.get("baseline_store") or "")).resolve()
                qa = Path(str(retest_cfg.get("qa_path") or "")).resolve()
                if not baseline.is_file() or not qa.is_file():
                    raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: retest baseline or QA material")
                add("recovery_assets/baseline_report_store.db", baseline,
                    "retests_and_assets", sqlite=True)
                add("recovery_assets/qa.jsonl", qa, "retests_and_assets")
                adapter_config = str(retest_cfg.get("adapter_config") or "").strip()
                if adapter_config:
                    adapter_path = Path(adapter_config).resolve()
                    if not adapter_path.is_file():
                        raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: retest adapter config")
                    add("recovery_assets/adapter.json", adapter_path, "retests_and_assets")
        if archival and retest_kind == "report_store_runner" and not any(
            arc.startswith("runtime/retests/requests/") and arc.endswith("/report_store.db")
            for arc in sources
        ):
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: archived retest report store")

        files: dict[str, dict[str, Any]] = {}
        databases: dict[str, str] = {}
        for arc in sorted(set(sources) | set(payloads)):
            target = stage / arc
            target.parent.mkdir(parents=True, exist_ok=True)
            if arc in payloads:
                target.write_bytes(payloads[arc])
            elif arc in sqlite_names:
                _sqlite_backup(sources[arc], target)
                _sqlite_integrity(target)
                databases[arc] = "ok"
            else:
                shutil.copy2(sources[arc], target)
            files[arc] = {"sha256": sha256_file(target), "size": target.stat().st_size}
        operation_rows = sum(
            _validate_operation_database(stage / "runtime" / str(ledger.relative_to(runtime)))
            for ledger in operation_ledgers
            if ("runtime/" + str(ledger.relative_to(runtime)).replace("\\", "/")) in files
        )
        directories = ["runtime/" + str(evidence_dir.relative_to(runtime)).replace("\\", "/")]
        if (stage / "runtime/retests").is_dir():
            directories.append("runtime/retests")
        if (stage / "runtime/recovery_assets").is_dir():
            directories.append("runtime/recovery_assets")
        for arc in directories:
            (stage / arc).mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema": BACKUP_SCHEMA,
            "layout": RUNTIME_LAYOUT,
            "created_at": utcnow(),
            "original_root": str(root.resolve()),
            "original_runtime": str(runtime.resolve()),
            "retest_config_kind": retest_kind if retest_cfg is not None else None,
            "files": files,
            "directories": sorted(set(directories)),
            "required_components": {name: sorted(values) for name, values in components.items() if values},
            "consistency": {
                "gate": "cross-process runtime mutation mutex",
                "quiescent": True,
                "database_integrity": databases,
                "operation_rows_validated": operation_rows,
                "recovery_archive_present": archival,
                "note": (
                    "SQLite backups and file copies share one writer-quiescent recovery point. "
                    "A repository-level target referenced by an http retest config is outside this runtime backup."
                ),
            },
            "omitted_shareable_note": (
                "Production backup contains runtime credentials/account passwords; do not share. "
                "Share only this redacted manifest and external digests."
            ),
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
        output.with_name(output.name + ".sha256").write_text(
            digest + "  " + output.name + "\n", encoding="utf-8",
        )
        print(json.dumps({
            "status": "BACKED_UP", "output": str(output), "sha256": digest,
            "files": len(files), "schema": BACKUP_SCHEMA, "layout": RUNTIME_LAYOUT,
            "required_components": manifest["required_components"],
            "consistency": manifest["consistency"],
            "manifest": manifest,
        }, ensure_ascii=False, indent=2))
        return 0
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def cmd_backup(root: Path, runtime: Path, output: Path, wait_seconds: float = 60.0) -> int:
    root = Path(root).resolve()
    runtime = Path(runtime).resolve()
    config = _load_config(runtime)
    output = Path(output).resolve()
    if output.is_relative_to(runtime):
        print(json.dumps({
            "status": "BACKUP_FAILED",
            "error": "output must be outside the runtime directory (backup cannot contain itself)",
        }, ensure_ascii=False))
        return 2
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        print(json.dumps({"status": "BACKUP_FAILED",
                          "error": "output already exists; refusing to overwrite an earlier backup"}))
        return 2
    _a_src(root)
    from openkb_eval.evolve.runtime_gate import RuntimeGateTimeout, mutation_gate
    try:
        with mutation_gate(runtime, timeout=wait_seconds):
            return _backup_locked(root, runtime, _load_config(runtime), output)
    except RuntimeGateTimeout:
        print(json.dumps({
            "status": "BACKUP_BUSY", "output": str(output), "retry_after_s": 2,
            "error": "另一个写入或备份正占用运行环境；未生成备份文件，请稍后重试",
        }, ensure_ascii=False))
        return 75
    except Exception as exc:
        print(json.dumps({"status": "BACKUP_FAILED", "error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False))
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


def _restore_retest_config(
    staged_runtime: Path, final_runtime: Path, root: Path, old_runtime: str, old_root: str,
) -> dict[str, Any] | None:
    """Re-anchor a backed-up retest config; returns receipt-relevant info."""
    source = staged_runtime / "recovery_assets" / "retest_config.json"
    if not source.is_file():
        return None
    cfg = _rewrite_json_paths(_read_json(source), old_runtime, str(final_runtime))
    kind = str(cfg.get("kind") or "http").strip()
    # Files are still in the staging directory while this receipt is built;
    # paths written into the restored config must point at the final location
    # to which the staged tree will be atomically renamed.
    staged_assets = staged_runtime / "recovery_assets"
    assets = final_runtime / "recovery_assets"
    info: dict[str, Any] = {
        "kind": kind,
        "config": str(final_runtime / "recovery_assets" / "retest_config.json"),
    }
    if kind == "report_store_runner":
        baseline_src = staged_assets / "baseline_report_store.db"
        qa_src = staged_assets / "qa.jsonl"
        if not baseline_src.is_file() or not qa_src.is_file():
            raise ValueError(
                "BACKUP_REQUIRED_COMPONENT_MISSING: self-contained retest baseline/QA assets"
            )
        _sqlite_integrity(baseline_src)
        cfg["baseline_store"] = str(assets / "baseline_report_store.db")
        cfg["qa_path"] = str(assets / "qa.jsonl")
        cfg["dependency_root"] = str(root.resolve())
        cfg["runner_script"] = str((root.resolve() / "scripts" / "metrics_run_adapter.py").resolve())
        if cfg.get("adapter_config"):
            adapter_src = staged_assets / "adapter.json"
            if not adapter_src.is_file():
                raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: self-contained retest adapter config")
            cfg["adapter_config"] = str(assets / "adapter.json")
        cfg["retests_dir"] = str(final_runtime / "retests")
        if "python_executable" in cfg:
            cfg["python_executable"] = sys.executable
        current = cfg.get("current_version")
        if isinstance(current, dict) and current.get("kind") == "judge_calibration":
            current["path"] = str(final_runtime / "calibration.json")
        if old_root and old_root != str(root.resolve()):
            cfg = _rewrite_json_paths(cfg, old_root, str(root.resolve()))
        info["baseline_self_contained"] = True
    else:
        if old_root and old_root != str(root.resolve()):
            cfg = _rewrite_json_paths(cfg, old_root, str(root.resolve()))
        current = cfg.get("current_version")
        target = None
        if isinstance(current, dict) and current.get("kind") == "retrieval_config":
            target = Path(str(current.get("path") or ""))
            if target.is_relative_to(final_runtime) and not target.is_file():
                raise ValueError(
                    "BACKUP_REQUIRED_COMPONENT_MISSING: runtime retrieval target was not restored"
                )
        restored_from_backup = bool(
            target is not None and target.is_relative_to(final_runtime) and target.is_file()
        )
        info["external_target"] = {
            "path": str(target) if target is not None else None,
            "restored_from_backup": restored_from_backup,
            "present_now": bool(target.is_file()) if target is not None else None,
            "note": (
                "运行目录内的检索配置已随一致性备份保存并校验还原。"
                if restored_from_backup else
                "旧版配置指向仓库级检索目标，该目标不在本 runtime 备份中；恢复仅重定位路径并在回执中标明。"
            ),
        }
    _write_json(source, cfg)
    return info


def cmd_restore(root: Path, backup: Path, target: Path) -> int:
    root = Path(root).resolve()
    backup = Path(backup).resolve()
    target = Path(target).resolve()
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
        if manifest.get("schema") in {"evalagent-release-backup/v1", "evalagent-release-backup/v2"}:
            raise ValueError(
                "LEGACY_BACKUP_LAYOUT_UNSUPPORTED: v1/v2 备份来自旧 B 发布包结构；"
                "A 统一布局只接受在本层生成的 v3 备份，不推断或改写旧包备份。"
            )
        if manifest.get("schema") != BACKUP_SCHEMA or manifest.get("layout") != RUNTIME_LAYOUT:
            raise ValueError("unsupported backup manifest schema/layout")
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
        for component, required in manifest.get("required_components", {}).items():
            if not isinstance(required, list) or any(arc not in files for arc in required):
                raise ValueError(f"BACKUP_REQUIRED_COMPONENT_MISSING: {component}")
        for relative in manifest.get("directories", []):
            if not isinstance(relative, str) or not relative.startswith("runtime/") or ".." in relative.split("/") or "\\" in relative:
                raise ValueError(f"unsafe backup directory: {relative}")
            (stage / relative).mkdir(parents=True, exist_ok=True)
        old = str(manifest["original_runtime"])
        old_root = str(manifest.get("original_root") or "")
        config_path = stage / "runtime" / "config.json"
        if not config_path.is_file():
            raise ValueError("BACKUP_REQUIRED_COMPONENT_MISSING: runtime/config.json")
        raw_config = _read_json(config_path)
        if not old_root:
            old_root = str(raw_config.get("root") or "")
        # Backup entries keep the top-level ``runtime/`` directory.  Path
        # rewrites must therefore point at the restored runtime child.
        final_runtime = target / "runtime"
        new = str(final_runtime)
        raw_config = _rewrite_json_paths(raw_config, old, new)
        raw_config["root"] = str(root.resolve())
        if raw_config.get("retest_config"):
            raw_config["retest_config"] = str(final_runtime / "recovery_assets" / "retest_config.json")
        _write_json(config_path, raw_config)
        staged_runtime = stage / "runtime"
        retest_info = _restore_retest_config(staged_runtime, final_runtime, root, old, old_root)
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
            kind = str((retest_info or {}).get("kind") or "")
            if kind == "report_store_runner":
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
            "schema": RESTORE_RECEIPT_SCHEMA, "status": "RESTORED",
            "restored_at": utcnow(), "source_backup_sha256": sha256_file(backup),
            "backup_created_at": manifest.get("created_at"), "files_verified": len(files),
            "operation_rows_validated": operation_rows,
            "controlled_evidence_payloads_verified": len(evidence_records),
            "original_runtime": old, "restored_runtime": new,
            "original_root": old_root, "release_root_used_for_code": str(root.resolve()),
            "layout": RUNTIME_LAYOUT,
            "retest": retest_info,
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
            "restored_runtime": str(target / "runtime"),
            "release_root_used_for_code": str(root.resolve()),
            "retest": retest_info,
            "receipt": receipt,
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        print(json.dumps({"status": "RESTORE_FAILED", "error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False))
        return 1


# ---------------------------------------------------------------------------
# Audited snapshot repair and account initialization (kept from B safety work)
# ---------------------------------------------------------------------------

def cmd_repair_snapshot(
    root: Path, runtime: Path, *, proposal_ref: str, request_id: str, snapshot_file: Path,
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
        _a_src(root)
        from openkb_eval.evolve.runtime_gate import RuntimeGateTimeout, mutation_gate
        from openkb_eval.judge.calibration import calibration_from_dict, calibration_to_dict
        config = _load_config(Path(runtime).resolve())
        runtime = Path(runtime).resolve()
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
        print(json.dumps({"status": "SNAPSHOT_REPAIR_REJECTED", "error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False))
        return 2


def cmd_init_accounts(runtime: Path, force: bool) -> int:
    runtime = Path(runtime).resolve()
    _load_config(runtime)
    path = runtime / "accounts.json"
    if path.exists() and not force:
        print("accounts.json already exists; use -Force to replace")
        return 2
    _write_json(path, _new_accounts())
    print(f"initialized {path} with two server-side accounts; credentials are not printed")
    return 0


# ---------------------------------------------------------------------------
# Doctor: A layout, interpreter/venv, modules, assets
# ---------------------------------------------------------------------------

def _module_path(name: str) -> str | None:
    try:
        module = __import__(name)
        return str(Path(getattr(module, "__file__", "")).resolve())
    except Exception:
        return None


def cmd_doctor(root: Path, runtime: Path | None) -> int:
    root = Path(root).resolve()
    layout = _layout(root)
    missing = _missing_layout(root)
    missing_assets = _missing_assets(root)
    _a_src(root)
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    core_names = ("openkb_eval", "fastapi", "uvicorn", "httpx", "pydantic", "yaml", "jsonschema", "openkb")
    modules: dict[str, str | None] = {}
    errors: dict[str, str] = {}
    for name in core_names:
        path = _module_path(name)
        modules[name] = path
        if path is None:
            try:
                __import__(name)
            except Exception as exc:
                errors[name] = f"{type(exc).__name__}: {exc}"
    probe_module = modules.get("openkb")
    first_party = {name: path for name, path in modules.items() if name in {"openkb_eval", "openkb"} and path}
    first_party_ok = (
        bool(modules.get("openkb_eval"))
        and Path(str(modules["openkb_eval"])).is_relative_to(root)
        and bool(probe_module)
        and Path(str(probe_module)).is_relative_to(root)
    )
    interpreter_roots = {Path(sys.prefix).resolve(), Path(sys.executable).resolve().parent.parent}
    confinement_ok = first_party_ok
    for name, raw in modules.items():
        if not raw or name in {"openkb_eval", "openkb"}:
            continue
        path = Path(raw).resolve()
        if not (path.is_relative_to(root) or any(path.is_relative_to(prefix) for prefix in interpreter_roots)):
            confinement_ok = False
    optional: dict[str, Any] = {}
    try:
        import importlib.util
        for name in ("llama_index", "sentence_transformers"):
            optional[name] = {"installed": importlib.util.find_spec(name) is not None}
        llama_spec = importlib.util.find_spec("openkb_llama")
        optional["openkb_llama"] = {
            "found": llama_spec is not None,
            "path": str(Path(llama_spec.origin).resolve()) if llama_spec and llama_spec.origin else None,
            "missing_dependencies": [] if optional["llama_index"]["installed"] else ["llama_index"],
        }
    except Exception as exc:
        optional["error"] = f"{type(exc).__name__}: {exc}"
    venv_python = layout["venv_python"]
    running_inside_venv = False
    try:
        running_inside_venv = Path(sys.executable).resolve() == venv_python.resolve()
    except Exception:
        running_inside_venv = False
    clean_imports_ok = not errors and first_party_ok
    runtime_summary: dict[str, Any] | None = None
    if runtime is not None:
        runtime = Path(runtime).resolve()
        try:
            cfg = _load_config(runtime)
            runtime_summary = {
                "initialized": True,
                "profile": cfg.get("profile"),
                "formal_port": cfg.get("formal_port"),
                "config_root": cfg.get("root"),
                "db_exists": (runtime / str(cfg.get("db") or "")).is_file(),
                "accounts_exists": (runtime / str(cfg.get("accounts") or "")).is_file(),
                "calibration_exists": (runtime / str(cfg.get("calibration") or "")).is_file(),
                "retrieval_target_exists": (
                    runtime / str(cfg.get("retrieval_config") or "targets/wiki_retrieval_config.json")
                ).is_file(),
                "retest_config_exists": bool(
                    _retest_config_abs(cfg) and _retest_config_abs(cfg).is_file()
                ),
            }
        except Exception as exc:
            runtime_summary = {"initialized": False, "error": f"{type(exc).__name__}: {exc}"}
    result = {
        "schema": "evalagent-release-doctor/v2",
        "layout_name": RUNTIME_LAYOUT,
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        "root": str(root),
        "runtime": str(runtime) if runtime is not None else None,
        "venv": {
            "path": str(layout["venv"]),
            "python": str(venv_python),
            "exists": layout["venv"].is_dir(),
            "python_exists": venv_python.is_file(),
            "running_inside": running_inside_venv,
        },
        "layout": {key: str(path) for key, path in layout.items()},
        "layout_ok": not missing,
        "layout_missing": missing,
        "assets_ready": not missing_assets,
        "assets_missing": missing_assets,
        "agent_modules": {name: path for name, path in modules.items() if path},
        "import_errors": errors,
        "probe_module": probe_module,
        "first_party_under_root": first_party_ok,
        "clean_imports_ok": clean_imports_ok,
        "all_modules_under_root_or_venv": confinement_ok,
        "optional_stack": optional,
        "runtime_summary": runtime_summary,
        "resolved_entrypoints": {
            "formal_server": str(layout["formal_server"]),
            "serve_agent": str(layout["serve_agent"]),
            "start_agent": str(layout["start_agent"]),
            "start_services": str(layout["start_services"]),
            "install_assets": str(layout["install_assets"]),
            "agent_config": str(layout["agent_config"]),
        },
        "notes": [
            "A 统一布局：代码来自仓库根与 src/，不依赖旧包目录或开发 PYTHONPATH。",
            "openkb_llama/llama_index 为 A 探针链路可选依赖；缺失时只影响 scripts/start_services.ps1 的真实探针服务，"
            "不伪装为已就绪，也不阻止 formal_server isolated 冒烟。",
        ],
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if (not missing and clean_imports_ok and confinement_ok) else 1


def cmd_baseline_check(root: Path, runtime: Path | None) -> int:
    """Qualify the configured retest baseline and write an audit receipt."""
    root = Path(root).resolve()
    runtime = Path(runtime or _runtime_path(root, None)).resolve()
    config = _load_config(runtime)
    retest = _retest_config_abs(config)
    if retest is None or not retest.is_file():
        print(json.dumps({
            "status": "NO_RETEST_CONFIG", "runtime": str(runtime),
            "error": "runtime 未配置恢复复测基线；无法证明正式复测/归档资格",
        }, ensure_ascii=False, indent=2))
        return 2
    _a_src(root)
    from openkb_eval.evolve.baseline_precheck import qualify_configured_baseline

    audit = runtime / "baseline_qualification.json"
    report = qualify_configured_baseline(retest, audit_path=audit)
    print(json.dumps({
        "status": "QUALIFIED" if report.get("qualified") else "BASELINE_NOT_QUALIFIED",
        "qualified": bool(report.get("qualified")),
        "runtime": str(runtime),
        "retest_config": str(retest),
        "kind": report.get("kind"),
        "selected": report.get("selected"),
        "reportability": report.get("reportability"),
        "lamp_eligibility": report.get("lamp_eligibility"),
        "reasons": report.get("reasons") or [],
        "unresolved_contracts": report.get("unresolved_contracts") or [],
        "audit": str(audit),
    }, ensure_ascii=False, indent=2))
    return 0 if report.get("qualified") else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release/control.py",
        description=(
            "EvalAgent release 可选隔离运维层（A 统一布局）。默认 --root 为仓库根；"
            "只管理 runtime 内的 formal_server.py 生命周期、备份与恢复；不改变 A 默认入口。"
        ),
    )
    parser.add_argument("--root", type=Path, default=ROOT,
                        help="A 统一仓库根（含 formal_server.py、scripts/、src/；默认自动取本文件上两级）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="创建空 formal runtime（不 seed 验收夹具）")
    p_init.add_argument("--runtime", type=Path, default=None,
                        help="运行目录（默认 <root>/release/runtime）")
    p_init.add_argument("--formal-port", type=int, default=None,
                        help="formal_server 端口；默认自动分配空闲回环端口并写入 config.json")
    p_init.add_argument("--profile", choices=("formal", "isolated"), default="formal",
                        help="formal（默认，启动时 fail-closed 校验 live 能力）或 isolated（仅本地认证冒烟）")
    p_init.add_argument("--acceptance-mode", choices=("formal", "isolated"), default="formal",
                        help="formal=空业务库（唯一支持）；isolated=旧 W5 夹具，明确拒绝且不 seed")
    p_init.add_argument("--agent-config", type=Path, default=None,
                        help="A 仓库根内的 agent YAML（默认 data/wiki_e2e/agent.yaml）")
    p_init.add_argument("--retest-config", type=Path, default=None,
                        help="显式恢复复测配置；默认自动使用 config/retest.json（若存在）")
    p_init.add_argument("--no-retest-config", action="store_true",
                        help="不装配恢复复测（撤销后如实 NOT_CONFIGURED）")
    p_init.add_argument("--judge-consumer-url", default=None,
                        help="formal profile 的裁判校准消费端 URL（仅记录，不探测）")
    p_init.add_argument("--shared-path", type=Path, default=None,
                        help="真实共享输入库路径（覆盖 agent 配置并由 formal_server 显式绑定）")
    p_init.add_argument("--shared-run", default=None,
                        help="真实共享输入锚点 RUN 编号（覆盖 agent 配置 history.run_code）")
    p_init.add_argument("--max-rounds", type=int, default=None,
                        help="真实五阶段最大补查轮次（默认 3）")
    p_init.add_argument("--fresh", action="store_true", help="显式清空已有本层 runtime 后重建")
    p_init.add_argument("--dry-run", action="store_true", help="只校验布局并打印初始化计划，不写文件")

    p_start = sub.add_parser("start", help="启动 A 根 formal_server.py（默认 formal profile）")
    p_start.add_argument("--runtime", type=Path, default=None)
    p_start.add_argument("--profile", choices=("formal", "isolated"), default=None,
                         help="覆盖 runtime 中的 profile；默认取 init 记录（formal）")
    p_start.add_argument("--dry-run", action="store_true", help="只打印将启动的 formal_server.py 命令，不启动进程")

    p_stop = sub.add_parser("stop", help="停止本层记录的 formal_server 进程")
    p_stop.add_argument("--runtime", type=Path, default=None)
    p_stop.add_argument("--force", action="store_true", help="taskkill /T /F（仅用于恢复性测试）")

    p_health = sub.add_parser("health", help="检查 formal 服务 HTTP 健康、PID 与 live_ready")
    p_health.add_argument("--runtime", type=Path, default=None)

    p_backup = sub.add_parser("backup", help="生成一致性 runtime 备份 v3（含运行凭据，勿外传）")
    p_backup.add_argument("--runtime", type=Path, default=None)
    p_backup.add_argument("--output", type=Path, required=True, help="备份 zip 输出路径（必须不存在且在 runtime 外）")
    p_backup.add_argument("--wait-seconds", type=float, default=60.0,
                          help="等待 runtime 写入互斥量的预算；超时返回 BACKUP_BUSY(75)")

    p_restore = sub.add_parser("restore", help="预检并恢复 v3 备份到空目标目录")
    p_restore.add_argument("--backup", type=Path, required=True)
    p_restore.add_argument("--target", type=Path, required=True,
                           help="恢复目标根（不存在或空）；runtime 位于 <target>/runtime")

    p_repair = sub.add_parser("repair-snapshot", help="经审计地修复损坏的受控恢复快照（不改目标、不造回执）")
    p_repair.add_argument("--runtime", type=Path, default=None)
    p_repair.add_argument("--proposal-ref", required=True)
    p_repair.add_argument("--request-id", required=True)
    p_repair.add_argument("--snapshot-file", type=Path, required=True)
    p_repair.add_argument("--operator", required=True)
    p_repair.add_argument("--reason", required=True)
    p_repair.add_argument("--wait-seconds", type=float, default=10.0)

    p_acc = sub.add_parser("init-accounts", help="重新生成 runtime 服务端账号（不打印密码）")
    p_acc.add_argument("--runtime", type=Path, default=None)
    p_acc.add_argument("--force", action="store_true")

    p_doc = sub.add_parser("doctor", help="检查 A 统一布局、venv/解释器、模块来源与资产")
    p_doc.add_argument("--runtime", type=Path, default=None)

    p_base = sub.add_parser("baseline-check", help="校验 runtime 配置的正式复测基线并留痕")
    p_base.add_argument("--runtime", type=Path, default=None)

    # Wrappers may pass --root after the subcommand; accept both placements.
    for child in (p_init, p_start, p_stop, p_health, p_backup, p_restore, p_repair, p_acc, p_doc, p_base):
        child.add_argument("--root", type=Path, default=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    runtime = getattr(args, "runtime", None)
    runtime_path = _runtime_path(root, runtime) if args.command != "restore" else None
    try:
        if args.command == "init":
            return cmd_init(
                root, runtime_path, args.formal_port, profile=args.profile,
                acceptance_mode=args.acceptance_mode, agent_config=args.agent_config,
                retest_config=args.retest_config, no_retest_config=args.no_retest_config,
                judge_consumer_url=args.judge_consumer_url, fresh=args.fresh, dry_run=args.dry_run,
                shared_path=args.shared_path, shared_run=args.shared_run, max_rounds=args.max_rounds,
            )
        if args.command == "start":
            return cmd_start(root, runtime_path, profile=args.profile, dry_run=args.dry_run)
        if args.command == "stop":
            return cmd_stop(runtime_path, args.force)
        if args.command == "health":
            return cmd_health(runtime_path)
        if args.command == "backup":
            return cmd_backup(root, runtime_path, args.output, args.wait_seconds)
        if args.command == "restore":
            return cmd_restore(root, args.backup, args.target)
        if args.command == "repair-snapshot":
            return cmd_repair_snapshot(
                root, runtime_path, proposal_ref=args.proposal_ref, request_id=args.request_id,
                snapshot_file=args.snapshot_file.resolve(), operator=args.operator,
                reason=args.reason, wait_seconds=args.wait_seconds,
            )
        if args.command == "init-accounts":
            return cmd_init_accounts(runtime_path, args.force)
        if args.command == "doctor":
            return cmd_doctor(root, runtime_path)
        if args.command == "baseline-check":
            return cmd_baseline_check(root, runtime_path)
        return 2
    except (ReleaseError, FileNotFoundError, ValueError, OSError) as exc:
        print(json.dumps({
            "status": "ERROR",
            "command": args.command,
            "error": f"{type(exc).__name__}: {exc}",
        }, ensure_ascii=False, indent=2))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
