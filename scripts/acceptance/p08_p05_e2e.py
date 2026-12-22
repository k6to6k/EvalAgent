"""Real local formal_server + real browser/HTTP checks for P0-5 (isolated profile).

This is an isolated local-authentication smoke, NOT live FastGPT readiness:
no remote services/LLM/probe are configured.  It verifies:
* release init/start produce a clean empty runtime and the server page loads;
* formal mode labels/disables the three constructed demo scenarios;
* direct HTTP API rejects a constructed anchor (409/2021) and viewer writes (403/1004);
* the real historical anchor is accepted, forwarded to the real bound runner, and
  persisted in management_run_meta (shared_run/anchor_kind) with an honest failure
  when live dependencies are absent;
* health separates process liveness from dependency readiness and is fast/cached.
Raw browser screenshots, HTTP results and DB readback are saved under the handoff.

The candidate checkout defaults to this repository root (override ``--root``).
The interpreter for ``release/control.py`` defaults to ``sys.executable``
(override ``--python`` / ``OPENKB_PYTHON``); browser auto-detection can be
overridden with ``--browser`` / ``OPENKB_BROWSER_EXECUTABLE``.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REAL_ANCHOR = "668a0062a83e4ceebeb9e8a48de4e6bc"
CONSTRUCTED = "FORMAL-90fb04321f76442a91c459a0a279d1e5"
REPO_ROOT = Path(__file__).resolve().parents[2]


def _browser_candidates() -> list[dict]:
    """Playwright lookup, then channels, then common OS install locations."""
    if os.name == "nt":
        candidates: list[dict] = [{}, {"channel": "chrome"}, {"channel": "msedge"}]
        roots = [os.environ.get(name) for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        for root in roots:
            if root:
                for rel in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe"):
                    candidates.append({"executable_path": str(Path(root) / rel)})
        return candidates
    if sys.platform == "darwin":
        return [{}, {"channel": "chrome"}, {"channel": "msedge"}] + [
            {"executable_path": path} for path in (
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            )
        ]
    return [{}] + [
        {"executable_path": path} for path in (
            "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/microsoft-edge",
        )
    ]


def _launch_browser(p, browser: str | None = None):
    """Launch headless Chromium; *browser* is an explicit executable path."""
    if browser:
        path = Path(browser).expanduser()
        if not path.is_file():
            raise RuntimeError(
                f"browser executable not found: {path} (from --browser / OPENKB_BROWSER_EXECUTABLE)"
            )
        try:
            return p.chromium.launch(headless=True, args=["--no-sandbox"], executable_path=str(path))
        except Exception as exc:  # noqa: BLE001
            reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
            raise RuntimeError(f"browser failed to launch: {path} ({reason})") from exc
    errors: list[str] = []
    for kwargs in _browser_candidates():
        label = kwargs.get("channel") or kwargs.get("executable_path") or "playwright-default"
        try:
            return p.chromium.launch(headless=True, args=["--no-sandbox"], **kwargs)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label} ({type(exc).__name__})")
    raise RuntimeError(
        "no usable browser; tried " + ", ".join(errors)
        + "; set --browser or OPENKB_BROWSER_EXECUTABLE to a Chrome/Chromium executable"
    )


def _run(cmd: list[str], *, cwd: Path, timeout: int = 300) -> dict:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=timeout)
    return {"cmd": cmd, "exit": p.returncode,
            "stdout": p.stdout.decode("utf-8", "replace"),
            "stderr": p.stderr.decode("utf-8", "replace")}


def _http(base: str, path: str, *, method: str = "GET", body: dict | None = None,
          user: str | None = None, password: str | None = None,
          timeout: float = 20.0) -> tuple[int, dict, float]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if user:
        headers["Authorization"] = "Basic " + base64.b64encode(
            (user + ":" + (password or "")).encode()
        ).decode()
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    elapsed = round((time.monotonic() - t0) * 1000, 1)
    try:
        parsed = json.loads(raw) if raw else {}
    except Exception:
        parsed = {"_raw": raw.decode("utf-8", "replace")[:500]}
    return status, parsed, elapsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path,
                        help="candidate checkout root (default: this repository root)")
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8129)
    parser.add_argument("--python",
                        help="Python interpreter for release/control.py "
                             "(default: $OPENKB_PYTHON or sys.executable)")
    parser.add_argument("--browser",
                        help="explicit Chrome/Chromium executable "
                             "(default: $OPENKB_BROWSER_EXECUTABLE, else auto-detect)")
    args = parser.parse_args(argv)
    root = (args.root or REPO_ROOT).resolve()
    work = args.work.resolve()
    out = args.out.resolve()
    python = args.python or os.environ.get("OPENKB_PYTHON") or sys.executable
    browser_path = args.browser or os.environ.get("OPENKB_BROWSER_EXECUTABLE") or None
    control = root / "release" / "control.py"
    if not control.is_file():
        print(f"error: candidate root is missing release/control.py: {root} (pass --root)", file=sys.stderr)
        return 2
    if not (Path(python).is_file() or shutil.which(python)):
        print(f"error: Python interpreter not found: {python} (set --python or OPENKB_PYTHON)", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    runtime = work / "runtime"
    result: dict = {"root": str(root), "runtime": str(runtime), "profile": "isolated",
                    "kind": "local isolated authenticated smoke; no remote services/LLM/probe"}
    init = _run([python, "-B", str(control), "init", "--runtime", str(runtime),
                 "--profile", "isolated", "--acceptance-mode", "formal",
                 "--no-retest-config", "--formal-port", str(args.port), "--fresh"], cwd=root)
    (out / "init.log").write_text(init["stdout"] + "\n[stderr]\n" + init["stderr"], encoding="utf-8")
    result["init_exit"] = init["exit"]
    if init["exit"] != 0:
        print("init failed", init["exit"], init["stdout"][-800:], init["stderr"][-800:])
        (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return init["exit"] or 1
    # Add a real viewer account (control init only creates approver accounts);
    # the server loads accounts at start, so this must happen before start.
    accounts_file = runtime / "accounts.json"
    account_list = json.loads(accounts_file.read_text(encoding="utf-8-sig"))
    if not any(item.get("username") == "reader" for item in account_list):
        account_list.append({
            "username": "reader", "password": "reader-" + base64.urlsafe_b64encode(
                __import__("os").urandom(18)).decode().rstrip("="),
            "role": "viewer", "approver": False,
        })
        accounts_file.write_text(json.dumps(account_list, ensure_ascii=False, indent=2), encoding="utf-8")
    start = _run([python, "-B", str(control), "start", "--runtime", str(runtime)], cwd=root, timeout=300)
    (out / "start.log").write_text(start["stdout"] + "\n[stderr]\n" + start["stderr"], encoding="utf-8")
    result["start_exit"] = start["exit"]
    try:
        start_json = json.loads(start["stdout"]) if start["stdout"].strip().startswith("{") else {}
    except Exception:
        start_json = {}
    if start["exit"] != 0:
        print("start failed", start["exit"], start["stdout"][-1200:], start["stderr"][-800:])
        (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return start["exit"] or 1
    result["start"] = {k: start_json.get(k) for k in ("status", "profile", "formal_url", "live_ready", "health_probe", "formal_health")}
    base = f"http://127.0.0.1:{args.port}"
    config = json.loads((runtime / "config.json").read_text(encoding="utf-8"))
    db_path = runtime / str(config.get("db") or "formal.sqlite")
    accounts = json.loads((runtime / "accounts.json").read_text(encoding="utf-8-sig"))
    by_user = {item["username"]: item["password"] for item in accounts}
    result["accounts_roles"] = {item["username"]: item["role"] for item in accounts}
    http_checks: dict = {}
    try:
        # Health: liveness vs readiness, cached (should be fast).
        h1 = _http(base, "/api/v1/health")
        h2 = _http(base, "/api/v1/health")
        http_checks["health"] = [
            {"status": h1[0], "ms": h1[2], "body": h1[1]},
            {"status": h2[0], "ms": h2[2], "body": h2[1]},
        ]
        # Constructed anchor must be rejected via direct API (operator QA1, authenticated).
        qa1 = "QA1"
        c = _http(base, "/api/v1/runs", method="POST", user=qa1, password=by_user[qa1],
                  body={"adapter_id": "openkb-probe", "dataset_ids": ["QA-D1"], "level": "T2",
                        "shared_run": CONSTRUCTED})
        http_checks["constructed_direct"] = {"status": c[0], "ms": c[2], "body": c[1]}
        # Viewer cannot write.
        v = _http(base, "/api/v1/runs", method="POST", user="reader",
                  password=by_user.get("reader", ""),
                  body={"adapter_id": "openkb-probe", "dataset_ids": ["QA-D3"], "level": "T2",
                        "shared_run": REAL_ANCHOR})
        http_checks["viewer_write"] = {"status": v[0], "ms": v[2], "body": v[1]}
        # Real historical anchor is accepted; the real bound runner will then fail honestly
        # because no probe/metric/LLM tokens/services are configured in this isolated runtime.
        r = _http(base, "/api/v1/runs", method="POST", user=qa1, password=by_user[qa1],
                  body={"adapter_id": "openkb-probe", "dataset_ids": ["QA-D3"], "level": "T2",
                        "shared_run": REAL_ANCHOR, "report_format": "markdown"})
        http_checks["real_anchor_submit"] = {"status": r[0], "ms": r[2], "body": r[1]}
        run_code = (r[1].get("data") or {}).get("run_id")
        detail = None
        if run_code:
            deadline = time.time() + 60
            while time.time() < deadline:
                d = _http(base, f"/api/v1/runs/{run_code}", user=qa1, password=by_user[qa1])
                detail = d[1].get("data") if isinstance(d[1], dict) else None
                if detail and detail.get("status") in ("completed", "failed"):
                    break
                time.sleep(0.25)
            logs = _http(base, f"/api/v1/runs/{run_code}/logs", user=qa1, password=by_user[qa1])
            http_checks["run_detail"] = {"run_id": run_code, "data": detail,
                                          "logs": (logs[1].get("data") or {}).get("items", [])[:30]}
        # Direct DB readback of recorded anchor + meta.
        cdb = sqlite3.connect(db_path)
        cdb.row_factory = sqlite3.Row
        try:
            run_rows = [dict(r) for r in cdb.execute(
                "SELECT run_code,status,error_message,level FROM run ORDER BY id"
            )]
            meta_rows = [dict(r) for r in cdb.execute(
                "SELECT run_id,shared_run,anchor_kind,request_id FROM management_run_meta ORDER BY run_id"
            )]
        finally:
            cdb.close()
        http_checks["db_readback"] = {"runs": run_rows, "meta": meta_rows,
                                      "db": str(db_path)}
    finally:
        health = _run([python, "-B", str(control), "health", "--runtime", str(runtime)], cwd=root)
        (out / "health.log").write_text(health["stdout"] + "\n[stderr]\n" + health["stderr"], encoding="utf-8")
        result["health_cli_exit"] = health["exit"]
        stop = _run([python, "-B", str(control), "stop", "--runtime", str(runtime)], cwd=root)
        (out / "stop.log").write_text(stop["stdout"] + "\n[stderr]\n" + stop["stderr"], encoding="utf-8")
        result["stop_exit"] = stop["exit"]

    # Real browser: Playwright + installed Chrome.  Restart the same runtime for
    # the browser leg (the finally block above stopped the first server).
    restart = _run([python, "-B", str(control), "start", "--runtime", str(runtime)], cwd=root, timeout=300)
    (out / "restart_for_browser.log").write_text(restart["stdout"] + "\n[stderr]\n" + restart["stderr"], encoding="utf-8")
    result["restart_exit"] = restart["exit"]
    if restart["exit"] != 0:
        result["browser_error"] = "restart failed"
        (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return 2
    try:
        from playwright.sync_api import sync_playwright

        browser_log: dict = {}
        with sync_playwright() as p:
            browser = _launch_browser(p, browser_path)
            context = browser.new_context(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
            page = context.new_page()
            page.goto(base + "/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_selector("#login-view", state="visible", timeout=30000)
            browser_log["login_gate_visible"] = True
            page.screenshot(path=str(out / "01_login.png"), full_page=True)
            page.fill("#login-username", qa1)
            page.fill("#login-password", by_user[qa1])
            page.click("#login-btn")
            page.wait_for_selector("#app-view:not(.hidden)", timeout=30000)
            page.wait_for_timeout(2500)
            browser_log["app_visible"] = page.locator("#app-view").is_visible()
            browser_log["formal_governance_visible"] = page.locator("#formal-governance").is_visible()
            # Scenario select state in formal mode.
            browser_log["scenario_options"] = page.eval_on_selector_all(
                "#run-scenario option", "els => els.map(e => ({value:e.value, text:e.textContent, disabled:e.disabled, selected:e.selected}))",
            )
            browser_log["selected_scenario"] = page.locator("#run-scenario").input_value()
            browser_log["dataset_value"] = page.locator("#run-dataset").input_value()
            page.screenshot(path=str(out / "02_after_login_scenarios.png"), full_page=True)
            # Real-anchor run via the page button (will fail honestly without live services).
            page.click("#run-go")
            page.wait_for_timeout(3000)
            browser_log["run_status_text"] = page.locator("#run-status").inner_text() if page.locator("#run-status").count() else ""
            browser_log["run_log_text"] = (page.locator("#run-log").inner_text()[:1200]
                                           if page.locator("#run-log").count() else "")
            page.screenshot(path=str(out / "03_real_anchor_run_attempt.png"), full_page=True)
            # Constructed option is disabled in formal mode; a forced JS change must still be
            # rejected by the server (attempt via page fetch with the session cookie).
            browser_log["constructed_disabled"] = page.eval_on_selector_all(
                "#run-scenario option", "els => els.filter(e => e.dataset.scenarioKind === 'constructed').map(e => e.disabled)",
            )
            forced = page.evaluate(
                """async (anchor) => {
                    const r = await fetch('/api/v1/runs', {method:'POST', credentials:'same-origin',
                      headers:{'Content-Type':'application/json'},
                      body: JSON.stringify({adapter_id:'openkb-probe', dataset_ids:['QA-D1'], level:'T2', shared_run:anchor})});
                    let b = null; try { b = await r.json(); } catch(e) {}
                    return {status:r.status, code:b && b.code, data:b && b.data};
                }""", CONSTRUCTED,
            )
            browser_log["forced_constructed_fetch"] = forced
            page.click("#logout-btn")
            page.wait_for_timeout(1200)
            browser_log["login_gate_visible_after_logout"] = page.locator("#login-view").is_visible()
            page.screenshot(path=str(out / "04_after_logout.png"), full_page=True)
            # Unauthenticated API from a fresh browser context.
            fresh = browser.new_context()
            api_page = fresh.new_page()
            resp = api_page.goto(base + "/api/v1/runs", wait_until="domcontentloaded")
            browser_log["unauth_runs_status"] = resp.status if resp else None
            fresh.close()
            context.close()
            browser.close()
        (out / "browser_result.json").write_text(json.dumps(browser_log, ensure_ascii=False, indent=2), encoding="utf-8")
        result["browser"] = browser_log
    except Exception as exc:  # noqa: BLE001
        result["browser_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        stop2 = _run([python, "-B", str(control), "stop", "--runtime", str(runtime)], cwd=root)
        (out / "stop_after_browser.log").write_text(stop2["stdout"] + "\n[stderr]\n" + stop2["stderr"], encoding="utf-8")
        result["stop_after_browser_exit"] = stop2["exit"]
    (out / "http_checks.json").write_text(json.dumps(http_checks, ensure_ascii=False, indent=2), encoding="utf-8")
    result["http_checks"] = http_checks
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "init_exit": result.get("init_exit"), "start_exit": result.get("start_exit"),
        "constructed_status": (http_checks.get("constructed_direct") or {}).get("status"),
        "viewer_status": (http_checks.get("viewer_write") or {}).get("status"),
        "real_submit_status": (http_checks.get("real_anchor_submit") or {}).get("status"),
        "run_detail": (http_checks.get("run_detail") or {}).get("data", {}).get("status") if (http_checks.get("run_detail") or {}).get("data") else None,
        "browser_ok": "browser_error" not in result,
    }, ensure_ascii=False, indent=2))
    return 0 if "browser_error" not in result else 1


if __name__ == "__main__":
    raise SystemExit(main())
