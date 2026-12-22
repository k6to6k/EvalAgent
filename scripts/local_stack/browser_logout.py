"""Quick real-browser login/logout + unauth gate check (no modal).

Overrides (CLI flag > env var > default):
  --base-url   OPENKB_LOCAL_BASE_URL      stack base URL (default http://127.0.0.1:8127)
  --stack-dir  OPENKB_LOCAL_STACK_DIR     local stack dir (default <repo root>/_local_stack)
  --accounts   OPENKB_LOCAL_ACCOUNTS_FILE accounts JSON (default <stack-dir>/runtime/accounts.json)
  --out        OPENKB_LOCAL_OUT_DIR       evidence dir (default <stack-dir>/browser_evidence)
  --browser    OPENKB_BROWSER_EXECUTABLE  Chrome/Chromium executable (default: auto-detect)

Auto-detection tries Playwright's own lookup, then channel chrome/msedge, then
common OS install locations.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASE = "http://127.0.0.1:8127"


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else None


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


def launch(p, browser: str | None = None):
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Quick real-browser login/logout + unauth gate check (no modal).",
    )
    ap.add_argument("--base-url", help="stack base URL (default: $OPENKB_LOCAL_BASE_URL or http://127.0.0.1:8127)")
    ap.add_argument("--stack-dir", type=Path, help="local stack dir (default: $OPENKB_LOCAL_STACK_DIR or <repo>/_local_stack)")
    ap.add_argument("--accounts", type=Path, help="accounts JSON file (default: $OPENKB_LOCAL_ACCOUNTS_FILE or <stack-dir>/runtime/accounts.json)")
    ap.add_argument("--out", type=Path, help="evidence output dir (default: $OPENKB_LOCAL_OUT_DIR or <stack-dir>/browser_evidence)")
    ap.add_argument("--browser", help="explicit Chrome/Chromium executable (default: $OPENKB_BROWSER_EXECUTABLE, else auto-detect)")
    args = ap.parse_args(argv)
    stack = args.stack_dir or _env_path("OPENKB_LOCAL_STACK_DIR") or REPO_ROOT / "_local_stack"
    out = args.out or _env_path("OPENKB_LOCAL_OUT_DIR") or stack / "browser_evidence"
    accounts_file = args.accounts or _env_path("OPENKB_LOCAL_ACCOUNTS_FILE") or stack / "runtime" / "accounts.json"
    base = (args.base_url or os.environ.get("OPENKB_LOCAL_BASE_URL") or DEFAULT_BASE).rstrip("/")
    browser_path = args.browser or os.environ.get("OPENKB_BROWSER_EXECUTABLE") or None
    if not accounts_file.is_file():
        print(f"error: accounts file not found: {accounts_file} "
              "(set --accounts or OPENKB_LOCAL_ACCOUNTS_FILE)", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)
    accounts = json.loads(accounts_file.read_text(encoding="utf-8-sig"))
    pw = {a["username"]: a["password"] for a in accounts}
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        print(f"error: playwright is required for the browser check: {exc}", file=sys.stderr)
        return 2
    log = {}
    with sync_playwright() as p:
        try:
            browser = launch(p, browser_path)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        ctx = browser.new_context(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
        page = ctx.new_page()
        page.goto(base + "/", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("#login-view", state="visible", timeout=30000)
        log["login_gate_visible"] = True
        page.fill("#login-username", "QA1")
        page.fill("#login-password", pw["QA1"])
        page.click("#login-btn")
        page.wait_for_selector("#app-view:not(.hidden)", timeout=30000)
        page.wait_for_timeout(2000)
        log["app_visible"] = page.locator("#app-view").is_visible()
        log["proposal_cards"] = page.locator(".chg-card").count()
        page.screenshot(path=str(out / "05_home_after_real_run.png"), full_page=True)
        page.click("#logout-btn")
        page.wait_for_timeout(1200)
        log["login_gate_visible_after_logout"] = page.locator("#login-view").is_visible()
        page.screenshot(path=str(out / "06_after_logout.png"), full_page=True)
        fresh = browser.new_context()
        resp = fresh.new_page().goto(base + "/api/v1/runs", wait_until="domcontentloaded")
        log["unauth_runs_status"] = resp.status if resp else None
        fresh.close()
        ctx.close()
        browser.close()
    (out / "browser_logout.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(log, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
