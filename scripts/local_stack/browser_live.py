"""Real-browser observation of a live five-stage run on the assembled local stack."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8127"
LS = Path(r"D:\学习\KEYAN\openkb-eval_src\_local_stack")
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else LS / "browser_evidence"
OUT.mkdir(parents=True, exist_ok=True)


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
    log: dict = {}
    with sync_playwright() as p:
        browser = launch(p)
        context = browser.new_context(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
        page = context.new_page()
        page.goto(BASE + "/", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("#login-view", state="visible", timeout=30000)
        log["login_gate_visible"] = True
        page.fill("#login-username", "QA1")
        page.fill("#login-password", pw["QA1"])
        page.click("#login-btn")
        page.wait_for_selector("#app-view:not(.hidden)", timeout=30000)
        page.wait_for_timeout(2500)
        log["app_visible"] = page.locator("#app-view").is_visible()
        log["formal_governance_visible"] = page.locator("#formal-governance").is_visible()
        log["selected_scenario"] = page.locator("#run-scenario").input_value()
        log["dataset_value"] = page.locator("#run-dataset").input_value()
        page.screenshot(path=str(OUT / "01_before_live_run.png"), full_page=True)
        page.click("#run-go")
        # poll API from the same browser session
        deadline = 240
        last = None
        stages_seen: list[dict] = []
        shots = 0
        for i in range(int(deadline / 1.5)):
            page.wait_for_timeout(1500)
            info = page.evaluate(
                """async () => {
                    const r = await fetch('/api/v1/runs?limit=3', {credentials:'same-origin'});
                    const b = await r.json(); const items = (b.data && (b.data.items || b.data)) || [];
                    if (!items.length) return null;
                    const id = items[0].run_id || items[0].run_code || items[0].id;
                    const d = await fetch('/api/v1/runs/'+encodeURIComponent(id), {credentials:'same-origin'});
                    const db = await d.json();
                    return {id, detail: db.data || null};
                }"""
            )
            if not info:
                continue
            data = info.get("detail") or {}
            status = data.get("status")
            live = data.get("live_stage")
            if live and (not stages_seen or stages_seen[-1].get("name") != live.get("name") or stages_seen[-1].get("round") != live.get("round") or stages_seen[-1].get("stage") != live.get("stage")):
                stages_seen.append({"name": live.get("name"), "stage": live.get("stage"), "round": live.get("round"),
                                    "updated_at": live.get("updated_at")})
                if shots < 5:
                    page.wait_for_timeout(700)
                    page.screenshot(path=str(OUT / f"02_live_stage_{shots+1}_{live.get('name')}.png"), full_page=True)
                    shots += 1
            last = {"id": info.get("id"), "status": status, "live_stage": live,
                    "progress": data.get("progress"), "error_message": data.get("error_message")}
            if status in ("completed", "failed"):
                break
        log["run"] = last
        log["stages_observed"] = stages_seen
        page.wait_for_timeout(1200)
        page.screenshot(path=str(OUT / "03_after_live_run.png"), full_page=True)
        log["body_text_sample"] = page.locator("body").inner_text()[:1500]
        # open the first proposal detail if present
        try:
            cards = page.locator(".chg-card").count()
            log["proposal_cards"] = cards
            if cards:
                page.locator(".detail-open").first.click()
                page.wait_for_selector("#detail-modal.show", timeout=15000)
                page.wait_for_timeout(1200)
                log["detail_modal_visible"] = page.locator("#detail-modal").is_visible()
                log["detail_text_sample"] = page.locator("#detail-body").inner_text()[:1500]
                page.screenshot(path=str(OUT / "04_proposal_detail.png"), full_page=True)
        except Exception as exc:  # noqa: BLE001
            log["detail_error"] = f"{type(exc).__name__}: {exc}"
        try:
            page.click("#logout-btn")
            page.wait_for_timeout(1000)
            log["login_gate_after_logout"] = page.locator("#login-view").is_visible()
        except Exception as exc:  # noqa: BLE001
            log["logout_error"] = f"{type(exc).__name__}: {exc}"
        # unauth check from fresh context
        fresh = browser.new_context()
        resp = fresh.new_page().goto(BASE + "/api/v1/runs", wait_until="domcontentloaded")
        log["unauth_runs_status"] = resp.status if resp else None
        fresh.close()
        context.close()
        browser.close()
    (OUT / "browser_result.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: log.get(k) for k in ("login_gate_visible", "app_visible", "proposal_cards", "run", "stages_observed", "login_gate_after_logout", "unauth_runs_status")}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
