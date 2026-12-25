"""N4: default-closed injection gates, D-22 protocol and paired cleanup checks."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from openkb_eval.agent_core.agent_settings import load_agent_settings
from openkb_eval.evolve.injection_drill import (
    build_drill_plan, build_injection_state, execute_injection_drill,
    recover_pending_drill, verify_cleanup_evidence, verify_drill_payload,
)
from openkb_eval.evolve.target_capability import _temporary_inject_object, build_target_capability_catalog
from openkb_eval.evolve.tools.probe_protocol import build_probe_request

ROOT = Path(__file__).resolve().parents[3]
BEIJING = timezone(timedelta(hours=8))


def _window_around_now() -> tuple[str, str]:
    now = datetime.now(BEIJING)
    return (
        (now - timedelta(hours=1)).isoformat(timespec="seconds"),
        (now + timedelta(hours=2)).isoformat(timespec="seconds"),
    )


def _settings():
    return load_agent_settings(str(ROOT / "data" / "wiki_e2e" / "agent.yaml"))


def test_default_injection_state_is_closed_and_protocol_is_known() -> None:
    state = build_injection_state(
        _settings(), env={"OPENKB_EVALAGENT_PROBE_TOKEN": "service-secret-xyz",
                          "OPENKB_EVAL_INJECT_AUTH_TOKEN": "inject-secret-xyz"}, root=ROOT,
    )
    gates = state["gates"]
    assert gates["protocol_known"] is True
    assert gates["scope"] == "__eval_inject__"
    assert gates["environment_header"] == {"name": "X-Inject-Env", "value": "test"}
    assert "inject:rollback" in gates["routes"]["rollback"]
    assert gates["window_configured"] is True
    assert gates["window_confirmed"] is False
    assert gates["credentials_available"] is True
    assert gates["paired_cleanup_authorized"] is False
    assert gates["drill_passed"] is False
    assert gates["ready_for_execution"] is False
    assert state["paired_cleanup"]["residual_requirement"] == 0
    assert any("同一 cleanup_token" in step for step in state["cleanup_steps"])
    dumped = json.dumps(state, ensure_ascii=False)
    assert "service-secret-xyz" not in dumped and "inject-secret-xyz" not in dumped


def test_d22_inject_request_requires_test_env_and_body_token() -> None:
    req = build_probe_request("probe.inject", {
        "docs": [{"doc_id": "doc-1", "text": "probe"}], "label": "injection-test-1",
        "auth_token": "inject-secret-not-for-output",
    })
    assert dict(req.headers) == {"X-Inject-Env": "test"}
    assert req.path == "/probe/v1/inject"
    assert "auth_token" in (req.body() or {})
    rollback = build_probe_request("probe.rollback", {"cleanup_token": "cleanup-1"})
    assert rollback.path == "/probe/v1/inject/rollback"
    assert rollback.body() == {"cleanup_token": "cleanup-1"}


def test_cleanup_verification_requires_ids_residual_audit_and_idempotent_repeat() -> None:
    before = {"version_hash": "ec7d57363c7795cb", "n_docs": 1618, "n_chunks": 7203}
    good = verify_cleanup_evidence(
        accepted_ids=["d1", "d2"], cleaned_ids=["d2", "d1"], residual=[],
        audit_before=before, audit_after=before,
        repeat_cleanup={"residual": 0, "already_rolled_back": True},
    )
    assert good["ok"] is True
    assert all(good["checks"].values())
    bad = verify_cleanup_evidence(
        accepted_ids=["d1", "d2"], cleaned_ids=["d1"], residual=["d2"],
        audit_before=before, audit_after={**before, "n_docs": 1619},
        repeat_cleanup={"residual": 1, "already_rolled_back": False},
    )
    assert bad["ok"] is False
    assert bad["checks"]["ids_equal"] is False
    assert bad["checks"]["residual_zero"] is False
    assert bad["checks"]["audit_restored"] is False
    assert bad["checks"]["repeat_cleanup_idempotent"] is False
    assert "停止后续写入" in bad["next_action"]


def test_drill_payload_scope_and_secret_redaction() -> None:
    payload = {
        "schema": "openkb.injection-drill-evidence.v1", "ok": True, "scope": "__eval_inject__",
        "at": "2026-12-24T14:30:00+08:00", "accepted_ids": ["d1"], "cleaned_ids": ["d1"],
        "expected_ids": ["d1"], "doc_id": "d1", "residual": [],
        "audit_before": {"version_hash": "ec7d", "n_docs": 1618, "n_chunks": 7203},
        "audit_after": {"version_hash": "ec7d", "n_docs": 1618, "n_chunks": 7203},
        "repeat_cleanup": {"residual": 0, "already_rolled_back": True},
        "post_cleanup_retrieval": {
            "checked": True, "doc_ids": [], "injected_hit": False, "query": "marker",
        },
        "cleanup_token": "must-not-leak", "auth_token": "must-not-leak",
    }
    result = verify_drill_payload(payload)
    assert result["ok"] is True
    assert result["checks"]["post_cleanup_no_hit"] is True
    dumped = json.dumps(result, ensure_ascii=False)
    assert "must-not-leak" not in dumped
    wrong = verify_drill_payload({**payload, "scope": "hnu_grad.corpus"})
    assert wrong["ok"] is False and "scope" in json.dumps(wrong["reasons"])
    no_post = {k: v for k, v in payload.items() if k != "post_cleanup_retrieval"}
    missing_post = verify_drill_payload(no_post)
    assert missing_post["ok"] is False
    assert missing_post["checks"]["post_cleanup_no_hit"] is False


def test_injected_capability_default_closed_and_all_gates_can_open_without_leaking_tokens(tmp_path: Path) -> None:
    settings = _settings()
    obj = _temporary_inject_object(settings, env={}, root=ROOT)
    assert obj["capabilities"]["writable"] is False
    codes = {b["code"] for b in obj["blocked_reasons"]}
    assert "INJECT_DISABLED" in codes
    assert obj["gates"]["protocol_known"] is True
    assert obj["gates"]["window_confirmed"] is False

    # Explicit test-only config in an isolated root: simulate all gates being
    # confirmed and make sure no credential value leaks into the catalog.
    (tmp_path / "config").mkdir()
    cfg = json.loads((ROOT / "config" / "injection_drill.json").read_text(encoding="utf-8"))
    start, end = _window_around_now()
    cfg["window"].update({
        "start": start, "end": end, "timezone": "Asia/Shanghai",
        "semantics": "[start,end)", "confirmed": True, "confirmed_by": "unit-test-only",
    })
    cfg["paired_cleanup_authorized"] = True
    cfg["actual_write_authorized"] = True
    (tmp_path / "config" / "injection_drill.json").write_text(json.dumps(cfg), encoding="utf-8")
    enabled = replace(settings, action=replace(settings.action, inject_enabled=True))
    env = {"OPENKB_EVALAGENT_PROBE_TOKEN": "service-secret-value",
           "OPENKB_EVAL_INJECT_AUTH_TOKEN": "inject-secret-value"}
    open_obj = _temporary_inject_object(enabled, env=env, root=tmp_path)
    assert open_obj["capabilities"]["writable"] is True
    assert open_obj["executor"]["methods"] == {"inject": True, "rollback": True}
    assert open_obj["gates"]["ready_for_execution"] is True
    assert open_obj["cleanup"]["paired"] is True
    assert open_obj["cleanup"]["steps"]
    dumped = json.dumps(open_obj, ensure_ascii=False)
    assert "service-secret-value" not in dumped and "inject-secret-value" not in dumped
    assert "cleanup_token" in dumped  # field name only; no token value
    # Without paired/actual authorization even with tokens the write stays closed.
    cfg["paired_cleanup_authorized"] = False
    (tmp_path / "config" / "injection_drill.json").write_text(json.dumps(cfg), encoding="utf-8")
    closed = _temporary_inject_object(enabled, env=env, root=tmp_path)
    assert closed["capabilities"]["writable"] is False
    catalog = build_target_capability_catalog(
        settings=closed["_settings"] if "_settings" in closed else enabled,
        router=None, binding={}, env=env, root=tmp_path,
    )
    inject = next(o for o in catalog["objects"] if o["object_id"] == "temporary_inject")
    assert inject["capabilities"]["writable"] is False


def _open_drill_config(tmp_path: Path, *, start: str | None = None, end: str | None = None) -> None:
    (tmp_path / "config").mkdir(exist_ok=True)
    cfg = json.loads((ROOT / "config" / "injection_drill.json").read_text(encoding="utf-8"))
    default_start, default_end = _window_around_now()
    cfg["window"].update({
        "start": start or default_start, "end": end or default_end,
        "timezone": "Asia/Shanghai", "semantics": "[start,end)",
        "confirmed": True, "confirmed_by": "unit-test-only",
    })
    cfg["paired_cleanup_authorized"] = True
    cfg["actual_write_authorized"] = True
    (tmp_path / "config" / "injection_drill.json").write_text(json.dumps(cfg), encoding="utf-8")


def test_drill_plan_dry_run_and_blocked_execute_never_touch_network(tmp_path: Path) -> None:
    base = _settings()
    settings = replace(base, action=replace(base.action, inject_enabled=True))
    plan = build_drill_plan(settings, env={}, root=ROOT)
    assert plan["dry_run"] is True and plan["ready_for_execution"] is False
    assert "window_not_final_confirmed" in plan["blockers"]
    assert plan["authorization"]["eval_side_in_principle"] is True
    assert plan["authorization"]["paired_cleanup_required"] is True
    assert plan["authorization"]["d22_both_tokens_required"] is True
    assert "hnu_grad.corpus 版本切换" in plan["authorization"]["explicitly_not_authorized"]
    assert plan["tokens_required_env"] == ["OPENKB_EVALAGENT_PROBE_TOKEN", "OPENKB_EVAL_INJECT_AUTH_TOKEN"]
    dumped = json.dumps(plan, ensure_ascii=False)
    assert "service-secret" not in dumped and "inject-secret" not in dumped

    called = []

    def handler(request):  # pragma: no cover - must not be called while blocked
        called.append(str(request.url))
        raise AssertionError("blocked execute must not open a request")

    blocked = execute_injection_drill(
        settings, env={"OPENKB_EVALAGENT_PROBE_TOKEN": "service-secret-xyz",
                       "OPENKB_EVAL_INJECT_AUTH_TOKEN": "inject-secret-xyz"},
        root=ROOT, transport=httpx.MockTransport(handler),
    )
    assert blocked["blocked"] is True and blocked["ok"] is False
    assert called == []
    assert "service-secret-xyz" not in json.dumps(blocked) and "inject-secret-xyz" not in json.dumps(blocked)
    assert "window_not_final_confirmed" in blocked["blockers"]


def test_execute_drill_with_all_gates_open_runs_d22_pair_cleanup_and_audit_restore(tmp_path: Path) -> None:
    _open_drill_config(tmp_path)
    base = _settings()
    settings = replace(base, action=replace(base.action, inject_enabled=True))
    env = {"OPENKB_EVALAGENT_PROBE_TOKEN": "svc-secret-xyz", "OPENKB_EVAL_INJECT_AUTH_TOKEN": "inj-secret-xyz"}
    seen: list[tuple[str, str, dict | None]] = []
    injected: dict[str, str] = {}
    audit_count = {"n": 0}
    rollback_count = {"n": 0}
    recovery_dir = tmp_path / "recovery"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, path, body))
        assert request.headers.get("Authorization") == "Bearer svc-secret-xyz"
        assert "collection" not in (body or {})
        assert not any(
            isinstance(doc, dict) and ("collection" in doc or "collectionName" in doc)
            for doc in ((body or {}).get("docs") or [])
        )
        env200 = {"ok": True, "probe_version": "1.0.0"}
        if path.endswith("/audit"):
            assert body == {"scopes": ["corpus_stats"]}
            audit_count["n"] += 1
            return httpx.Response(200, json={**env200, "data": {
                "latency_ms": 1,
                "corpus_stats": {"version_hash": "ec7d57363c7795cb", "n_docs": 1618, "n_chunks": 7203},
            }})
        if path.endswith("/inject"):
            assert request.headers.get("X-Inject-Env") == "test"
            assert set(body) == {"docs", "label", "auth_token"}
            assert body["docs"] == [{"doc_id": body["docs"][0]["doc_id"], "text": body["docs"][0]["text"]}]
            assert body is not None and body["auth_token"] == "inj-secret-xyz" and body["label"]
            doc_id = body["docs"][0]["doc_id"]
            injected["doc_id"] = doc_id
            return httpx.Response(200, json={**env200, "data": {
                "accepted_ids": [doc_id], "rejected": [], "cleanup_token": "cleanup-secret-xyz",
            }})
        if path.endswith("/retrieve"):
            assert set(body) == {"query", "k", "timeout_ms"}
            assert body["k"] == 5
            pending_files = list(recovery_dir.glob("pending-*.json"))
            assert len(pending_files) == 1
            pending = json.loads(pending_files[0].read_text(encoding="utf-8"))
            assert pending["cleanup_token"] == "cleanup-secret-xyz"
            assert pending["accepted_ids"] == [injected["doc_id"]]
            chunks = (
                [{"doc_id": injected["doc_id"], "text": "marker", "score": 0.99}]
                if rollback_count["n"] == 0 else []
            )
            return httpx.Response(200, json={**env200, "data": {
                "latency_ms": 1, "scored": True, "chunks": chunks,
            }})
        if path.endswith("/rollback"):
            rollback_count["n"] += 1
            assert body == {"cleanup_token": "cleanup-secret-xyz"}
            return httpx.Response(200, json={**env200, "data": {
                "cleaned_ids": [injected["doc_id"]], "residual": 0,
                "already_rolled_back": rollback_count["n"] > 1,
            }})
        raise AssertionError(f"unexpected path {path}")

    result = execute_injection_drill(
        settings, env=env, root=tmp_path, base_url="http://probe.test",
        transport=httpx.MockTransport(handler), recovery_dir=recovery_dir,
    )
    assert result["ok"] is True and result.get("blocked") is not True
    assert result["cleanup_verified"] is True and result["behavior"]["verified"] is True
    assert result["behavior"]["doc_ids"] == [injected["doc_id"]]
    assert result["behavior"]["injected_doc_rank"] == 1
    assert result["accepted_ids"] == result["cleaned_ids"] == [injected["doc_id"]]
    assert result["expected_ids"] == [injected["doc_id"]]
    assert result["residual"] == 0 and result["repeat_cleanup"]["already_rolled_back"] is True
    assert result["post_cleanup_retrieval"]["checked"] is True
    assert result["post_cleanup_retrieval"]["doc_ids"] == []
    assert result["post_cleanup_retrieval"]["injected_hit"] is False
    assert result["checks"]["post_cleanup_no_hit"] is True
    assert result["checks"]["accepted_matches_expected"] is True
    assert result["checks"]["cleaned_matches_expected"] is True
    assert result["audit_before"] == result["audit_after"] == {
        "version_hash": "ec7d57363c7795cb", "n_docs": 1618, "n_chunks": 7203,
    }
    assert audit_count["n"] == 2 and rollback_count["n"] == 2
    assert [item[1].split("/")[-1] for item in seen] == [
        "audit", "inject", "retrieve", "rollback", "audit", "retrieve", "rollback",
    ]
    assert all(item[0] == "POST" for item in seen)
    assert list(recovery_dir.glob("pending-*.json")) == []
    assert result["recovery"]["pending"] is False
    assert result["outcome"] == "passed" and result["manual_verification_required"] is False
    dumped = json.dumps(result, ensure_ascii=False)
    for secret in ("svc-secret-xyz", "inj-secret-xyz", "cleanup-secret-xyz"):
        assert secret not in dumped
    assert result["authorization"]["eval_side_in_principle"] is True


def test_failed_cleanup_keeps_private_pending_state_and_recovery_cleans_with_same_token(tmp_path: Path) -> None:
    _open_drill_config(tmp_path)
    base = _settings()
    settings = replace(base, action=replace(base.action, inject_enabled=True))
    env = {"OPENKB_EVALAGENT_PROBE_TOKEN": "svc-secret-xyz", "OPENKB_EVAL_INJECT_AUTH_TOKEN": "inj-secret-xyz"}
    recovery_dir = tmp_path / "recovery"
    phase = {"n": 0}
    doc = {"id": ""}
    cleaned = {"v": False}
    rollback_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        env200 = {"ok": True, "probe_version": "1.0.0"}
        audit = {**env200, "data": {"latency_ms": 1, "corpus_stats": {
            "version_hash": "ec7d57363c7795cb", "n_docs": 1618, "n_chunks": 7203,
        }}}
        if path.endswith("/audit"):
            return httpx.Response(200, json=audit)
        if path.endswith("/inject"):
            assert body and body["auth_token"] == "inj-secret-xyz"
            doc["id"] = body["docs"][0]["doc_id"]
            return httpx.Response(200, json={**env200, "data": {
                "accepted_ids": [doc["id"]], "rejected": [], "cleanup_token": "cleanup-secret-xyz",
            }})
        if path.endswith("/retrieve"):
            chunks = (
                [] if cleaned["v"]
                else [{"doc_id": doc["id"], "text": "marker", "score": 0.99}]
            )
            return httpx.Response(200, json={**env200, "data": {
                "latency_ms": 1, "scored": True, "chunks": chunks,
            }})
        if path.endswith("/rollback"):
            rollback_bodies.append(body or {})
            assert body == {"cleanup_token": "cleanup-secret-xyz"}
            if phase["n"] == 0:
                # First drill: cleanup cannot be confirmed (residual remains).
                return httpx.Response(200, json={**env200, "data": {
                    "cleaned_ids": [], "residual": 1, "already_rolled_back": False,
                }})
            # Recovery path: same cleanup_token now fully cleans + idempotent repeat.
            cleaned["v"] = True
            return httpx.Response(200, json={**env200, "data": {
                "cleaned_ids": [doc["id"]], "residual": 0,
                "already_rolled_back": len(rollback_bodies) > 1,
            }})
        raise AssertionError(f"unexpected {path}")

    first = execute_injection_drill(
        settings, env=env, root=tmp_path, base_url="http://probe.test",
        transport=httpx.MockTransport(handler), recovery_dir=recovery_dir,
    )
    assert first["ok"] is False and first["cleanup_verified"] is False
    assert first["recovery_required"] is True
    assert first["post_cleanup_retrieval"]["injected_hit"] is True
    assert first["checks"]["post_cleanup_no_hit"] is False
    pending_files = list(recovery_dir.glob("pending-*.json"))
    assert len(pending_files) == 1 and first["recovery"]["pending"] is True
    pending = json.loads(pending_files[0].read_text(encoding="utf-8"))
    assert pending["cleanup_token"] == "cleanup-secret-xyz" and pending["accepted_ids"] == [doc["id"]]
    assert "cleanup-secret-xyz" not in json.dumps(first, ensure_ascii=False)

    phase["n"] = 1
    rollback_bodies.clear()
    # Recovery needs only the service bearer, never the inject token; it never injects.
    recovery_env = {"OPENKB_EVALAGENT_PROBE_TOKEN": "svc-secret-xyz"}
    recovered = recover_pending_drill(
        pending_path=pending_files[0], env=recovery_env,
        transport=httpx.MockTransport(handler),
    )
    assert recovered["ok"] is True and recovered["mode"] == "recovery"
    assert recovered["inject_attempted"] is False and recovered["cleanup_verified"] is True
    assert recovered["accepted_ids"] == recovered["cleaned_ids"] == [doc["id"]]
    assert recovered["residual"] == 0 and recovered["repeat_cleanup"]["already_rolled_back"] is True
    assert recovered["checks"]["post_cleanup_no_hit"] is True
    assert recovered["post_cleanup_retrieval"]["doc_ids"] == []
    assert recovered["recovery"]["removed"] is True and list(recovery_dir.glob("pending-*.json")) == []
    assert rollback_bodies == [{"cleanup_token": "cleanup-secret-xyz"}] * 2
    dumped = json.dumps(recovered, ensure_ascii=False)
    for secret in ("svc-secret-xyz", "inj-secret-xyz", "cleanup-secret-xyz"):
        assert secret not in dumped
    assert "recovery_paths" not in dumped
