"""Unified A+B frontend guard: one web/evolution.html for both backends.

Scope
-----
* Static invariants: single ``web/evolution.html`` entry, old ``web/formal`` copy
  removed, ``formal_server`` mounts ``ROOT/web`` like ``serve_agent``, A demo
  DOM/JS markers and B governance markers both kept, demo-only headers gated.
* In-process FastAPI ``TestClient`` for the real ``serve_agent.build_service``
  assembly on a fresh temporary database (local demo mode, no login).
* In-process ``TestClient`` for the real ``formal_server.main()`` assembly with
  ``uvicorn.run`` intercepted (no socket bound): 401 anonymous/demo-only,
  unified page via ``/``, login/cookie/me/logout, A API availability.
* Optional Node ``vm`` harness (``unified_web_page_harness.js``) exercising the
  page's real inline JS with a stub DOM/fetch.  It is NOT a real browser: CSS
  layout, real cookie jars, actual click dispatch and visual regressions are
  explicitly out of scope.
"""
from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "web"
PAGE = WEB / "evolution.html"
HARNESS = Path(__file__).resolve().parent / "unified_web_page_harness.js"


def _page_text() -> str:
    return PAGE.read_text(encoding="utf-8")


def _assert_unified_markers(text: str) -> None:
    """A demo baseline markers + B formal governance markers must coexist."""
    a_markers = [
        'id="run-card"', 'id="run-go"', 'id="detail-modal"', 'id="queue-list"',
        "function openDetail", "function renderDetail", "function doStartRun",
        "function pollRun", "function renderSteps", "function renderHero",
        "const APPROVERS", "let CURRENT_USER", "/runs", "/evolution/loops",
        "/change-requests",
    ]
    b_markers = [
        'id="login-view"', 'id="login-form"', 'id="who-user"', 'id="who-role"',
        'id="logout-btn"', 'id="readiness"', 'id="cap-detail"',
        "request('/auth/login'", "request('/auth/me')", "request('/auth/logout'",
        "fetch(API + '/health'", "fetch(API + '/capabilities'",
        "运行与正式能力", "正式变更治理台", "signing_preflight", "resume",
        "续办实施", "implementation_result", "recovery_issues",
        "rollback_recovery_archive", "恢复归档 · rollback_recovery_archive",
        "verification_progress", "timeline", "rollback_status",
        "execution_capability", "allowed_actions",
    ]
    missing_a = [marker for marker in a_markers if marker not in text]
    missing_b = [marker for marker in b_markers if marker not in text]
    assert not missing_a, f"A demo markers lost: {missing_a}"
    assert not missing_b, f"B governance markers lost: {missing_b}"


def test_single_page_entry_and_both_servers_mount_root_web() -> None:
    pages = sorted(WEB.rglob("evolution.html"))
    assert pages == [PAGE], f"evolution.html must be the single page: {pages}"
    assert not (WEB / "formal").exists(), "old web/formal copy must be removed"

    formal_text = (ROOT / "formal_server.py").read_text(encoding="utf-8")
    serve_text = (ROOT / "serve_agent.py").read_text(encoding="utf-8")
    api_app_text = (ROOT / "src/openkb_eval/evolve/management/api_app.py").read_text(encoding="utf-8")
    page_text = _page_text()
    for label, text in (
        ("formal_server.py", formal_text), ("serve_agent.py", serve_text),
        ("web/evolution.html", page_text),
    ):
        assert "web/formal" not in text and 'web" / "formal' not in text, (
            f"{label} still references the retired formal copy"
        )

    assert 'web_dir=str(ROOT / "web")' in formal_text
    assert 'ROOT = Path(__file__).resolve().parent' in formal_text
    assert 'WEB = ROOT / "web"' in serve_text
    assert 'web_dir=str(WEB)' in serve_text
    assert 'app.mount("/static", StaticFiles(directory=str(web)), name="web-static")' in api_app_text
    assert 'RedirectResponse(url="/static/evolution.html")' in api_app_text

    # Both server entries resolve to the same physical file.
    assert (ROOT / "web" / "evolution.html").resolve() == PAGE.resolve()
    assert (ROOT / "web" / "formal" / "evolution.html").exists() is False

    assert "<title>进化中心 · OpenKB-Eval</title>" in page_text
    _assert_unified_markers(page_text)


def test_demo_identity_headers_are_local_mode_only() -> None:
    text = _page_text()
    demo_occurrences = [m.start() for m in re.finditer(r"X-Demo-User", text)]
    role_occurrences = [m.start() for m in re.finditer(r"X-Role", text)]
    assert len(demo_occurrences) == 1, f"X-Demo-User must exist only as the local demo header literal, count={len(demo_occurrences)}"
    assert len(role_occurrences) == 1, f"X-Role must exist only as the local demo header literal, count={len(role_occurrences)}"

    demo_body = re.search(r"function demoHeaders\(\)\s*\{(.*?)\n\}", text, re.S)
    headers_body = re.search(r"function HEADERS\(\)\s*\{(.*?)\n\}", text, re.S)
    assert demo_body is not None and headers_body is not None
    assert "X-Demo-User" in demo_body.group(1) and "X-Role" in demo_body.group(1)
    assert "MODE === 'local' ? demoHeaders() : {}" in headers_body.group(1)
    # The demo literals must not leak into the mode-independent request layer,
    # the boot probe, health/capabilities fetches, or the login/logout calls.
    request_body = re.search(r"async function request\(path, options\)\s*\{(.*?)\n\}", text, re.S)
    assert request_body is not None and "HEADERS()" in request_body.group(1)
    assert "X-Demo-User" not in request_body.group(1)
    detect_body = re.search(r"async function detectBackendMode\(\)\s*\{(.*?)\n\}", text, re.S)
    assert detect_body is not None and "X-Demo-User" not in detect_body.group(1) and "HEADERS()" not in detect_body.group(1)
    assert "credentials: 'same-origin'" in text


def test_page_is_self_contained_and_ids_are_unique() -> None:
    raw = PAGE.read_bytes()
    text = raw.decode("utf-8")
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert text.lstrip().lower().startswith("<!doctype html>")
    assert not re.search(r"<script\b[^>]*\bsrc\s*=", text, re.I)
    assert not re.search(r"<link\b[^>]*\brel\s*=\s*['\"]?stylesheet", text, re.I)
    assert not re.search(r"https?://", text), "page must not load external resources or call external services"
    assert len(re.findall(r"<script(?:\s[^>]*)?>", text)) == 1

    static_ids = re.findall(r'\bid="([A-Za-z][A-Za-z0-9_-]*)"', text)
    duplicates = sorted({name for name in static_ids if static_ids.count(name) > 1})
    assert duplicates == [], f"duplicate static DOM ids: {duplicates}"
    for required_id in (
        "login-view", "login-form", "app-view", "formal-governance", "global-error",
        "run-card", "detail-modal", "queue-list", "proposal-list", "proposal-count",
    ):
        assert required_id in static_ids, f"missing static id={required_id}"

    # CSS must not accidentally let `.hidden` lose to `display:flex` on the shell/login.
    assert "[hidden]{display:none!important}" in text
    assert ".hidden{display:none!important}" in text


def test_node_vm_harness_covers_local_and_formal_js_paths() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; real browser/JS DOM behavior was not run")
    done = subprocess.run(
        [node, str(HARNESS), str(PAGE)], capture_output=True, text=True,
        encoding="utf-8", timeout=120, check=False,
    )
    if done.returncode != 0:
        try:
            payload = json.loads(done.stdout)
            failed = [item for item in payload.get("checks", []) if not item.get("ok")]
            detail = "; ".join(f"{item.get('name')}: {item.get('detail')}" for item in failed)
        except Exception:
            detail = (done.stdout + "\n" + done.stderr)[-2000:]
        pytest.fail(f"unified page JS harness failed: {detail}")
    payload = json.loads(done.stdout)
    assert payload["failed"] == 0 and payload["total"] >= 50, payload
    names = {item["name"] for item in payload["checks"]}
    assert any(name.startswith("local:") for name in names)
    assert any(name.startswith("formal:") for name in names)
    assert "formal: NO request ever carries X-Demo-User or X-Role" in names
    assert "local: all post-detection calls carry X-Demo-User" in names
    assert "formal: resume sends POST to /change-requests/{id}/resume" in names
    assert "formal: logout returns to login view" in names


def test_f3_0012_scope_does_not_claim_fastgpt_remote_effect() -> None:
    """F3: 0012 仅操作本地 results/wiki_retrieval_config.json。

    前端不得按 target_name 的 retrieval 字样推断“FastGPT 知识库检索能力”，
    也不得把 APPLIED 直接显示为“已生效/已确认生效（远端有效）”。
    """
    text = _page_text()
    # 旧误导口径必须移除。
    assert "被测系统（FastGPT 知识库）的检索能力" not in text
    assert "执行回执已确认生效（APPLIED）" not in text
    assert "APPLIED: '已生效'" not in text
    # APPLIED / resume toasts must not claim the target took effect remotely.
    assert "已确认真实实施生效" not in text
    assert "执行回执已确认生效。" not in text
    assert "变更进入生效队列" not in text
    # 新口径必须存在：按 target_type 区分本地配置对象，APPLIED 显示为“已实施”。
    assert "本地配置变更（" in text
    assert "APPLIED: '已实施'" in text
    assert "无远端（FastGPT）生效证据" in text
    assert "写入本地 JSON 状态文件，不代表远端生效" in text


# --------------------------------------------------------------------------- #
# Local serve_agent mode: real build_service on a fresh temp DB
# --------------------------------------------------------------------------- #
def test_local_serve_agent_serves_unified_page_without_login(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    import serve_agent
    from openkb_eval.evolve.management.api_app import create_management_app

    service = serve_agent.build_service(tmp_path / "mgmt.sqlite")
    try:
        app = create_management_app(service, web_dir=str(serve_agent.WEB), identity=serve_agent.identity)
        with TestClient(app, follow_redirects=False) as client, TestClient(app) as follow:
            redirect = client.get("/")
            assert redirect.status_code in (302, 307)
            assert redirect.headers.get("location") == "/static/evolution.html"

            page = client.get("/static/evolution.html")
            assert page.status_code == 200
            assert page.headers["content-type"].startswith("text/html")
            assert page.content == PAGE.read_bytes()
            page_text = page.text
            _assert_unified_markers(page_text)
            assert "本地演示 · serve_agent" in page_text and "正式变更治理台" in page_text
            assert "request('/auth/login'" in page_text  # unified page ships both paths

            root = follow.get("/")
            assert root.status_code == 200
            assert root.url.path == "/static/evolution.html"
            assert root.content == PAGE.read_bytes()

            # No login endpoints in local serve_agent; the page must classify it as local.
            assert client.get("/api/v1/auth/me").status_code == 404
            assert client.get("/api/v1/health").status_code == 404
            assert client.get("/api/v1/capabilities").status_code == 404

            # A APIs work anonymously (local demo identity is applied server-side by
            # serve_agent.identity; the page additionally sends the demo selector header).
            for path in (
                "/api/v1/change-requests", "/api/v1/evolution/loops/current",
                "/api/v1/evolution/archive", "/api/v1/runs",
            ):
                resp = client.get(path)
                assert resp.status_code == 200, f"local GET {path} -> {resp.status_code}"
                body = resp.json()
                assert body.get("code") == 0, f"local GET {path} envelope: {body}"

            demo = client.get(
                "/api/v1/change-requests",
                headers={"X-Demo-User": "reviewer_b", "X-Role": "operator"},
            )
            assert demo.status_code == 200 and demo.json().get("code") == 0
            # The queue list shape the page consumes.
            assert isinstance(demo.json()["data"].get("items"), list)
    finally:
        service.close()


# --------------------------------------------------------------------------- #
# Formal formal_server.main() assembly: uvicorn intercepted, fresh DB
# --------------------------------------------------------------------------- #
@pytest.fixture
def formal_main_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Assemble the real formal_server.main() app without binding a socket.

    Only an ephemeral in-memory service account is generated per run.  Its
    password/token/cookie are never printed or written to disk; ``load_accounts``
    is replaced so no accounts file is read.
    """
    import formal_server as fs
    from openkb_eval.agent_core.agent_settings import Approver
    from openkb_eval.evolve.approval_guard import ApprovalRoster

    username = "unify_probe_operator"
    password = secrets.token_urlsafe(32)
    accounts = {username: {"password": password, "role": "quality"}}
    roster = ApprovalRoster(approvers=(
        Approver(username, "quality"), Approver("unify_probe_ops", "operations"),
    ))
    captured: dict[str, object] = {}
    run_calls: list[dict[str, object]] = []
    real_service = fs.FormalManagementService

    class CapturingService(real_service):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured["service"] = self

    def fake_run(app, **kwargs):
        run_calls.append({"host": kwargs.get("host"), "port": kwargs.get("port")})
        captured["app"] = app

    db = tmp_path / "handoff.sqlite"
    db.write_bytes(b"")
    calibration = tmp_path / "calibration.json"
    calibration.write_text(json.dumps({
        "judge_version": "v1", "prompt_version": "p1",
        "canary_band": {"lower": 0.8, "upper": 1.0}, "iaa_kappa": 0.65,
    }), encoding="utf-8")

    monkeypatch.setattr(fs, "load_accounts", lambda _path: (accounts, roster))
    monkeypatch.setattr(fs, "FormalManagementService", CapturingService)
    # uvicorn.run is intercepted; no TCP port is bound and no external service starts.
    monkeypatch.setattr(fs, "uvicorn", types.SimpleNamespace(run=fake_run))
    monkeypatch.setattr(sys, "argv", [
        "formal_server.py", "--db", str(db),
        "--accounts", str(tmp_path / "accounts.unused.json"),
        "--calibration", str(calibration),
    ])
    fs.main()
    assert captured.get("app") is not None and len(run_calls) == 1
    try:
        yield captured["app"], username, password
    finally:
        service = captured.get("service")
        if service is not None:
            try:
                service.close()
            except Exception:
                pass


def test_formal_main_unified_page_auth_and_local_apis(formal_main_app) -> None:
    from fastapi.testclient import TestClient

    app, username, password = formal_main_app
    with TestClient(app, follow_redirects=False) as anon, TestClient(app) as follow:
        # Unified page served through the A host redirect, identical to local mode bytes.
        root = follow.get("/")
        assert root.status_code == 200
        assert root.url.path == "/static/evolution.html"
        assert root.content == PAGE.read_bytes()
        _assert_unified_markers(root.text)
        assert "本地演示 · serve_agent" in root.text and "正式变更治理台" in root.text

        static_page = anon.get("/static/evolution.html")
        assert static_page.status_code == 200
        assert static_page.headers["content-type"].startswith("text/html")
        assert static_page.content == PAGE.read_bytes()
        assert "authorization" not in {key.lower() for key in static_page.request.headers}

        # Anonymous /auth/me -> 401; page's mode probe classifies this as formal.
        me_anon = anon.get("/api/v1/auth/me")
        assert me_anon.status_code == 401
        assert me_anon.json().get("code") == 1003

        # Public readiness endpoints stay public (used before/after login by the page).
        health = anon.get("/api/v1/health")
        assert health.status_code == 200 and health.json().get("status") == "ok"
        assert health.json().get("service") == "formal-management"
        caps = anon.get("/api/v1/capabilities")
        assert caps.status_code == 200 and caps.json().get("code") == 0
        assert isinstance(caps.json()["data"].get("capabilities"), list)

        # Demo identity headers are disposable in formal mode: they never authenticate.
        demo_headers = {"X-Demo-User": "alice", "X-Role": "operator"}
        for path in (
            "/api/v1/change-requests?limit=200", "/api/v1/runs",
            "/api/v1/evolution/loops/current", "/api/v1/auth/me",
        ):
            resp = anon.get(path, headers=demo_headers)
            assert resp.status_code == 401, f"formal GET {path} with demo headers -> {resp.status_code}"

        # Login -> HttpOnly cookie session -> me -> A/B APIs -> logout -> revoked.
        with TestClient(app, follow_redirects=False) as authed:
            bad = authed.post("/api/v1/auth/login", json={"username": username, "password": "not-the-password"})
            assert bad.status_code == 401
            assert authed.get("/api/v1/auth/me").status_code == 401

            login = authed.post("/api/v1/auth/login", json={"username": username, "password": password})
            assert login.status_code == 200 and login.json().get("code") == 0
            cookie = login.headers.get("set-cookie", "")
            assert "evalagent_session=" in cookie and "httponly" in cookie.lower()
            assert login.json().get("data", {}).get("username") == username
            # Token is not logged or printed anywhere; only assert its presence.
            assert login.json().get("data", {}).get("token")

            me = authed.get("/api/v1/auth/me")
            assert me.status_code == 200
            assert me.json()["data"]["username"] == username
            assert me.json()["data"]["approval_role"] == "quality"

            # A inherited management APIs remain usable under the formal session.
            for path in (
                "/api/v1/change-requests?limit=200", "/api/v1/runs",
                "/api/v1/evolution/loops/current", "/api/v1/evolution/archive",
            ):
                resp = authed.get(path)
                assert resp.status_code == 200, f"formal authed GET {path} -> {resp.status_code}"
                assert resp.json().get("code") == 0
            assert authed.get("/api/v1/change-requests?limit=200").json()["data"]["items"] == []

            # Demo headers sent alongside a valid cookie must not change the authenticated identity.
            spoof = authed.get("/api/v1/auth/me", headers={"X-Demo-User": "reviewer_b", "X-Role": "operator"})
            assert spoof.status_code == 200 and spoof.json()["data"]["username"] == username

            logout = authed.post("/api/v1/auth/logout", json={})
            assert logout.status_code == 200
            assert logout.json().get("data", {}).get("logged_out") is True
            assert authed.get("/api/v1/auth/me").status_code == 401
            assert authed.get("/api/v1/change-requests?limit=200").status_code == 401
