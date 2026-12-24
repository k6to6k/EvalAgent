"""F5 isolated local-stack process helper (no remote services).

Starts the real local Wiki probe, metric management service, dataset catalog,
judge-calibration consumer, real-LLM forwarding gateway and the candidate
formal_server against an isolated runtime directory.  Secrets stay in process
environment/files under the external runtime; nothing is printed.

Usage:
  python stack_ctl.py start   --mode new|compat
  python stack_ctl.py stop    --mode new|compat
  python stack_ctl.py status
  python stack_ctl.py restart-formal --mode new|compat
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

F5 = Path(os.environ.get("F5_WORKDIR") or Path(__file__).resolve().parent)
HERE = Path(__file__).resolve()
CAND_DEFAULT = HERE.parents[3]
KEYAN_PARENT = CAND_DEFAULT.parent
SRC = Path(os.environ.get("F5_SRC_ROOT") or (KEYAN_PARENT / "openkb-eval_src"))
CAND = Path(os.environ.get("F5_CANDIDATE_ROOT") or CAND_DEFAULT)
KB_ROOT = Path(os.environ.get("F5_KB_ROOT") or (KEYAN_PARENT / "EvalAgent_AB_PR_20261222_2135"))

PYTHON = Path(sys.executable)
PORTS = {
    "gateway": 28090,
    "probe": 28220,
    "metric": 28482,
    "catalog": 28490,
    "judge": 28123,
    "formal": 28127,
}


def _runtime(mode: str) -> Path:
    return F5 / ("runtime_new" if mode == "new" else "runtime_compat")


def _http(url: str, headers: dict[str, str] | None = None, timeout: float = 3.0) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as response:
            return int(response.status), response.read(4000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read(1000).decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {str(exc)[:160]}"


def _wait(url: str, headers: dict[str, str] | None = None, *, timeout: float = 60) -> tuple[bool, str]:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        status, body = _http(url, headers)
        last = f"{status} {body[:160]}"
        if 200 <= status < 300:
            return True, body
        time.sleep(1.0)
    return False, last


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    base = dict(os.environ)
    base.update({
        "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
        "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
    })
    if extra:
        base.update(extra)
    return base


def _metric_tokens() -> dict[str, str]:
    path = F5 / "assets" / ".secrets" / "metric_tokens.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _pids_path() -> Path:
    return F5 / "logs" / "f5_pids.json"


def _load_pids() -> dict:
    path = _pids_path()
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _save_pids(pids: dict) -> None:
    _pids_path().parent.mkdir(parents=True, exist_ok=True)
    _pids_path().write_text(json.dumps(pids, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _alive(pid: int) -> bool:
    """Windows-safe liveness check (os.kill(pid, 0) is unreliable for detached procs)."""
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _start(name: str, cmd: list[str], *, cwd: Path, env: dict[str, str], pids: dict, logdir: Path) -> None:
    existing = pids.get(name, {})
    if existing.get("pid") and _alive(int(existing["pid"])):
        print(f"{name}: already running pid={existing['pid']}")
        return
    logdir.mkdir(parents=True, exist_ok=True)
    out = (logdir / f"{name}.out.log").open("ab")
    err = (logdir / f"{name}.err.log").open("ab")
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=out, stderr=err,
                            creationflags=flags, close_fds=True)
    out.close(); err.close()
    pids[name] = {"pid": proc.pid, "cmd": cmd, "cwd": str(cwd),
                  "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    _save_pids(pids)
    print(f"{name}: started pid={proc.pid}")


def start_common(pids: dict, logdir: Path) -> bool:
    tokens = _metric_tokens()
    operator_token = tokens["OPENKB_EVALAGENT_OPERATOR_TOKEN"]
    base = _env()
    ok = True

    gw_env = dict(base)
    _start("gateway", [str(PYTHON), "-u", str(CAND / "scripts" / "local_stack" / "gateway.py"),
                       "--key-env", str(SRC / "key.env"), "--port", str(PORTS["gateway"])],
           cwd=CAND, env=gw_env, pids=pids, logdir=logdir)
    ok &= _wait(f"http://127.0.0.1:{PORTS['gateway']}/health", timeout=20)[0]

    llama_env = _env({"PYTHONPATH": str(CAND)})
    _start("probe", [str(PYTHON), "-u", "-m", "openkb_llama",
                     "--corpus", str(KB_ROOT / "kb" / "wiki_zh"), "--name", "wiki_zh",
                     "--port", str(PORTS["probe"]),
                     "--embed-model", str(KB_ROOT / "models" / "bge-base-zh-v1.5")],
           cwd=CAND, env=llama_env, pids=pids, logdir=logdir)
    ok &= _wait(f"http://127.0.0.1:{PORTS['probe']}/health", timeout=180)[0]

    metric_env = _env({
        "PYTHONPATH": str(CAND / "feat__metrics-probes" / "src"),
        "WIKI_PROBE_TOKEN": "openkb-test-token",
        "WIKI_PROBE_BASE_URL": f"http://127.0.0.1:{PORTS['probe']}",
        "WIKI_PROBE_KB": "wiki_zh",
        "WIKI_KB_ROOT": str(KB_ROOT / "kb" / "wiki_zh"),
    })
    _start("metric", [str(PYTHON), "-u", str(CAND / "feat__metrics-probes" / "tools" / "management_service.py"),
                      "--accounts", str(F5 / "assets" / "metric_accounts.json"),
                      "--resources", str(F5 / "assets" / "metric_assets" / "resources.json"),
                      "--store", str(F5 / "assets" / "metric_secure.sqlite3"),
                      "--port", str(PORTS["metric"]),
                      "--shared", str(F5 / "assets" / "metric_shared_v13.sqlite3")],
           cwd=CAND / "feat__metrics-probes", env=metric_env, pids=pids, logdir=logdir)
    ok &= _wait(f"http://127.0.0.1:{PORTS['metric']}/api/v1/tasks/list?limit=1",
                {"Authorization": f"Bearer {operator_token}"}, timeout=30)[0]

    _start("catalog", [str(PYTHON), "-u", str(CAND / "data" / "wiki_e2e" / "catalog_service.py"),
                       "--port", str(PORTS["catalog"])],
           cwd=CAND, env=_env({"PYTHONPATH": str(CAND)}), pids=pids, logdir=logdir)
    ok &= _wait(f"http://127.0.0.1:{PORTS['catalog']}/healthz", timeout=30)[0]

    _start("judge", [str(PYTHON), "-u", str(CAND / "judge_consumer.py"),
                     "--calibration", str(_runtime(MODE_FOR_JUDGE) / "calibration.json"),
                     "--port", str(PORTS["judge"])],
           cwd=CAND, env=_env({"PYTHONPATH": str(CAND)}), pids=pids, logdir=logdir)
    ok &= _wait(f"http://127.0.0.1:{PORTS['judge']}/health", timeout=30)[0]
    return ok


MODE_FOR_JUDGE = "new"


def start_formal(mode: str, pids: dict, logdir: Path) -> bool:
    rt = _runtime(mode)
    tokens = _metric_tokens()
    raw_accounts = json.loads((rt / "accounts.json").read_text(encoding="utf-8"))
    if not any(a.get("username") == "QA1" for a in raw_accounts):
        raise SystemExit(f"no prepared accounts in {rt}")
    formal_env = _env({
        "PYTHONPATH": str(CAND),
        "OPENKB_EVALAGENT_PROBE_TOKEN": "openkb-test-token",
        "OPENKB_EVAL_PROBE_TOKEN": "openkb-test-token",
        "OPENKB_EVALAGENT_METRIC_TOKEN": tokens["OPENKB_EVALAGENT_OPERATOR_TOKEN"],
        "OPENKB_EVALAGENT_LLM_API_KEY": "local-loopback",
        "OPENKB_EVAL_AGENT_SHARED_DB": str(F5 / "assets" / "agent_shared_v13.sqlite3"),
        "OPENKB_EVAL_AGENT_SHARED_RUN": "668a0062a83e4ceebeb9e8a48de4e6bc",
    })
    cmd = [str(PYTHON), "-B", str(CAND / "formal_server.py"),
           "--db", str(rt / "formal.sqlite"),
           "--accounts", str(rt / "accounts.json"),
           "--calibration", str(rt / "calibration.json"),
           "--target-id", "wiki_zh",
           "--host", "127.0.0.1", "--port", str(PORTS["formal"]),
           "--profile", "isolated",
           "--config", str(F5 / "config" / "agent.yaml"),
           "--evidence-dir", str(rt / "formal.sqlite.evidence"),
           "--retrieval-config", str(rt / "targets" / "wiki_retrieval_config.json"),
           "--shared-path", str(F5 / "assets" / "agent_shared_v13.sqlite3"),
           "--shared-run", "668a0062a83e4ceebeb9e8a48de4e6bc",
           "--retest-config", str(rt / "retest_config.json"),
           "--judge-consumer-url", f"http://127.0.0.1:{PORTS['judge']}",
           "--session-ttl-seconds", "28800"]
    _start("formal", cmd, cwd=CAND, env=formal_env, pids=pids, logdir=logdir)
    ok, body = _wait(f"http://127.0.0.1:{PORTS['formal']}/api/v1/health", timeout=90)
    print("formal health:", ok, body[:180])
    return ok


def cmd_start(args: argparse.Namespace) -> int:
    global MODE_FOR_JUDGE
    MODE_FOR_JUDGE = args.mode
    pids = _load_pids()
    logdir = F5 / "logs"
    ok = start_common(pids, logdir)
    if ok:
        ok = start_formal(args.mode, pids, logdir)
    print("ALL_HEALTHY" if ok else "SOME_UNHEALTHY")
    return 0 if ok else 1


def cmd_stop(args: argparse.Namespace) -> int:
    pids = _load_pids()
    names = list(pids.keys()) if not args.only else [n for n in args.only.split(",") if n in pids]
    for name in names:
        info = pids.get(name) or {}
        pid = info.get("pid")
        if not pid:
            continue
        try:
            os.kill(int(pid), 15)
            print(f"{name}: stop signal -> {pid}")
        except OSError as exc:
            print(f"{name}: stop pid={pid}: {exc}")
        pids.pop(name, None)
    _save_pids(pids)
    time.sleep(1.0)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    pids = _load_pids()
    for name, info in pids.items():
        print(name, info.get("pid"), "alive=" + str(_alive(int(info.get("pid", 0) or 0))))
    return 0


def cmd_restart_formal(args: argparse.Namespace) -> int:
    pids = _load_pids()
    info = pids.pop("formal", None)
    if info and info.get("pid"):
        try:
            os.kill(int(info["pid"]), 15)
        except OSError:
            pass
        time.sleep(1.5)
    _save_pids(pids)
    ok = start_formal(args.mode, pids, F5 / "logs")
    print("FORMAL_RESTARTED" if ok else "FORMAL_RESTART_FAILED")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("start"); p.add_argument("--mode", choices=("new", "compat"), default="new"); p.set_defaults(func=cmd_start)
    p = sub.add_parser("stop"); p.add_argument("--mode", choices=("new", "compat"), default="new"); p.add_argument("--only", default=""); p.set_defaults(func=cmd_stop)
    p = sub.add_parser("status"); p.set_defaults(func=cmd_status)
    p = sub.add_parser("restart-formal"); p.add_argument("--mode", choices=("new", "compat"), default="new"); p.set_defaults(func=cmd_restart_formal)
    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
