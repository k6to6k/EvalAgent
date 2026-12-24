#!/usr/bin/env python
"""F6｜05-P02 探针 SDK 与稳定性：真实本地探针实跑取证脚本。

只在 127.0.0.1 的独立端口上运行，不访问 8110 / 任何远端 / FastGPT，也不执行
inject / rollback 等写探针（无真实数据注入或清理）。默认全部探针调用为只读：
capability / query / retrieve / audit。

实际链路（全部为本机真实进程 + 真实 HTTP）：

  OpenKBAdapter / ProbeTransport（候选仓 SDK，真实 HTTP）
      ├─> 127.0.0.1:8130  openkb_llama（真实 Wiki 语料 + bge-base-zh-v1.5 嵌入）
      ├─> 127.0.0.1:8132  F6 本地故障代理（仅注入 502/401/403/延迟/断连）
      └─> 127.0.0.1:8131  probe_service（B 侧入口，包装真实 llama）
          127.0.0.1:8133  probe_service（故障组入口，上游经故障代理）

运行示例（在候选仓库根目录）：

  python -B scripts/acceptance/f6_probe_sdk_stability.py \
    --assets D:/path/to/assets-root \
    --evidence-dir D:/path/to/evidence/f6

`--assets` 目录需包含 `kb/wiki_zh/{meta,chunks,docs,qa,vectors}` 与
`models/bge-base-zh-v1.5/`（运行时数据不随仓库分发，来源与哈希写入证据）。
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

REPO = Path(__file__).resolve().parents[2]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from openkb_eval import __version__ as SDK_VERSION  # noqa: E402
from openkb_eval.adapters.reference.openkb import OpenKBAdapter  # noqa: E402
from openkb_eval.core.errors import ProbeError  # noqa: E402
from openkb_eval.probes.transport import RetryPolicy, TimeoutMatrix  # noqa: E402

TZ_UTC8 = timezone(timedelta(hours=8))
TZ_NAME = "Asia/Shanghai (UTC+8)"
PROBE_SCOPES = ["corpus_stats", "embedding_version", "changelog", "capability"]
QUESTIONS = [
    "古畑奈和在综艺节目现场示范后获得哪些资深艺人的好评？",
    "哪条铁路于1846年建成通车并途经沙托兰？",
    "伊尔斯·科赫被指控谋杀哪种犯人并剥下人皮做纪念品？",
    "黄岩在哪一年出任中共淮南区党委委员？",
]


def now8() -> datetime:
    return datetime.now(TZ_UTC8)


def iso8(dt: datetime | None = None) -> str:
    return (dt or now8()).isoformat(timespec="milliseconds")


def iso_utc(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(
        timespec="milliseconds"
    )


def token_fp(token: str) -> str:
    if not token:
        return "empty"
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def http_json(url: str, timeout: float = 2.0) -> Any:
    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.json()


# ---------------------------------------------------------------- 本地进程
class ManagedProcess:
    def __init__(self, name: str, cmd: list[str], *, cwd: Path, env: dict[str, str],
                 log_path: Path) -> None:
        self.name = name
        self.cmd = cmd
        self.cwd = cwd
        self.env = env
        self.log_path = log_path
        self.proc: subprocess.Popen[bytes] | None = None
        self.pid: int | None = None
        self._log = None

    def start(self) -> dict[str, Any]:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = self.log_path.open("ab", buffering=0)
        started = time.perf_counter()
        self.proc = subprocess.Popen(
            self.cmd, cwd=str(self.cwd), env=self.env, stdout=self._log,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
        self.pid = self.proc.pid
        return {
            "event": "process_started", "name": self.name, "pid": self.pid,
            "at_utc8": iso8(), "at_utc": iso_utc(), "cmd": self.cmd,
            "cwd": str(self.cwd), "log_path": str(self.log_path),
        }

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self, *, reason: str = "script_shutdown") -> dict[str, Any]:
        if self.proc is None:
            return {"event": "process_stop_skipped", "name": self.name, "reason": "not_started"}
        pid = self.pid
        started = time.perf_counter()
        alive_before = self.proc.poll() is None
        if alive_before:
            # Windows TerminateProcess：这是本次脚本主动停止的返回码，不等同于历史 exit 139。
            self.proc.terminate()
            try:
                rc = self.proc.wait(timeout=10)
                method = "terminate"
            except subprocess.TimeoutExpired:
                self.proc.kill()
                rc = self.proc.wait(timeout=10)
                method = "kill"
        else:
            rc = self.proc.returncode
            method = "already_exited"
        duration_ms = int((time.perf_counter() - started) * 1000)
        if self._log is not None:
            self._log.close()
            self._log = None
        self.proc = None
        return {
            "event": "process_stopped", "name": self.name, "pid": pid,
            "at_utc8": iso8(), "at_utc": iso_utc(), "alive_before": alive_before,
            "method": method, "returncode": rc, "duration_ms": duration_ms,
            "reason": reason,
            "note": "本地主动终止的返回码；不是历史 PROBE_EXIT=139 的复现或根因证据",
        }


def wait_health(url: str, proc: ManagedProcess, timeout_s: float) -> dict[str, Any]:
    started = time.perf_counter()
    last_error = ""
    while time.perf_counter() - started < timeout_s:
        if not proc.alive():
            raise RuntimeError(f"{proc.name} 提前退出，returncode={proc.proc.returncode if proc.proc else None}")
        try:
            payload = http_json(url, timeout=2.0)
            return {
                "ok": True, "url": url, "wait_s": round(time.perf_counter() - started, 2),
                "payload": payload, "at_utc8": iso8(),
            }
        except Exception as exc:  # noqa: BLE001 - 进程启动等待
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.4)
    raise RuntimeError(f"{proc.name} 健康检查超时 {timeout_s}s：{last_error}")


# ---------------------------------------------------------------- 本地故障代理
class ProxyState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.mode = "pass"
        self.status = 502
        self.remaining = 0
        self.delay_ms = 0
        self.seq = 0
        self.requests: list[dict[str, Any]] = []

    def set_fault(self, *, mode: str, status: int = 502, remaining: int = 0,
                  delay_ms: int = 0) -> None:
        with self.lock:
            self.mode = mode
            self.status = status
            self.remaining = remaining
            self.delay_ms = delay_ms

    def clear(self) -> None:
        self.set_fault(mode="pass", remaining=0)

    def _begin(self, path: str, method: str) -> tuple[int, str, int, int | None]:
        with self.lock:
            self.seq += 1
            seq = self.seq
            mode, delay_ms, status = self.mode, self.delay_ms, None
            if self.mode == "pass":
                mode, delay_ms = "pass", 0
            elif self.remaining == 0:
                mode, delay_ms = "pass", 0
            else:
                if self.remaining > 0:
                    self.remaining -= 1
                    if self.remaining == 0:
                        self.mode = "pass"
                if mode == "status":
                    status = self.status
            self.requests.append({
                "seq": seq, "at_utc8": iso8(), "method": method, "path": path,
                "injected_mode": mode, "injected_status": status,
                "injected_delay_ms": delay_ms,
            })
            return seq, mode, delay_ms, status

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {"seq": self.seq, "requests": list(self.requests)}


def make_proxy_handler(state: ProxyState, upstream: str) -> type[BaseHTTPRequestHandler]:
    skip_headers = {"host", "content-length", "connection", "transfer-encoding",
                    "content-encoding", "keep-alive"}

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            _seq, mode, delay_ms, status = state._begin(self.path, self.command)
            if mode == "drop":
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    self.connection.close()
                except OSError:
                    pass
                return
            if mode == "delay" and delay_ms:
                time.sleep(delay_ms / 1000.0)
            if mode == "status" and status is not None:
                payload = json.dumps({"detail": "f6 local fault proxy injected status",
                                      "injected_status": status}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            try:
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in skip_headers}
                with httpx.Client(timeout=30.0, trust_env=False) as client:
                    resp = client.request(self.command, f"{upstream}{self.path}",
                                          content=body, headers=headers)
                self.send_response(resp.status_code)
                for key, value in resp.headers.items():
                    if key.lower() not in skip_headers:
                        self.send_header(key, value)
                self.send_header("Content-Length", str(len(resp.content)))
                self.end_headers()
                try:
                    self.wfile.write(resp.content)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            except Exception as exc:  # noqa: BLE001 - 代理向上游失败
                payload = json.dumps({"detail": f"f6 proxy upstream error: {exc}"}).encode()
                try:
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass

        do_GET = _handle
        do_POST = _handle
        do_PUT = _handle
        do_DELETE = _handle

        def log_message(self, *args: Any) -> None:
            return

    return Handler


# ---------------------------------------------------------------- 调用记录
class Recorder:
    def __init__(self, *, task_id: str, batch_id: str, proxy: ProxyState) -> None:
        self.task_id = task_id
        self.batch_id = batch_id
        self.proxy = proxy
        self.calls: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []

    def event(self, kind: str, **payload: Any) -> dict[str, Any]:
        rec = {"seq": len(self.events) + 1, "event": kind, "at_utc8": iso8(),
               "at_utc": iso_utc(), **payload}
        self.events.append(rec)
        return rec

    def call(
        self,
        *,
        group: str,
        layer: str,
        probe: str,
        expected: str,
        request: str,
        fn: Callable[[], dict[str, Any]],
        adapter: OpenKBAdapter | None = None,
        proxy_used: bool = False,
    ) -> dict[str, Any]:
        seq = len(self.calls) + 1
        t0 = time.perf_counter()
        started8 = iso8()
        started_utc = iso_utc()
        proxy_before = self.proxy.snapshot()["seq"] if proxy_used else None
        transport = adapter.transport if adapter is not None else None
        stats_before = transport.stats() if transport is not None else None
        ok = False
        details: dict[str, Any] = {}
        error: dict[str, Any] | None = None
        try:
            details = fn() or {}
            ok = True
        except ProbeError as exc:
            error = {
                "type": type(exc).__name__, "code": getattr(exc, "code", None),
                "symbol": getattr(exc, "symbol", None),
                "retryable": getattr(exc, "retryable", None),
                "kind": getattr(exc, "kind", ""),
                "message": str(exc)[:300],
                "request_id": getattr(exc, "request_id", ""),
            }
        except Exception as exc:  # noqa: BLE001 - 记录非预期异常
            error = {"type": type(exc).__name__, "code": None, "retryable": None,
                     "message": str(exc)[:300]}
        duration_ms = int((time.perf_counter() - t0) * 1000)
        stats_after = transport.stats() if transport is not None else None
        last_call = transport.call_log[-1] if transport and transport.call_log else None
        proxy_delta = None
        proxy_seqs: list[int] = []
        if proxy_used:
            snap = self.proxy.snapshot()
            proxy_delta = snap["seq"] - (proxy_before or 0)
            proxy_seqs = list(range((proxy_before or 0) + 1, snap["seq"] + 1))
        delta = None
        if stats_before is not None and stats_after is not None:
            delta = {
                "calls": stats_after["calls"] - stats_before["calls"],
                "retries": stats_after["retries"] - stats_before["retries"],
                "failures": stats_after["failures"] - stats_before["failures"],
            }
        if expected == "success":
            met = ok
        elif expected.startswith("error:"):
            met = (not ok) and error is not None and str(error.get("code")) == expected.split(":", 1)[1]
        else:
            met = False
        call = {
            "seq": seq, "task_id": self.task_id, "batch_id": self.batch_id,
            "group": group, "layer": layer, "probe": probe, "request": request,
            "expected": expected, "met_expectation": met,
            "started_at_utc8": started8, "started_at_utc": started_utc,
            "duration_ms": duration_ms, "ok": ok,
            "details": details, "error": error,
            "outer_sdk": {
                "adapter": "openkb_eval.adapters.reference.openkb.OpenKBAdapter",
                "sdk_version": SDK_VERSION,
                "attempts": last_call.get("attempts") if last_call else None,
                "request_id": (error or {}).get("request_id")
                or (last_call.get("request_id") if last_call else None),
                "transport_retries": delta["retries"] if delta else None,
                "transport_calls": delta["calls"] if delta else None,
                "transport_failures": delta["failures"] if delta else None,
                "transport_stats_cumulative": stats_after,
            },
            "proxy_used": proxy_used, "proxy_request_seq": proxy_seqs,
            "proxy_request_count": proxy_delta,
            "server_correlation": {
                "trace_id": details.get("trace_id") or (error or {}).get("request_id") or "",
                "kb_echo": details.get("kb") or details.get("corpus_kb") or "",
                "probe_version": details.get("probe_version", ""),
                "proxy_request_seq": proxy_seqs,
            },
        }
        self.calls.append(call)
        return call


# ---------------------------------------------------------------- 证据辅助
def summarize(calls: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for group in dict.fromkeys(c["group"] for c in calls):
        rows = [c for c in calls if c["group"] == group]
        durations = sorted(c["duration_ms"] for c in rows)
        ok_count = sum(1 for c in rows if c["ok"])
        out[group] = {
            "calls": len(rows), "ok": ok_count, "failed": len(rows) - ok_count,
            "expected_met": sum(1 for c in rows if c["met_expectation"]),
            "duration_ms_total": sum(durations),
            "duration_ms_min": durations[0] if durations else None,
            "duration_ms_median": round(statistics.median(durations), 1) if durations else None,
            "duration_ms_p95": durations[max(0, int(round(0.95 * (len(durations) - 1))))]
            if durations else None,
            "duration_ms_max": durations[-1] if durations else None,
            "outcomes": [
                {
                    "seq": c["seq"], "probe": c["probe"], "expected": c["expected"],
                    "met": c["met_expectation"], "ok": c["ok"],
                    "duration_ms": c["duration_ms"],
                    "error": (c["error"] or {}).get("code"),
                    "outer_attempts": c["outer_sdk"]["attempts"],
                    "outer_retries": c["outer_sdk"]["transport_retries"],
                    "proxy_requests": c["proxy_request_count"],
                }
                for c in rows
            ],
        }
    return out


def environment_info(assets: Path, args: argparse.Namespace, probe_token: str,
                     service_token: str) -> dict[str, Any]:
    git_head = ""
    git_branch = ""
    try:
        git_head = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True,
            text=True, timeout=15,
        ).stdout.strip()
        git_branch = subprocess.run(
            ["git", "-C", str(REPO), "branch", "--show-current"], capture_output=True,
            text=True, timeout=15,
        ).stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    f6_files = ["openkb/dashboard.py", "tests/unit/test_adapter_probe.py",
                "tests/unit/test_adapter_probe_safety.py",
                "scripts/acceptance/f6_probe_sdk_stability.py"]
    f6_status = {}
    for rel in f6_files:
        path = REPO / rel
        f6_status[rel] = {
            "exists": path.is_file(),
            "sha256": sha256_file(path) if path.is_file() else None,
        }
    kb_meta = yaml.safe_load((assets / "kb" / "wiki_zh" / "meta.json").read_text(encoding="utf-8"))
    asset_files = ["kb/wiki_zh/meta.json", "kb/wiki_zh/chunks.jsonl",
                   "kb/wiki_zh/qa.jsonl", "kb/wiki_zh/vectors.npy",
                   "models/bge-base-zh-v1.5/config.json",
                   "models/bge-base-zh-v1.5/pytorch_model.bin"]
    asset_hashes = {}
    for rel in asset_files:
        p = assets / rel
        asset_hashes[rel] = {
            "exists": p.is_file(), "bytes": p.stat().st_size if p.is_file() else None,
            "sha256": sha256_file(p) if p.is_file() and p.stat().st_size <= 64 * 1024 * 1024
            else None,
        }
    return {
        "generated_at_utc8": iso8(), "timezone": TZ_NAME,
        "candidate_repo": str(REPO), "candidate_git_head": git_head,
        "candidate_git_branch": git_branch,
        "candidate_note": "按任务要求不提交；仓库处于共享候选工作树，当前含 F6 未提交改动及其他并行任务改动",
        "f6_files_sha256": f6_status,
        "platform": platform.platform(), "python": sys.version.split()[0],
        "python_executable": sys.executable, "logical_cpus": os.cpu_count(),
        "packages": {name: pkg_version(name) for name in
                     ("httpx", "fastapi", "uvicorn", "pydantic", "PyYAML",
                      "llama-index-core", "llama-index-embeddings-huggingface",
                      "sentence-transformers", "torch", "faiss-cpu", "numpy")},
        "sdk_version": SDK_VERSION,
        "versions_declared": {"sdk": SDK_VERSION, "probe_protocol": "1.0.0"},
        "local_ports": {"llama_probe": args.llama_port, "b_entry": args.b_entry_port,
                        "fault_proxy": args.fault_proxy_port,
                        "b_entry_fault": args.fault_entry_port},
        "assets": {
            "root": str(assets), "provenance": "本地历史 Wiki 资产副本（不在候选仓库内，运行时只读）",
            "kb": "wiki_zh", "n_docs": kb_meta.get("n_docs"),
            "n_chunks": kb_meta.get("n_chunks"), "n_qa": kb_meta.get("n_qa"),
            "embed_model": "bge-base-zh-v1.5", "embedding_dim": kb_meta.get("embedding_dim"),
            "meta_created_at": kb_meta.get("created_at"), "hashes": asset_hashes,
        },
        "tokens": {
            "probe_token_fingerprint": token_fp(probe_token),
            "service_token_fingerprint": token_fp(service_token),
            "note": "令牌为本地一次性占位值，不写入证据；仅记录指纹",
        },
        "safety": {
            "only_loopback": True, "no_8110": True, "no_remote": True,
            "no_fastgpt": True, "no_inject_or_rollback": True,
            "write_probes_called": [],
            "note": "全部调用为本机 127.0.0.1 独立端口上的只读探针；未调用 8110/远端，未注入或清理任何真实数据",
        },
    }


def build_runtime_configs(evidence_dir: Path, args: argparse.Namespace) -> tuple[Path, Path]:
    runtime = evidence_dir / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    source = yaml.safe_load((REPO / "config" / "adapter.openkb_probe.local.yaml").read_text(
        encoding="utf-8"))
    direct = yaml.safe_load(yaml.safe_dump(source, allow_unicode=True))
    direct["base_url"] = f"http://127.0.0.1:{args.llama_port}"
    direct["timeouts"] = {"query_ms": 30000, "retrieve_ms": 10000, "audit_ms": 30000}
    direct["retry"] = {"max_retries": 2, "base_delays": [0.2, 0.5], "jitter": 0.0}
    fault = yaml.safe_load(yaml.safe_dump(source, allow_unicode=True))
    fault["base_url"] = f"http://127.0.0.1:{args.fault_proxy_port}"
    fault["timeouts"] = {"query_ms": 5000, "retrieve_ms": 1500, "audit_ms": 5000}
    fault["retry"] = {"max_retries": 2, "base_delays": [0.2, 0.5], "jitter": 0.0}
    direct_path = runtime / "adapter.f6.direct.yaml"
    fault_path = runtime / "adapter.f6.fault.yaml"
    direct_path.write_text(yaml.safe_dump(direct, allow_unicode=True, sort_keys=False),
                           encoding="utf-8")
    fault_path.write_text(yaml.safe_dump(fault, allow_unicode=True, sort_keys=False),
                          encoding="utf-8")
    return direct_path, fault_path


def read_llama_token() -> str:
    cfg = yaml.safe_load((REPO / "config.yaml").read_text(encoding="utf-8")) or {}
    return str((cfg.get("probe") or {}).get("token") or "")


def run(args: argparse.Namespace) -> int:
    evidence_dir = args.evidence_dir.resolve()
    logs = evidence_dir / "logs"
    for sub in ("logs", "runtime", "evidence"):
        (evidence_dir / sub).mkdir(parents=True, exist_ok=True)
    assets = args.assets.resolve()
    for rel in ("kb/wiki_zh/meta.json", "kb/wiki_zh/chunks.jsonl",
                "models/bge-base-zh-v1.5/config.json"):
        if not (assets / rel).is_file():
            raise SystemExit(f"资产不完整，缺少 {assets / rel}")
    for port in (args.llama_port, args.b_entry_port, args.fault_proxy_port,
                 args.fault_entry_port):
        if not port_free(port):
            raise SystemExit(f"端口 {port} 已被占用；本脚本只操作自己启动的隔离端口，不接管/强停未知进程")

    run_id = "f6local-" + now8().strftime("%Y%m%dT%H%M%S")
    task_id = f"local-task-{run_id}"
    batch_id = f"local-batch-{run_id}"
    probe_token = read_llama_token()
    service_token = os.environ.get("F6_LOCAL_SERVICE_TOKEN", "f6-local-service-token")
    proxy_state = ProxyState()
    recorder = Recorder(task_id=task_id, batch_id=batch_id, proxy=proxy_state)
    env_info = environment_info(assets, args, probe_token, service_token)
    env_info["run_id"] = run_id
    env_info["task_id"] = task_id
    env_info["batch_id"] = batch_id
    env_info["ids_note"] = (
        "task_id/batch_id 是本次隔离本地实跑自建的关联标识；本地无 FastGPT 任务/批次，"
        "不复用也不伪造任何真实 FastGPT/Task/Batch ID"
    )
    direct_cfg, fault_cfg = build_runtime_configs(evidence_dir, args)

    base_env = os.environ.copy()
    base_env.update({
        "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(REPO / "src"),
        "OPENKB_CHANGELOG_DIR": str(evidence_dir / "runtime" / "changelog"),
    })
    llama = ManagedProcess(
        "local_llama_probe",
        [sys.executable, "-u", "-m", "openkb_llama",
         "--corpus", str(assets / "kb" / "wiki_zh"),
         "--embed-model", str(assets / "models" / "bge-base-zh-v1.5"),
         "--name", "wiki_zh", "--port", str(args.llama_port)],
        cwd=REPO, env=base_env, log_path=logs / "llama_probe.log",
    )
    b_env = dict(base_env)
    b_env.update({
        "OPENKB_EVAL_PROBE_TOKEN": probe_token,
        "OPENKB_EVAL_PROBE_SERVICE_TOKEN": service_token,
    })

    def make_b_entry(name: str, cfg: Path, port: int) -> ManagedProcess:
        return ManagedProcess(
            name,
            [sys.executable, "-u", "-m", "openkb_eval.probe_service",
             "--config", str(cfg), "--port", str(port)],
            cwd=REPO, env=b_env, log_path=logs / f"{name}.log",
        )

    b_direct = make_b_entry("b_entry_direct", direct_cfg, args.b_entry_port)
    b_fault = make_b_entry("b_entry_fault", fault_cfg, args.fault_entry_port)
    proxy_server: ThreadingHTTPServer | None = None
    proxy_thread: threading.Thread | None = None
    llama_url = f"http://127.0.0.1:{args.llama_port}"
    b_entry_url = f"http://127.0.0.1:{args.b_entry_port}"
    b_fault_url = f"http://127.0.0.1:{args.fault_entry_port}"
    proxy_url = f"http://127.0.0.1:{args.fault_proxy_port}"
    adapted: list[OpenKBAdapter] = []

    def new_adapter(base_url: str, *, token: str, kb: str | None = "wiki_zh",
                    probe_version: str = "1.0.0",
                    retry: RetryPolicy | None = None,
                    timeouts: TimeoutMatrix | None = None) -> OpenKBAdapter:
        adapter = OpenKBAdapter(base_url, token=token, kb=kb, probe_version=probe_version,
                                retry=retry, timeouts=timeouts)
        adapted.append(adapter)
        return adapter

    def close_adapter(adapter: OpenKBAdapter) -> None:
        try:
            adapter.close()
        except Exception:  # noqa: BLE001
            pass
        if adapter in adapted:
            adapted.remove(adapter)

    # ---- capability/query/retrieve/audit 细节提取
    def cap_details(adapter: OpenKBAdapter) -> Callable[[], dict[str, Any]]:
        def _fn() -> dict[str, Any]:
            manifest = adapter.capability(refresh=True)
            d = manifest.to_dict()
            extra = d.get("extra") or {}
            return {
                "probe_version": d.get("probe_version"),
                "probes": list(d.get("probes") or []),
                "modes": list(d.get("modes") or []),
                "scopes": list(d.get("scopes") or []),
                "fields": d.get("fields"),
                "params": d.get("params"),
                "kbs": extra.get("kbs"),
                "default_kb": extra.get("default_kb"),
                "backend": extra.get("backend"),
                "chunking": extra.get("chunking"),
                "defects": list(getattr(manifest, "defects", []) or []),
            }
        return _fn

    def query_details(adapter: OpenKBAdapter, question: str,
                      timeout_ms: int = 15000) -> Callable[[], dict[str, Any]]:
        def _fn() -> dict[str, Any]:
            result = adapter.query(question, trace=True, timeout_ms=timeout_ms)
            trace = result.trace_info or {}
            return {
                "question_chars": len(question),
                "answer_chars": len(result.answer),
                "citations": len(result.citations),
                "refusal": bool(result.refusal),
                "kb": result.kb,
                "probe_version": result.probe_version,
                "trace_id": trace.get("trace_id"),
                "latency_ms_reported": result.latency_ms,
                "latency_source": result.latency_source,
                "tokens_in": result.tokens_in,
                "tokens_out": result.tokens_out,
                "token_count_method": result.token_count_method,
            }
        return _fn

    def retrieve_details(adapter: OpenKBAdapter, query: str, k: int = 3,
                         timeout_ms: int | None = None,
                         retriever: str | None = None) -> Callable[[], dict[str, Any]]:
        def _fn() -> dict[str, Any]:
            result = adapter.retrieve(query, k=k, timeout_ms=timeout_ms, retriever=retriever)
            top = result.chunks[0] if result.chunks else None
            return {
                "chunks": len(result.chunks), "n_raw": result.n_raw,
                "kb": result.kb, "probe_version": result.probe_version,
                "top_chunk_id": top.chunk_id if top else None,
                "top_doc_id": top.doc_id if top else None,
                "top_score": top.score if top else None,
                "score_source": result.score_source,
                "latency_ms_reported": result.latency_ms,
            }
        return _fn

    def audit_details(adapter: OpenKBAdapter) -> Callable[[], dict[str, Any]]:
        def _fn() -> dict[str, Any]:
            report = adapter.audit(PROBE_SCOPES)
            stats = report.blocks.get("corpus_stats") or {}
            return {
                "blocks": sorted(report.blocks),
                "entries": stats.get("entries"),
                "corpus_kb": stats.get("kb"),
                "n_chunks": stats.get("n_chunks"),
                "n_docs": stats.get("n_docs"),
                "backend": stats.get("backend"),
                "vector_store": stats.get("vector_store"),
                "chunking_mode": stats.get("mode"),
                "probe_version": report.probe_version,
                "kb": stats.get("kb"),
            }
        return _fn

    def run_probe_calls(adapter: OpenKBAdapter, *, group: str, layer: str,
                        target: str) -> None:
        recorder.call(group=group, layer=layer, probe="capability", expected="success",
                      request=f"GET {target}/probe/v1/capability (fresh manifest)",
                      fn=cap_details(adapter), adapter=adapter)
        for i, question in enumerate(QUESTIONS):
            recorder.call(group=group, layer=layer, probe="query", expected="success",
                          request=f"POST {target}/probe/v1/query q[{i}] trace=true timeout_ms=15000",
                          fn=query_details(adapter, question, 15000), adapter=adapter)
            recorder.call(group=group, layer=layer, probe="retrieve", expected="success",
                          request=f"POST {target}/probe/v1/retrieve k=3 q[{i}]",
                          fn=retrieve_details(adapter, question, k=3, timeout_ms=15000),
                          adapter=adapter)
        for _ in range(2):
            recorder.call(group=group, layer=layer, probe="audit", expected="success",
                          request=f"POST {target}/probe/v1/audit scopes={','.join(PROBE_SCOPES)}",
                          fn=audit_details(adapter), adapter=adapter)

    exit_code = 0
    try:
        # 1. 故障代理 + 真实 llama 探针 + B 侧入口
        proxy_server = ThreadingHTTPServer(
            ("127.0.0.1", args.fault_proxy_port),
            make_proxy_handler(proxy_state, llama_url))
        proxy_thread = threading.Thread(target=proxy_server.serve_forever,
                                        name="f6-fault-proxy", daemon=True)
        proxy_thread.start()
        recorder.event("fault_proxy_started", url=proxy_url, upstream=llama_url)

        recorder.events.append(llama.start())
        health = wait_health(f"{llama_url}/health", llama, args.startup_timeout)
        recorder.event("llama_health", **health)
        recorder.events.append(b_direct.start())
        recorder.event("b_entry_health",
                       **wait_health(f"{b_entry_url}/healthz", b_direct, 45))
        recorder.events.append(b_fault.start())
        recorder.event("b_entry_fault_health",
                       **wait_health(f"{b_fault_url}/healthz", b_fault, 45))

        # 2. 正常只读调用：SDK 直连真实探针 / 经 B 侧入口
        direct = new_adapter(llama_url, token=probe_token, kb="wiki_zh")
        run_probe_calls(direct, group="direct_normal", layer="sdk_direct_to_llama",
                        target=llama_url)

        b_direct_adapter = new_adapter(b_entry_url, token=service_token, kb="wiki_zh")
        run_probe_calls(b_direct_adapter, group="b_entry_normal",
                        layer="sdk_to_b_probe_service_to_llama", target=b_entry_url)
        close_adapter(b_direct_adapter)
        close_adapter(direct)

        # 3. 鉴权 / 身份 / 版本契约（真实进程）
        for label, base, token, expected_code, adapter_kwargs in [
            ("direct_wrong_token", llama_url, "f6-wrong-token", 3001, {}),
            ("direct_missing_token", llama_url, "", 3001, {}),
            ("direct_wrong_kb", llama_url, probe_token, 1002, {"kb": "not_wiki_zh"}),
            ("direct_version_mismatch", llama_url, probe_token, 1003,
             {"probe_version": "2.0.0"}),
            ("b_entry_wrong_token", b_entry_url, "f6-wrong-token", 3001, {}),
            ("b_entry_version_mismatch", b_entry_url, service_token, 1003,
             {"probe_version": "2.0.0"}),
        ]:
            a = new_adapter(base, token=token, **adapter_kwargs)
            recorder.call(
                group="identity_auth_version", layer=f"{label}_to_{base}", probe="retrieve",
                expected=f"error:{expected_code}",
                request=f"POST {base}/probe/v1/retrieve k=3 (negative contract case)",
                fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a,
            )
            close_adapter(a)

        # 4. 直连 SDK + 本机故障代理：默认重试 / 耗尽 / 401 / 403 / 超时 / 断连 / 恢复
        fast2 = RetryPolicy(max_retries=2, base_delays=(0.05, 0.1), jitter=0.0)

        proxy_state.set_fault(mode="status", status=502, remaining=2)
        a = new_adapter(proxy_url, token=probe_token, kb="wiki_zh")  # 默认 3 次重试、1/2/4s
        recorder.call(group="direct_fault", layer="sdk_default_retry_through_fault_proxy",
                      probe="retrieve", expected="success",
                      request=f"POST {proxy_url}/probe/v1/retrieve; inject 502 twice; default RetryPolicy",
                      fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a, proxy_used=True)
        close_adapter(a)

        for label, fault, policy in [
            ("502_exhausted", {"mode": "status", "status": 502, "remaining": -1}, fast2),
            ("http_401", {"mode": "status", "status": 401, "remaining": 1}, None),
            ("http_403", {"mode": "status", "status": 403, "remaining": 1}, None),
        ]:
            proxy_state.set_fault(**fault)
            a = new_adapter(proxy_url, token=probe_token, kb="wiki_zh", retry=policy)
            recorder.call(
                group="direct_fault", layer="sdk_through_fault_proxy", probe="retrieve",
                expected="error:2001" if label == "502_exhausted" else
                ("error:3001" if label == "http_401" else "error:3002"),
                request=f"POST {proxy_url}/probe/v1/retrieve; fault={label}",
                fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a, proxy_used=True,
            )
            close_adapter(a)

        proxy_state.set_fault(mode="delay", delay_ms=3500, remaining=1)
        a = new_adapter(proxy_url, token=probe_token, kb="wiki_zh",
                        retry=RetryPolicy(max_retries=1, base_delays=(0.05,), jitter=0.0))
        recorder.call(group="direct_fault", layer="sdk_timeout_through_fault_proxy",
                      probe="retrieve", expected="success",
                      request=f"POST {proxy_url}/probe/v1/retrieve timeout_ms=2500; first response delayed 3500ms",
                      fn=retrieve_details(a, QUESTIONS[0], k=3, timeout_ms=2500),
                      adapter=a, proxy_used=True)
        close_adapter(a)
        time.sleep(1.3)  # 等延迟响应线程收尾（首个延迟 3.5s）
        proxy_state.set_fault(mode="delay", delay_ms=3000, remaining=-1)
        a = new_adapter(proxy_url, token=probe_token, kb="wiki_zh",
                        retry=RetryPolicy(max_retries=1, base_delays=(0.05,), jitter=0.0))
        recorder.call(group="direct_fault", layer="sdk_timeout_through_fault_proxy",
                      probe="retrieve", expected="error:1001",
                      request=f"POST {proxy_url}/probe/v1/retrieve timeout_ms=1000; all responses delayed 3000ms",
                      fn=retrieve_details(a, QUESTIONS[0], k=3, timeout_ms=1000),
                      adapter=a, proxy_used=True)
        close_adapter(a)
        time.sleep(1.4)

        proxy_state.set_fault(mode="drop", remaining=1)
        a = new_adapter(proxy_url, token=probe_token, kb="wiki_zh", retry=fast2)
        recorder.call(group="direct_fault", layer="sdk_disconnect_through_fault_proxy",
                      probe="retrieve", expected="success",
                      request=f"POST {proxy_url}/probe/v1/retrieve; first connection dropped, then pass",
                      fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a, proxy_used=True)
        close_adapter(a)

        proxy_state.clear()
        a = new_adapter(proxy_url, token=probe_token, kb="wiki_zh", retry=fast2)
        recorder.call(group="direct_fault", layer="sdk_recovery_after_faults",
                      probe="retrieve", expected="success",
                      request=f"POST {proxy_url}/probe/v1/retrieve; faults cleared",
                      fn=retrieve_details(a, QUESTIONS[1], k=3), adapter=a, proxy_used=True)
        close_adapter(a)
        time.sleep(1.4)  # 等待延迟故障线程收尾，避免影响下一组计数

        # 5. B 侧入口（8133，上游经故障代理）的失败/重试/恢复
        b_zero = RetryPolicy(max_retries=0, base_delays=(0.0,), jitter=0.0)
        warm = new_adapter(
            b_fault_url, token=service_token, kb="wiki_zh", retry=b_zero,
            timeouts=TimeoutMatrix(capability_ms=5000, retrieve_ms=10000,
                                   query_ms=15000, audit_ms=15000),
        )
        warm_manifest = warm.capability(refresh=True)
        recorder.event(
            "b_entry_fault_capability_prewarm", url=b_fault_url,
            probe_version=warm_manifest.to_dict().get("probe_version"),
            probes=warm_manifest.probes, modes=warm_manifest.modes,
        )
        close_adapter(warm)
        proxy_state.set_fault(mode="status", status=502, remaining=1)
        a = new_adapter(b_fault_url, token=service_token, kb="wiki_zh", retry=b_zero)
        recorder.call(
            group="b_entry_fault", layer="sdk_to_b_entry_fault_config", probe="retrieve",
            expected="success",
            request=f"POST {b_fault_url}/probe/v1/retrieve; upstream 502 once; B entry inner retry (max_retries=2)",
            fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a, proxy_used=True,
        )
        close_adapter(a)
        proxy_state.set_fault(mode="status", status=502, remaining=-1)
        a = new_adapter(b_fault_url, token=service_token, kb="wiki_zh", retry=b_zero)
        recorder.call(
            group="b_entry_fault", layer="sdk_to_b_entry_fault_config", probe="retrieve",
            expected="error:2001",
            request=f"POST {b_fault_url}/probe/v1/retrieve; upstream 502 always; inner retry exhausted",
            fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a, proxy_used=True,
        )
        close_adapter(a)
        for label, status, code in (("http_401", 401, 3001), ("http_403", 403, 3002)):
            proxy_state.set_fault(mode="status", status=status, remaining=1)
            a = new_adapter(b_fault_url, token=service_token, kb="wiki_zh", retry=b_zero)
            recorder.call(
                group="b_entry_fault", layer="sdk_to_b_entry_fault_config", probe="retrieve",
                expected=f"error:{code}",
                request=f"POST {b_fault_url}/probe/v1/retrieve; upstream {label}",
                fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a, proxy_used=True,
            )
            close_adapter(a)
        proxy_state.set_fault(mode="delay", delay_ms=2000, remaining=-1)
        a = new_adapter(b_fault_url, token=service_token, kb="wiki_zh", retry=b_zero)
        recorder.call(
            group="b_entry_fault", layer="sdk_to_b_entry_fault_config", probe="retrieve",
            expected="error:1001",
            request=f"POST {b_fault_url}/probe/v1/retrieve; upstream delayed 2000ms > B retrieve_ms=1500; inner retry exhausted",
            fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a, proxy_used=True,
        )
        close_adapter(a)
        time.sleep(1.0)
        proxy_state.set_fault(mode="drop", remaining=1)
        a = new_adapter(b_fault_url, token=service_token, kb="wiki_zh", retry=b_zero)
        recorder.call(
            group="b_entry_fault", layer="sdk_to_b_entry_fault_config", probe="retrieve",
            expected="success",
            request=f"POST {b_fault_url}/probe/v1/retrieve; first upstream connection dropped; inner retry recovers",
            fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a, proxy_used=True,
        )
        close_adapter(a)
        proxy_state.clear()
        a = new_adapter(b_fault_url, token=service_token, kb="wiki_zh", retry=b_zero)
        recorder.call(
            group="b_entry_fault", layer="sdk_recovery_after_faults", probe="retrieve",
            expected="success",
            request=f"POST {b_fault_url}/probe/v1/retrieve; faults cleared",
            fn=retrieve_details(a, QUESTIONS[1], k=3), adapter=a, proxy_used=True,
        )
        close_adapter(a)
        time.sleep(1.4)

        # 6. 真实探针进程退出 / 重启 + 失败可见性
        stop1 = llama.stop(reason="f6_verify_exit_and_restart")
        recorder.events.append(stop1)
        a = new_adapter(llama_url, token=probe_token, kb="wiki_zh", retry=fast2)
        recorder.call(group="process_restart", layer="sdk_after_llama_stopped", probe="retrieve",
                      expected="error:2003",
                      request="POST llama/probe/v1/retrieve while llama process is stopped",
                      fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a)
        close_adapter(a)
        a = new_adapter(b_entry_url, token=service_token, kb="wiki_zh", retry=b_zero)
        recorder.call(
            group="process_restart", layer="sdk_to_b_entry_after_llama_stopped",
            probe="retrieve", expected="error:2003",
            request="POST b_entry(8131)/probe/v1/retrieve while upstream llama is stopped",
            fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a)
        close_adapter(a)
        recorder.events.append(llama.start())
        recorder.event("llama_restart_health",
                       **wait_health(f"{llama_url}/health", llama, args.startup_timeout))
        a = new_adapter(llama_url, token=probe_token, kb="wiki_zh", retry=fast2)
        recorder.call(group="process_restart", layer="sdk_after_llama_restarted",
                      probe="retrieve", expected="success",
                      request="POST llama/probe/v1/retrieve after llama restart",
                      fn=retrieve_details(a, QUESTIONS[2], k=3), adapter=a)
        close_adapter(a)
        a = new_adapter(b_entry_url, token=service_token, kb="wiki_zh", retry=b_zero)
        recorder.call(group="process_restart", layer="sdk_to_b_entry_after_llama_restarted",
                      probe="retrieve", expected="success",
                      request="POST b_entry(8131)/probe/v1/retrieve after upstream llama restart",
                      fn=retrieve_details(a, QUESTIONS[2], k=3), adapter=a)
        close_adapter(a)

        recorder.events.append(b_direct.stop(reason="f6_verify_b_entry_exit_and_restart"))
        a = new_adapter(b_entry_url, token=service_token, kb="wiki_zh",
                        retry=RetryPolicy(max_retries=1, base_delays=(0.05,), jitter=0.0))
        recorder.call(group="process_restart", layer="sdk_after_b_entry_stopped",
                      probe="retrieve", expected="error:2003",
                      request="POST b_entry(8131)/probe/v1/retrieve while B entry is stopped",
                      fn=retrieve_details(a, QUESTIONS[0], k=3), adapter=a)
        close_adapter(a)
        recorder.events.append(b_direct.start())
        recorder.event("b_entry_restart_health",
                       **wait_health(f"{b_entry_url}/healthz", b_direct, 45))
        a = new_adapter(b_entry_url, token=service_token, kb="wiki_zh", retry=b_zero)
        recorder.call(group="process_restart", layer="sdk_after_b_entry_restarted",
                      probe="retrieve", expected="success",
                      request="POST b_entry(8131)/probe/v1/retrieve after B entry restart",
                      fn=retrieve_details(a, QUESTIONS[3], k=3), adapter=a)
        close_adapter(a)

    except Exception as exc:  # noqa: BLE001 - 保留证据并标明失败
        exit_code = 1
        recorder.event("script_error", error=f"{type(exc).__name__}: {exc}",
                       traceback=traceback.format_exc()[-4000:])
    finally:
        for adapter in list(adapted):
            close_adapter(adapter)
        if llama.proc is not None:
            recorder.events.append(llama.stop(reason="f6_run_cleanup"))
        if b_fault.proc is not None:
            recorder.events.append(b_fault.stop(reason="f6_run_cleanup"))
        if b_direct.proc is not None:
            recorder.events.append(b_direct.stop(reason="f6_run_cleanup"))
        if proxy_server is not None:
            try:
                proxy_server.shutdown()
                proxy_server.server_close()
            except Exception:  # noqa: BLE001
                pass
            recorder.event("fault_proxy_stopped", url=proxy_url)

        # 汇总 + 落盘（无论成功失败都写）
        ended8 = now8()
        started8 = env_info["generated_at_utc8"]
        try:
            started_dt = datetime.fromisoformat(started8)
            total_s = round((ended8 - started_dt).total_seconds(), 2)
        except Exception:  # noqa: BLE001
            total_s = None
        calls = recorder.calls
        events = recorder.events
        summary = {
            "run_id": run_id, "task_id": task_id, "batch_id": batch_id,
            "started_at_utc8": started8, "ended_at_utc8": iso8(ended8),
            "duration_s": total_s, "exit_code": exit_code,
            "total_calls": len(calls),
            "calls_ok": sum(1 for c in calls if c["ok"]),
            "calls_failed_or_expected_error": sum(1 for c in calls if not c["ok"]),
            "expectations_met": sum(1 for c in calls if c["met_expectation"]),
            "expectations_not_met": sum(1 for c in calls if not c["met_expectation"]),
            "by_group": summarize(calls),
            "normal_readonly_calls": sum(
                1 for c in calls if c["group"] in {"direct_normal", "b_entry_normal"}),
            "normal_readonly_ok": sum(
                1 for c in calls if c["group"] in {"direct_normal", "b_entry_normal"}
                and c["ok"]),
            "fault_calls": sum(
                1 for c in calls if c["group"] in {"direct_fault", "b_entry_fault"}),
            "fault_expectations_met": sum(
                1 for c in calls if c["group"] in {"direct_fault", "b_entry_fault"}
                and c["met_expectation"]),
            "process_restart_calls": sum(
                1 for c in calls if c["group"] == "process_restart"),
            "process_exit_events": [e for e in events if e.get("event") == "process_stopped"],
            "write_probes_called": [],
        }
        # 服务端访问日志的只读计数（真实 llama 日志）
        llama_log = logs / "llama_probe.log"
        access_counts: dict[str, int] = {}
        if llama_log.is_file():
            text = llama_log.read_text(encoding="utf-8", errors="replace")
            for match in re.finditer(r'"(?:GET|POST) (/probe/v1/[^ "]+|/health)[^"]*" (\d{3})', text):
                key = f"{match.group(1)} -> HTTP {match.group(2)}"
                access_counts[key] = access_counts.get(key, 0) + 1
        summary["llama_access_log_counts"] = access_counts
        summary["limitations"] = [
            "历史 PROBE_EXIT=139 只有 10:59:09/10:59:57，无日期/时区/请求/任务/批次/现场日志；"
            "本次未复现 exit 139，也不声称已确定根因。本次本地主动终止进程的 returncode 与之不可比。",
            "未调用 8110 或任何远端/FastGPT 服务；没有真实 FastGPT/Task/Batch ID 或生产探针版本。"
            "本脚本的 task_id/batch_id 是隔离本地实跑自建关联标识。",
            "真实探针为本机历史 Wiki 语料 + bge-base-zh-v1.5 的 openkb_llama 灰盒实现（只读 query/retrieve/audit），"
            "不是 FastGPT；写探针 inject/rollback 未执行，写探针不重试结论来自静态代码与既有单测，不是本轮实跑。",
            "B 侧入口为候选仓 probe_service（经 HTTPJSONAdapter 包装本地 llama）；外部 trace_id 由入口生成，"
            "未能与被包装 llama 的内部 trace_id 端到端贯穿，服务端关联依靠代理请求序号、时间与 llama 访问日志。",
            "时间为本机 UTC+8；共享机器上曾同时运行其他任务，绝对耗时受负载影响；重试失败场景使用了显式较短 RetryPolicy 的已注明。",
            "未验证 A 实际运行版 adapters_1221 的 SDK 版本；版本差异结论以 F4 审核与 main/归档对比为边界。",
        ]
        evidence_doc = {
            "schema": "f6-probe-stability-evidence-v1",
            "environment": env_info,
            "summary": summary,
            "events": events,
            "calls": calls,
            "proxy_requests": proxy_state.snapshot()["requests"],
        }
        ev_dir = evidence_dir / "evidence"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "f6_probe_stability_evidence.json").write_text(
            json.dumps(evidence_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        (ev_dir / "f6_probe_calls.jsonl").write_text(
            "\n".join(json.dumps(c, ensure_ascii=False) for c in calls) + "\n", encoding="utf-8")
        (ev_dir / "f6_probe_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        # 人读摘要
        lines = [
            "# F6 真实本地探针 SDK / B 侧入口稳定性实跑摘要",
            "",
            f"- run_id: `{run_id}`（task_id `{task_id}` / batch_id `{batch_id}`，均为本地自建关联标识）",
            f"- 时间：{started8} → {iso8(ended8)}（Asia/Shanghai, UTC+8）；总时长 {total_s}s",
            f"- 候选 HEAD：`{env_info['candidate_git_head']}`（未提交；F6 改动文件 SHA256 见 evidence JSON）",
            f"- 资产：`{assets}`（真实 Wiki 11870 块/896 篇 + bge-base-zh-v1.5，历史本地副本，只读）",
            f"- 进程：llama 探针 `127.0.0.1:{args.llama_port}`；B 入口 `127.0.0.1:{args.b_entry_port}`；"
            f"故障 B 入口 `127.0.0.1:{args.fault_entry_port}`；本地故障代理 `127.0.0.1:{args.fault_proxy_port}`",
            "- 只读：未调用 8110 / 远端 / FastGPT；未执行 inject/rollback；未注入或清理真实数据",
            "",
            "## 调用计数与耗时",
            "",
            "| 组 | 调用 | 成功 | 预期错误 | 预期达成 | 总耗时ms | 中位ms | p95ms | 最大ms |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for group, s in summary["by_group"].items():
            lines.append(
                f"| {group} | {s['calls']} | {s['ok']} | {s['failed']} | {s['expected_met']} | "
                f"{s['duration_ms_total']} | {s['duration_ms_median']} | {s['duration_ms_p95']} | "
                f"{s['duration_ms_max']} |")
        lines += [
            "",
            f"- 正常只读调用：{summary['normal_readonly_ok']}/{summary['normal_readonly_calls']} 成功。",
            f"- 故障组：{summary['fault_expectations_met']}/{summary['fault_calls']} 达到预期。",
            f"- 全部调用：{summary['total_calls']} 次；预期达成 {summary['expectations_met']}；"
            f"未达成 {summary['expectations_not_met']}。",
            f"- 脚本退出码：{exit_code}。",
            "",
            "## 故障与重试要点（详见 calls JSON）",
            "",
            "- 直连 SDK：502×2 默认 RetryPolicy 3 次重试后恢复；502 持续时耗尽；401→3001、403→3002 不重试；"
            "超时 1001 可重试/可恢复；断连→2003 可重试后恢复；清故障后恢复成功。",
            "- B 侧入口：内层 HTTPJSONAdapter 对 502/断连/超时按 max_retries=2 重试；401→3001、403→3002 不重试；"
            "外层 SDK 以 retry=0 观测，重试次数由代理请求数与返回包络确认。",
            "- 进程：真实 llama 停止后 SDK/入口失败可见；重启后恢复；B 侧入口自身停止/重启同样验证。",
            "",
            "## 进程退出/重启事件",
            "",
        ]
        for e in summary["process_exit_events"]:
            lines.append(
                f"- {e['name']} pid={e['pid']} method={e['method']} returncode={e['returncode']} "
                f"({e['note']})")
        lines += [
            "",
            "## 边界与未完成",
            "",
        ] + [f"- {item}" for item in summary["limitations"]]
        (ev_dir / "f6_probe_stability_summary.md").write_text(
            "\n".join(lines) + "\n", encoding="utf-8")

        print(json.dumps({
            "run_id": run_id, "exit_code": exit_code,
            "total_calls": summary["total_calls"],
            "expectations_met": summary["expectations_met"],
            "expectations_not_met": summary["expectations_not_met"],
            "normal_readonly": f"{summary['normal_readonly_ok']}/{summary['normal_readonly_calls']}",
            "fault_groups": {g: {"calls": s["calls"], "met": s["expected_met"]}
                             for g, s in summary["by_group"].items()
                             if "fault" in g},
            "evidence": str(ev_dir / "f6_probe_stability_evidence.json"),
        }, ensure_ascii=False, indent=2))
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description="F6 real local probe SDK / B-entry stability runner")
    parser.add_argument("--assets", type=Path,
                        default=Path(os.environ.get("F6_PROBE_ASSET_ROOT", "") or REPO),
                        help="含 kb/wiki_zh 与 models/bge-base-zh-v1.5 的资产根目录")
    parser.add_argument("--evidence-dir", type=Path,
                        default=Path(os.environ.get("F6_EVIDENCE_DIR", "") or
                                     (REPO / "_f6_probe_evidence")),
                        help="日志/运行时配置/证据输出目录")
    parser.add_argument("--llama-port", type=int, default=8130)
    parser.add_argument("--b-entry-port", type=int, default=8131)
    parser.add_argument("--fault-proxy-port", type=int, default=8132)
    parser.add_argument("--fault-entry-port", type=int, default=8133)
    parser.add_argument("--startup-timeout", type=float, default=90.0)
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
