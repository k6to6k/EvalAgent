"""Quick real-browser login/logout + unauth gate check (no modal)."""
from __future__ import annotations

import json
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8127"
LS = Path(r"D:\学习\KEYAN\openkb-eval_src\_local_stack")
OUT = LS / "browser_evidence"


def launch(p):
    for kwargs in ({"channel": "chrome"},
                   {"executable_path": r"C:\Program Files\Google\Chrome\Application\chrome.exe"},
                   {"channel": "msedge"}):
        try:
            return p.chromium.launch(headless=True, args=["--no-sandbox"], **kwargs)
        except Exception:
            continue
    raise RuntimeError("no browser")


def main() -> int:
    accounts = json.loads((LS / "runtime" / "accounts.json").read_text(encoding="utf-8-sig"))
    pw = {a["username"]: a["password"] for a in accounts}
    log = {}
    with sync_playwright() as p:
        browser = launch(p)
        ctx = browser.new_context(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
        page = ctx.new_page()
        page.goto(BASE + "/", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("#login-view", state="visible", timeout=30000)
        log["login_gate_visible"] = True
        page.fill("#login-username", "QA1")
        page.fill("#login-password", pw["QA1"])
        page.click("#login-btn")
        page.wait_for_selector("#app-view:not(.hidden)", timeout=30000)
        page.wait_for_timeout(2000)
        log["app_visible"] = page.locator("#app-view").is_visible()
        log["proposal_cards"] = page.locator(".chg-card").count()
        page.screenshot(path=str(OUT / "05_home_after_real_run.png"), full_page=True)
        page.click("#logout-btn")
        page.wait_for_timeout(1200)
        log["login_gate_visible_after_logout"] = page.locator("#login-view").is_visible()
        page.screenshot(path=str(OUT / "06_after_logout.png"), full_page=True)
        fresh = browser.new_context()
        resp = fresh.new_page().goto(BASE + "/api/v1/runs", wait_until="domcontentloaded")
        log["unauth_runs_status"] = resp.status if resp else None
        fresh.close()
        ctx.close()
        browser.close()
    (OUT / "browser_logout.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(log, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
