"""P0-2: N4 injection gates, exclusive durable recovery and strict cleanup evidence (local only).

Every test uses httpx.MockTransport, isolated temporary directories and
obviously fake tokens.  No test opens a socket or touches any real probe,
pending record, credential or online service.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import textwrap
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from openkb_eval.agent_core.agent_settings import load_agent_settings
from openkb_eval.agent_core.errors import ToolCallFailed, ToolCallRejected
from openkb_eval.evolve import injection_drill
from openkb_eval.evolve.injection_drill import (
    DRILL_RETRIEVE_K, PENDING_SCHEMA, build_drill_plan, build_injection_state,
    execute_injection_drill, recover_pending_drill, verify_cleanup_evidence,
    verify_drill_payload,
)
from openkb_eval.evolve.tools import probe_http
from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport
from openkb_eval.evolve.tools.probe_protocol import build_probe_request

ROOT = Path(__file__).resolve().parents[3]
BEIJING = timezone(timedelta(hours=8))
SVC = "fake-svc-token-p02"
INJ = "fake-inject-token-p02"
CLEAN = "fake-cleanup-token-p02"
ENV = {"OPENKB_EVALAGENT_PROBE_TOKEN": SVC, "OPENKB_EVAL_INJECT_AUTH_TOKEN": INJ}
ENV_RECOVERY = {"OPENKB_EVALAGENT_PROBE_TOKEN": SVC}
START = "2026-12-24T14:00:00+08:00"
END = "2026-12-24T17:00:00+08:00"
NOW_1530 = datetime.fromisoformat("2026-12-24T15:30:00+08:00")
NOW_1800 = datetime.fromisoformat("2026-12-24T18:00:00+08:00")


def _settings(enabled: bool = True):
    base = load_agent_settings(str(ROOT / "data" / "wiki_e2e" / "agent.yaml"))
    if enabled:
        return replace(base, action=replace(base.action, inject_enabled=True))
    return base


def _write_config(
    root: Path, *, start: str | None = START, end: str | None = END,
    tz: str | None = "Asia/Shanghai", confirmed: bool = True,
    paired: bool = True, actual: bool = True,
) -> dict:
    (root / "config").mkdir(parents=True, exist_ok=True)
    cfg = json.loads((ROOT / "config" / "injection_drill.json").read_text(encoding="utf-8"))
    cfg["window"].update({
        "start": start, "end": end, "timezone": tz,
        "semantics": "[start,end)", "confirmed": confirmed,
        "confirmed_by": "unit-test-only" if confirmed else None,
    })
    cfg["paired_cleanup_authorized"] = paired
    cfg["actual_write_authorized"] = actual
    (root / "config" / "injection_drill.json").write_text(
        json.dumps(cfg, ensure_ascii=False), encoding="utf-8",
    )
    return cfg


def _real_audit_stats(
    *, version: str = "ec7d57363c7795cb", n_docs: int = 1618, n_chunks: int = 7203,
    alias: str | None = "versionHash", extra: dict | None = None,
) -> dict:
    """Desensitised real-8110 corpus_stats shape: versionHash, entries, collections..."""
    stats: dict = {
        "n_docs": n_docs,
        "n_chunks": n_chunks,
        "entries": n_chunks,
        "document_meta": [
            {"doc_id": "cf2fb0f76f4f67b7", "last_updated": "2026-12-13",
             "stale_sensitive": False, "missing_reason": None},
            {"doc_id": "2a12544812bc7bf5", "last_updated": "2026-12-13",
             "stale_sensitive": False, "missing_reason": None},
        ],
        "document_meta_total": 1602,
        "page": 1,
        "page_size": 100,
        "overlay_docs": 5,
        "n_collections": 14,
        "collections": ["__eval_inject__", "collection-redacted-2"],
        "indexed_at": "2026-12-24T15:31:41",
    }
    if alias == "both":
        stats["versionHash"] = version
        stats["version_hash"] = version
    elif alias:
        stats[alias] = version
    if extra:
        stats.update(extra)
    return stats


def _audit_envelope(stats: dict) -> dict:
    return {
        "ok": True, "probe_version": "1.0.0",
        "data": {
            "latency_ms": 1,
            "corpus_stats": stats,
            "embedding_version": {
                "model_name": "bge-base-zh-v1.5", "dim": 768,
                "current_fingerprint": "redacted", "collections_total": 14,
            },
            "acl_model": None,
            "changelog": None,
        },
    }


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "probe_version": "1.0.0", "data": data})


def _err(code: int) -> httpx.Response:
    return httpx.Response(200, json={
        "ok": False, "probe_version": "1.0.0",
        "error": {"code": code, "message": "redacted", "retryable": False},
    })


class FakeProbe:
    """8110-shaped mock with scripted audit/inject/retrieve/rollback responses."""

    def __init__(
        self, *, audit=None, inject=None, retrieve=None, rollback=None,
        baseline: dict | None = None, after: dict | None = None,
        doc_id: str | None = None, cleaned: bool = False,
        retain_after_cleanup: bool = False, on_request=None,
    ) -> None:
        self.scripts = {
            "audit": list(audit or []), "inject": list(inject or []),
            "retrieve": list(retrieve or []), "rollback": list(rollback or []),
        }
        self.calls: list[dict] = []
        self.counts = {"audit": 0, "inject": 0, "retrieve": 0, "rollback": 0}
        self.baseline = _real_audit_stats() if baseline is None else baseline
        self.after = after
        self.doc_id = doc_id
        self.cleaned = cleaned
        self.retain_after_cleanup = retain_after_cleanup
        self.on_request = on_request

    @property
    def inject_calls(self) -> int:
        return self.counts["inject"]

    @property
    def paths(self) -> list[str]:
        return [call["path"] for call in self.calls]

    def _shorthand(self, kind: str, item: str, request: httpx.Request) -> httpx.Response | None:
        if kind == "inject":
            doc_id = self.doc_id or "doc-from-inject-body"
            if item == "missing_token":
                return _ok({"accepted_ids": [doc_id], "rejected": []})
            if item == "missing_accepted":
                return _ok({"rejected": [], "cleanup_token": CLEAN})
            if item == "wrong_accepted":
                return _ok({"accepted_ids": ["other-doc-not-ours"], "rejected": [], "cleanup_token": CLEAN})
            if item == "rejected":
                return _ok({
                    "accepted_ids": [doc_id],
                    "rejected": [{"doc_id": doc_id, "reason": "redacted"}],
                    "cleanup_token": CLEAN,
                })
            if item == "empty_accepted":
                return _ok({"accepted_ids": [], "rejected": [], "cleanup_token": CLEAN})
        if kind == "audit":
            if item == "empty_audit":
                return httpx.Response(200, json=_audit_envelope({}))
        if kind == "rollback":
            doc = self.doc_id or "doc-from-rollback-body"
            if item == "residual1":
                return _ok({"cleaned_ids": [], "residual": 1, "already_rolled_back": False})
            if item == "missing_residual":
                return _ok({"cleaned_ids": [doc], "already_rolled_back": False})
            if item == "missing_cleaned":
                return _ok({"residual": 0, "already_rolled_back": False})
            if item == "repeat_missing_residual":
                return _ok({"cleaned_ids": [], "already_rolled_back": True})
            if item == "repeat_missing_already":
                return _ok({"cleaned_ids": [], "residual": 0})
            if item == "repeat_residual1":
                return _ok({"cleaned_ids": [], "residual": 1, "already_rolled_back": False})
            if item == "wrong_cleaned":
                return _ok({"cleaned_ids": ["other-doc-not-ours"], "residual": 0, "already_rolled_back": False})
        return None

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        kind = path.rsplit("/", 1)[-1]
        body = json.loads(request.content) if request.content else None
        assert request.headers.get("Authorization") == f"Bearer {SVC}", "service Bearer required"
        assert kind in self.counts, f"unexpected path {path}"
        self.calls.append({
            "method": request.method, "path": path, "body": body,
            "inject_env": request.headers.get("X-Inject-Env"),
            "authorization": request.headers.get("Authorization"),
        })
        self.counts[kind] += 1
        if self.on_request is not None:
            self.on_request(self, kind, request)
        script = self.scripts[kind]
        item = script.pop(0) if script else None
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(self, request)
        if isinstance(item, str):
            if item in {"timeout", "read_timeout"}:
                raise httpx.ReadTimeout("mock timeout", request=request)
            if item == "reject":
                return _err(3002)
            if item == "http500":
                return httpx.Response(500, json={
                    "ok": False, "probe_version": "1.0.0",
                    "error": {"code": 2003, "message": "redacted", "retryable": True},
                })
            shorthand = self._shorthand(kind, item, request)
            if shorthand is not None:
                return shorthand
        if isinstance(item, dict):
            if kind == "audit":
                return httpx.Response(200, json=_audit_envelope(item))
            return _ok(item)
        if kind == "audit":
            stats = self.baseline if self.counts["audit"] == 1 else (
                self.after if self.after is not None else self.baseline
            )
            return httpx.Response(200, json=_audit_envelope(stats))
        if kind == "inject":
            doc_id = body["docs"][0]["doc_id"]
            assert body["auth_token"] == INJ
            assert set(body) == {"docs", "label", "auth_token"}
            self.doc_id = doc_id
            return _ok({"accepted_ids": [doc_id], "rejected": [], "cleanup_token": CLEAN})
        if kind == "retrieve":
            assert body["k"] == DRILL_RETRIEVE_K
            if self.cleaned and not self.retain_after_cleanup:
                chunks: list[dict] = []
            elif self.doc_id:
                chunks = [{"doc_id": self.doc_id, "text": "marker", "score": 0.99}]
            else:
                chunks = []
            return _ok({"latency_ms": 1, "scored": True, "chunks": chunks})
        if kind == "rollback":
            assert body == {"cleanup_token": CLEAN}
            if self.cleaned:
                return _ok({"cleaned_ids": [], "residual": 0, "already_rolled_back": True})
            self.cleaned = True
            cleaned_ids = [self.doc_id] if self.doc_id else []
            return _ok({"cleaned_ids": cleaned_ids, "residual": 0, "already_rolled_back": False})
        raise AssertionError(f"unhandled path {path}")


def _pending_files(recovery_dir: Path) -> list[Path]:
    return sorted(recovery_dir.glob("pending-*.json"))


def _pending_snapshot(recovery_dir: Path) -> list[dict]:
    snapshot = []
    for path in _pending_files(recovery_dir):
        data = json.loads(path.read_text(encoding="utf-8"))
        snapshot.append({
            "name": path.name,
            "state": data.get("state"),
            "operation_id": data.get("operation_id"),
            "label": data.get("label"),
            "doc_id": data.get("doc_id"),
            "expected_ids": data.get("expected_ids"),
            "accepted_ids": data.get("accepted_ids"),
            "has_token": bool(data.get("cleanup_token")),
            "audit_before_keys": sorted((data.get("audit_before") or {}).keys()),
        })
    return snapshot


def _execute(
    settings, root: Path, probe: FakeProbe, *, now=None, label_prefix: str = "p02-label",
    env: dict | None = None, recovery_dir: Path | None = None,
) -> dict:
    return execute_injection_drill(
        settings, env=ENV if env is None else env, root=root,
        base_url="http://probe.test", transport=httpx.MockTransport(probe.handler),
        now=NOW_1530 if now is None else now, label_prefix=label_prefix,
        recovery_dir=recovery_dir if recovery_dir is not None else root / "recovery",
    )


def _recover(
    pending: Path, probe: FakeProbe, *, now=None, env: dict | None = None,
    base_url: str | None = None,
) -> dict:
    return recover_pending_drill(
        pending_path=pending, env=ENV_RECOVERY if env is None else env,
        base_url=base_url, transport=httpx.MockTransport(probe.handler),
        now=NOW_1800 if now is None else now,
    )


def _assert_no_secret(evidence: dict) -> None:
    dumped = json.dumps(evidence, ensure_ascii=False)
    for secret in (SVC, INJ, CLEAN):
        assert secret not in dumped


# ---------------------------------------------------------------------------
# 1) Shared time / window gates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("now_text", "phase", "ready", "blocker"),
    [
        ("2026-12-24T13:59:59+08:00", "before_start", False, "window_not_open_before_start"),
        ("2026-12-24T14:00:00+08:00", "at_start", True, None),
        ("2026-12-24T15:30:00+08:00", "inside", True, None),
        ("2026-12-24T16:59:59+08:00", "inside", True, None),
        ("2026-12-24T17:00:00+08:00", "at_end", False, "window_not_open_at_end_boundary"),
        ("2026-12-24T18:00:00+08:00", "after_end", False, "window_not_open_expired"),
    ],
)
def test_readiness_uses_beijing_1400_1700_half_open_window(
    tmp_path: Path, now_text: str, phase: str, ready: bool, blocker: str | None,
) -> None:
    _write_config(tmp_path)
    state = build_injection_state(
        _settings(), env=ENV, root=tmp_path,
        now=datetime.fromisoformat(now_text), recovery_dir=tmp_path / "recovery",
    )
    gates = state["gates"]
    assert gates["window_semantics"] == "[start,end)"
    assert gates["window_phase"] == phase
    assert gates["window_open"] is (phase in {"at_start", "inside"})
    assert gates["ready_for_execution"] is ready
    if blocker:
        assert blocker in state["execution_blockers"]
        assert blocker in gates["window_blockers"]
    else:
        assert gates["window_blockers"] == []
        assert state["execution_blockers"] == []
    plan = build_drill_plan(
        _settings(), env=ENV, root=tmp_path, base_url="http://probe.test",
        now=datetime.fromisoformat(now_text), recovery_dir=tmp_path / "recovery",
    )
    assert plan["ready_for_execution"] is ready
    assert plan["window"]["semantics"] == "[start,end)"
    assert plan["window"]["phase"] == phase


@pytest.mark.parametrize(
    ("window", "blocker"),
    [
        ({"start": "2026-12-24T14:00:00", "end": END, "timezone": "Asia/Shanghai"}, "window_start_invalid_or_naive"),
        ({"start": START, "end": "2026-12-24T17:00:00", "timezone": "Asia/Shanghai"}, "window_end_invalid_or_naive"),
        ({"start": START, "end": END, "timezone": None}, "window_timezone_missing_or_invalid"),
        ({"start": START, "end": END, "timezone": "Mars/Olympus"}, "window_timezone_missing_or_invalid"),
        ({"start": END, "end": START, "timezone": "Asia/Shanghai"}, "window_start_not_before_end"),
        ({"start": START, "end": START, "timezone": "Asia/Shanghai"}, "window_start_not_before_end"),
    ],
)
def test_invalid_timezone_naive_or_reversed_window_fails_closed(
    tmp_path: Path, window: dict, blocker: str,
) -> None:
    _write_config(tmp_path, start=window["start"], end=window["end"], tz=window["timezone"])
    state = build_injection_state(
        _settings(), env=ENV, root=tmp_path, now=NOW_1530,
        recovery_dir=tmp_path / "recovery",
    )
    assert state["gates"]["ready_for_execution"] is False
    assert blocker in state["execution_blockers"]
    probe = FakeProbe()
    result = _execute(_settings(), tmp_path, probe)
    assert result["blocked"] is True and result["ok"] is False
    assert result["inject_attempted"] is False
    assert probe.calls == []
    assert blocker in result["blockers"]


def test_unconfirmed_window_blocks_even_inside_valid_time(tmp_path: Path) -> None:
    _write_config(tmp_path, confirmed=False)
    state = build_injection_state(
        _settings(), env=ENV, root=tmp_path, now=NOW_1530,
        recovery_dir=tmp_path / "recovery",
    )
    assert state["gates"]["window_open"] is True
    assert state["gates"]["window_config_confirmed"] is False
    assert state["gates"]["window_confirmed"] is False
    assert "window_not_final_confirmed" in state["execution_blockers"]
    probe = FakeProbe()
    result = _execute(_settings(), tmp_path, probe)
    assert result["blocked"] is True and probe.calls == []


@pytest.mark.parametrize(
    ("now_text", "expected_injects"),
    [
        ("2026-12-24T13:59:59+08:00", 0),
        ("2026-12-24T14:00:00+08:00", 1),
        ("2026-12-24T16:59:59+08:00", 1),
        ("2026-12-24T17:00:00+08:00", 0),
        ("2026-12-24T18:00:00+08:00", 0),
    ],
)
def test_execute_at_boundaries_is_zero_inject_outside_and_full_inside(
    tmp_path: Path, now_text: str, expected_injects: int,
) -> None:
    _write_config(tmp_path)
    probe = FakeProbe()
    result = _execute(_settings(), tmp_path, probe, now=datetime.fromisoformat(now_text))
    assert probe.inject_calls == expected_injects
    if expected_injects == 0:
        assert result["blocked"] is True and result["ok"] is False
        assert result["inject_attempted"] is False
        assert probe.calls == []
        assert _pending_files(tmp_path / "recovery") == []
        _assert_no_secret(result)
    else:
        assert result["ok"] is True and result["cleanup_verified"] is True
        assert result["stage"] == "completed"
        assert _pending_files(tmp_path / "recovery") == []


def test_execute_rechecks_clock_immediately_before_inject_and_crossing_is_zero_inject(
    tmp_path: Path,
) -> None:
    _write_config(tmp_path)
    probe = FakeProbe()
    clock_calls = {"n": 0}

    def clock() -> datetime:
        clock_calls["n"] += 1
        if clock_calls["n"] == 1:
            return datetime.fromisoformat("2026-12-24T16:59:59+08:00")
        return datetime.fromisoformat("2026-12-24T17:00:00+08:00")

    result = _execute(_settings(), tmp_path, probe, now=clock)
    assert clock_calls["n"] == 2
    assert result["blocked"] is True and result["ok"] is False
    assert result["inject_attempted"] is False
    assert "window_closed_before_write" in result["blockers"]
    assert "window_not_open_at_end_boundary" in result["blockers"]
    assert result["window"]["phase"] == "inside"
    assert result["window_write_check"]["phase"] == "at_end"
    assert result["window_write_check"]["open"] is False
    # A read-only baseline audit may already have run; no inject/rollback or
    # other write may have been sent before the crossing was detected.
    assert probe.inject_calls == 0 and probe.counts["rollback"] == 0
    assert all(call["path"].endswith("/audit") for call in probe.calls)
    assert _pending_files(tmp_path / "recovery") == []  # intent existed then was removed
    _assert_no_secret(result)


# ---------------------------------------------------------------------------
# 2) Real-8110 audit structure, aliases and strict verification
# ---------------------------------------------------------------------------


def test_real_8110_versionHash_full_simulation_normalizes_and_cleans(tmp_path: Path) -> None:
    """Real audit shape uses versionHash; a cleanup may echo snake_case.

    The full simulated drill must normalize aliases, perform exactly one
    inject, verify the unique doc is retrievable, clean it, verify the same
    query no longer returns it, verify the corpus stats, repeat cleanup and
    remove the pending state.
    """
    _write_config(tmp_path)
    baseline = _real_audit_stats(alias="versionHash")
    after = _real_audit_stats(alias="version_hash")
    probe = FakeProbe(baseline=baseline, after=after)
    result = _execute(_settings(), tmp_path, probe, now=NOW_1530)
    assert result["ok"] is True and result["cleanup_verified"] is True
    assert result["stage"] == "completed"
    assert result["accepted_ids"] == [result["doc_id"]]
    assert result["cleaned_ids"] == [result["doc_id"]]
    assert result["audit_before"]["version_hash"] == "ec7d57363c7795cb"
    assert result["audit_after"]["version_hash"] == "ec7d57363c7795cb"
    assert result["audit_before"] == result["audit_after"]
    assert result["residual"] == 0
    assert probe.inject_calls == 1
    assert probe.counts["rollback"] == 2
    assert probe.counts["retrieve"] == 2
    assert probe.paths[0].endswith("/audit")
    assert any(p.endswith("/inject") for p in probe.paths)
    assert not any(p.endswith("/inject") for p in probe.paths[probe.paths.index(
        next(p for p in probe.paths if p.endswith("/inject"))
    ) + 1:])
    assert result["post_cleanup_retrieval"]["checked"] is True
    assert result["post_cleanup_retrieval"]["injected_hit"] is False
    assert result["post_cleanup_retrieval"]["chunk_count"] == 0
    assert result["checks"]["post_cleanup_no_hit"] is True
    assert result["checks"]["repeat_cleanup_idempotent"] is True
    assert result["checks"]["audit_restored"] is True
    assert result["checks"]["ids_equal"] is True
    assert _pending_files(tmp_path / "recovery") == []
    _assert_no_secret(result)


# ---------------------------------------------------------------------------
# 3) Private recovery state, pending/manual/lock and recovery
# ---------------------------------------------------------------------------


_SUBPROCESS_HELPER = textwrap.dedent(
    r'''
    from __future__ import annotations
    import argparse, json, os, sys, time
    from dataclasses import replace
    from datetime import datetime, timezone
    from pathlib import Path
    import httpx
    from openkb_eval.agent_core.agent_settings import load_agent_settings
    from openkb_eval.evolve import injection_drill

    SVC = "fake-svc-token-p02"
    INJ = "fake-inject-token-p02"
    CLEAN = "fake-cleanup-token-p02"
    BASE = {"n_docs": 1618, "n_chunks": 7203, "entries": 7203,
            "overlay_docs": 5, "n_collections": 14, "versionHash": "ec7d57363c7795cb"}
    NOW = datetime.fromisoformat("2026-12-24T15:30:00+08:00")


    def audit_response(stats=None):
        return httpx.Response(200, json={"ok": True, "probe_version": "1.0.0", "data": {
            "latency_ms": 1, "corpus_stats": dict(BASE if stats is None else stats)}})


    def ok(data):
        return httpx.Response(200, json={"ok": True, "probe_version": "1.0.0", "data": data})


    def main():
        ap = argparse.ArgumentParser()
        ap.add_argument("--mode", required=True)
        ap.add_argument("--role", default="A")
        ap.add_argument("--root", required=True)
        ap.add_argument("--go", required=True)
        ap.add_argument("--result", required=True)
        args = ap.parse_args()
        root = Path(args.root)
        recovery = root / "recovery"
        state = {"doc_id": None, "cleaned": False, "injects": 0, "calls": []}
        attempt_marks = [Path(args.go).parent / (".attempt-" + r) for r in ("A", "B")]

        def handler(request):
            path = request.url.path
            kind = path.rsplit("/", 1)[-1]
            body = json.loads(request.content) if request.content else None
            state["calls"].append(kind)
            if kind == "audit":
                return audit_response()
            if kind == "inject":
                state["injects"] += 1
                state["doc_id"] = body["docs"][0]["doc_id"]
                if args.mode == "crash_on_inject":
                    os._exit(17)
                if args.mode == "race":
                    deadline = time.time() + 5
                    while time.time() < deadline:
                        if all(p.exists() for p in attempt_marks):
                            break
                        time.sleep(0.02)
                    time.sleep(0.9)
                return ok({"accepted_ids": [state["doc_id"]], "rejected": [],
                           "cleanup_token": CLEAN})
            if kind == "retrieve":
                if args.mode == "crash_after_token":
                    os._exit(17)
                if state["cleaned"]:
                    chunks = []
                elif state["doc_id"]:
                    chunks = [{"doc_id": state["doc_id"], "text": "marker", "score": 0.99}]
                else:
                    chunks = []
                return ok({"latency_ms": 1, "scored": True, "chunks": chunks})
            if kind == "rollback":
                assert body == {"cleanup_token": CLEAN}
                if state["cleaned"]:
                    return ok({"cleaned_ids": [], "residual": 0, "already_rolled_back": True})
                state["cleaned"] = True
                return ok({"cleaned_ids": [state["doc_id"]], "residual": 0,
                           "already_rolled_back": False})
            raise AssertionError(path)

        if args.mode == "race":
            Path(args.go).parent.joinpath(".ready-" + args.role).write_text("1", encoding="utf-8")
            deadline = time.time() + 20
            while not Path(args.go).exists() and time.time() < deadline:
                time.sleep(0.02)
            Path(args.go).parent.joinpath(".attempt-" + args.role).write_text("1", encoding="utf-8")
        result = {"role": args.role}
        try:
            settings = replace(
                load_agent_settings(str(root / "agent.yaml")),
                action=replace(load_agent_settings(str(root / "agent.yaml")).action, inject_enabled=True),
            )
            result["settings_ok"] = True
            out = injection_drill.execute_injection_drill(
                settings,
                env={"OPENKB_EVALAGENT_PROBE_TOKEN": SVC, "OPENKB_EVAL_INJECT_AUTH_TOKEN": INJ},
                root=root, base_url="http://probe.test",
                transport=httpx.MockTransport(handler), now=NOW,
                label_prefix="race-" + args.role, recovery_dir=recovery,
            )
            result.update({
                "ok": out.get("ok"), "blocked": out.get("blocked"),
                "blockers": out.get("blockers"), "stage": out.get("stage"),
                "inject_attempted": out.get("inject_attempted"),
                "cleanup_verified": out.get("cleanup_verified"),
            })
        except BaseException as exc:
            result["exception"] = type(exc).__name__
        result["injects"] = state["injects"]
        result["calls"] = state["calls"]
        result["pending"] = [p.name for p in recovery.glob("pending-*.json")] if recovery.is_dir() else []
        Path(args.result).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


    if __name__ == "__main__":
        main()
    '''
).lstrip()


def _helper_env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _write_helper(tmp_path: Path) -> Path:
    helper = tmp_path / "subprocess_helper.py"
    helper.write_text(_SUBPROCESS_HELPER, encoding="utf-8")
    return helper


def _write_enabled_settings(root: Path) -> Path:
    text = (ROOT / "data" / "wiki_e2e" / "agent.yaml").read_text(encoding="utf-8")
    assert "inject_enabled: false" in text
    target = root / "agent.yaml"
    target.write_text(text.replace("inject_enabled: false", "inject_enabled: true"), encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# 4) Pending/manual/corrupt state, process race and crash recovery
# ---------------------------------------------------------------------------


def test_existing_pending_blocks_new_write_even_with_a_new_label(tmp_path: Path) -> None:
    _write_config(tmp_path)
    first = FakeProbe(rollback=["residual1"])
    first_result = _execute(_settings(), tmp_path, first, now=NOW_1530)
    assert first_result["ok"] is False and first_result["cleanup_verified"] is False
    pending = _pending_files(tmp_path / "recovery")
    assert len(pending) == 1
    assert first_result["recovery"]["pending"] is True
    # A different label must not bypass the unresolved operation for the
    # same target/scope.
    second = FakeProbe()
    second_result = execute_injection_drill(
        _settings(), env=ENV, root=tmp_path, base_url="http://probe.test",
        transport=httpx.MockTransport(second.handler), now=NOW_1530,
        label_prefix="another-label", recovery_dir=tmp_path / "recovery",
    )
    assert second_result["blocked"] is True and second_result["ok"] is False
    assert "pending_operation_exists" in second_result["blockers"]
    assert second_result["inject_attempted"] is False
    assert second.calls == []
    assert _pending_files(tmp_path / "recovery") == pending
    _assert_no_secret(second_result)


def test_manual_verification_and_corrupt_pending_block_without_network(tmp_path: Path) -> None:
    _write_config(tmp_path)
    recovery = tmp_path / "recovery"
    recovery.mkdir(parents=True, exist_ok=True)
    manual = recovery / "pending-manual-unit.json"
    manual.write_text(json.dumps({
        "schema": PENDING_SCHEMA, "operation_id": "manual-unit",
        "state": "manual_verification", "scope": "__eval_inject__",
        "base_url": "http://probe.test", "label": "manual",
        "doc_id": "manual-doc", "accepted_ids": [], "expected_ids": ["manual-doc"],
        "cleanup_token": "",
    }), encoding="utf-8")
    probe = FakeProbe()
    result = _execute(_settings(), tmp_path, probe, now=NOW_1530)
    assert result["blocked"] is True and result["ok"] is False
    assert "manual_verification_required" in result["blockers"]
    assert result["inject_attempted"] is False
    assert probe.calls == []
    assert manual.is_file()

    manual.write_text("{not-json", encoding="utf-8")
    probe2 = FakeProbe()
    corrupt = _execute(_settings(), tmp_path, probe2, now=NOW_1530)
    assert corrupt["blocked"] is True and corrupt["ok"] is False
    assert "pending_state_corrupt" in corrupt["blockers"]
    assert "manual_verification_required" in corrupt["blockers"]
    assert probe2.calls == []
    assert manual.is_file()


def _run_helper(
    tmp_path: Path, helper: Path, *, mode: str, role: str = "A",
    go: Path | None = None, result: Path | None = None,
) -> subprocess.Popen:
    go = go or tmp_path / "go"
    result = result or tmp_path / f"result-{role}.json"
    return subprocess.Popen(
        [sys.executable, "-B", str(helper), "--mode", mode, "--role", role,
         "--root", str(tmp_path), "--go", str(go), "--result", str(result)],
        cwd=str(tmp_path), env=_helper_env(),
    )


def test_two_processes_racing_only_one_injects(tmp_path: Path) -> None:
    _write_config(tmp_path)
    _write_enabled_settings(tmp_path)
    helper = _write_helper(tmp_path)
    go = tmp_path / "go"
    result_a = tmp_path / "result-A.json"
    result_b = tmp_path / "result-B.json"
    proc_a = _run_helper(tmp_path, helper, mode="race", role="A", go=go, result=result_a)
    proc_b = _run_helper(tmp_path, helper, mode="race", role="B", go=go, result=result_b)
    try:
        # Both processes must have reached the post-readiness barrier.
        deadline = time.time() + 15
        while time.time() < deadline:
            if (tmp_path / ".ready-A").exists() and (tmp_path / ".ready-B").exists():
                break
            time.sleep(0.05)
        assert (tmp_path / ".ready-A").exists() and (tmp_path / ".ready-B").exists()
        go.write_text("run", encoding="utf-8")
        assert proc_a.wait(timeout=30) == 0
        assert proc_b.wait(timeout=30) == 0
    finally:
        for proc in (proc_a, proc_b):
            if proc.poll() is None:
                proc.kill()
    a = json.loads(result_a.read_text(encoding="utf-8"))
    b = json.loads(result_b.read_text(encoding="utf-8"))
    assert a["injects"] + b["injects"] == 1
    assert sorted([a["ok"], b["ok"]], key=str) == [False, True]
    assert _pending_files(tmp_path / "recovery") == []
    # One process acquired the lock and executed; the other was rejected
    # before inject (no blind retry).
    assert any("concurrent_operation_in_progress" in (r.get("blockers") or []) for r in (a, b))


def test_crash_on_inject_leaves_pending_and_blocks_blind_retry(tmp_path: Path) -> None:
    _write_config(tmp_path)
    _write_enabled_settings(tmp_path)
    helper = _write_helper(tmp_path)
    proc = _run_helper(tmp_path, helper, mode="crash_on_inject", role="A")
    assert proc.wait(timeout=30) == 17
    pending = _pending_files(tmp_path / "recovery")
    assert len(pending) == 1
    data = json.loads(pending[0].read_text(encoding="utf-8"))
    assert data["state"] == "injecting"
    assert data.get("cleanup_token") in (None, "")
    assert data.get("accepted_ids") == []
    probe = FakeProbe()
    retry = _execute(_settings(), tmp_path, probe, now=NOW_1530)
    assert retry["blocked"] is True and retry["ok"] is False
    assert "manual_verification_required" in retry["blockers"]
    assert retry["inject_attempted"] is False
    assert probe.calls == []
    assert pending[0].is_file()


def test_crash_after_token_pending_recovery_cleans_without_new_inject(tmp_path: Path) -> None:
    _write_config(tmp_path)
    _write_enabled_settings(tmp_path)
    helper = _write_helper(tmp_path)
    proc = _run_helper(tmp_path, helper, mode="crash_after_token", role="A")
    assert proc.wait(timeout=30) == 17
    pending = _pending_files(tmp_path / "recovery")
    assert len(pending) == 1
    data = json.loads(pending[0].read_text(encoding="utf-8"))
    accepted = data.get("accepted_ids") or []
    assert accepted and data.get("cleanup_token")
    probe = FakeProbe()
    probe.doc_id = accepted[0]
    recovered = _recover(pending[0], probe, now=NOW_1800)
    assert recovered["ok"] is True and recovered["cleanup_verified"] is True
    assert probe.inject_calls == 0
    assert probe.counts["rollback"] == 2
    assert recovered["cleaned_ids"] == accepted
    assert _pending_files(tmp_path / "recovery") == []
    _assert_no_secret(recovered)
