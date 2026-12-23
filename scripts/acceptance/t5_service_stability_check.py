"""T5 / P0-12: low-frequency, read-only stability check for 8110 / 8090 / 8900.

The script performs at most one request per endpoint (health checks may be
repeated explicitly by the operator), never calls inject/rollback and never
persists raw answers or secrets.  It classifies connection reset, timeout,
HTTP 502/404/401 and malformed JSON separately so a healthy service is not
confused with an unreachable proxy or a bad credential.

Typical use on the B-side workstation (loopback relays through the Tailscale
userspace SOCKS5 proxy)::

    $env:OPENKB_EVALAGENT_PROBE_TOKEN = '...'
    python -B scripts/acceptance/t5_service_stability_check.py \
      --probe-url http://127.0.0.1:18110 \
      --llm-url http://127.0.0.1:18090 \
      --provider-url http://127.0.0.1:18900 \
      --out <runtime>/t5_readonly.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _request(url: str, *, method: str = "GET", body: dict[str, Any] | None = None,
             headers: dict[str, str] | None = None, timeout: float = 30.0) -> dict[str, Any]:
    started = time.perf_counter()
    h = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    rec: dict[str, Any] = {"method": method, "url": url, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(4_000_000)
            status = getattr(resp, "status", None) or resp.getcode()
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            rec.update({"http": int(status), "elapsed_ms": elapsed, "bytes": len(raw)})
            try:
                payload = json.loads(raw.decode("utf-8"))
                rec["json_ok"] = True
                rec["_payload"] = payload
            except Exception:
                rec["json_ok"] = False
                rec["body_sha256"] = hashlib.sha256(raw).hexdigest()
        return rec
    except urllib.error.HTTPError as exc:
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        raw = exc.read(300_000)
        rec.update({"http": int(exc.code), "elapsed_ms": elapsed, "bytes": len(raw),
                    "error_kind": "http_error"})
        try:
            payload = json.loads(raw.decode("utf-8"))
            rec["_payload"] = payload
            rec["json_ok"] = True
            err = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict):
                rec["error_code"] = err.get("code")
                rec["error_message_sha256"] = hashlib.sha256(
                    str(err.get("message") or "").encode("utf-8")).hexdigest()
        except Exception:
            rec["json_ok"] = False
        return rec
    except urllib.error.URLError as exc:
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        reason = exc.reason
        kind = "timeout" if isinstance(reason, (TimeoutError, socket.timeout)) else "url_error"
        if isinstance(reason, ConnectionResetError):
            kind = "connection_reset"
        if isinstance(reason, ConnectionRefusedError):
            kind = "connection_refused"
        rec.update({"elapsed_ms": elapsed, "error_kind": kind,
                    "error": f"{type(reason).__name__}: {str(reason)[:160]}"})
        return rec
    except (TimeoutError, socket.timeout):
        rec.update({"elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                    "error_kind": "timeout", "error": "timeout"})
        return rec
    except ConnectionResetError:
        rec.update({"elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                    "error_kind": "connection_reset", "error": "connection reset"})
        return rec
    except Exception as exc:  # noqa: BLE001 - record the concrete failure class
        rec.update({"elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                    "error_kind": "unexpected", "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
        return rec


def _summarize_probe_cap(payload: Any) -> dict[str, Any]:
    body = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    if not isinstance(body, dict):
        return {}
    extra = body.get("extra") if isinstance(body.get("extra"), dict) else {}
    return {
        "ok": bool(payload.get("ok")) if isinstance(payload, dict) else None,
        "probe_version": payload.get("probe_version") if isinstance(payload, dict) else None,
        "probes": body.get("probes"),
        "name": body.get("name") or extra.get("name") or body.get("adapter_id"),
        "reachable_metrics_count": len(body.get("reachable_metrics") or []),
    }


def _summarize_query(payload: Any) -> dict[str, Any]:
    body = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    if not isinstance(body, dict):
        return {}
    answer = str(body.get("answer") or "")
    return {
        "ok": bool(payload.get("ok")) if isinstance(payload, dict) else None,
        "answer_chars": len(answer),
        "answer_sha256": hashlib.sha256(answer.encode("utf-8")).hexdigest()[:16] if answer else None,
        "citations": len(body.get("citations") or []),
        "trace_present": bool(body.get("trace")),
    }


def _summarize_retrieve(payload: Any) -> dict[str, Any]:
    body = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    if not isinstance(body, dict):
        return {}
    chunks = body.get("chunks") or []
    return {
        "ok": bool(payload.get("ok")) if isinstance(payload, dict) else None,
        "chunks": len(chunks),
        "doc_ids": [c.get("doc_id") for c in chunks[:5] if isinstance(c, dict)],
    }


def _summarize_audit(payload: Any) -> dict[str, Any]:
    body = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    if not isinstance(body, dict):
        return {}
    stats = body.get("corpus_stats") if isinstance(body.get("corpus_stats"), dict) else {}
    emb = body.get("embedding_version") if isinstance(body.get("embedding_version"), dict) else {}
    return {
        "ok": bool(payload.get("ok")) if isinstance(payload, dict) else None,
        "keys": sorted(body.keys())[:20],
        # Keep only counts/versions relevant to stability; do not persist
        # the full document list or server-side filesystem paths.
        "corpus": {
            "n_docs": stats.get("n_docs"),
            "n_chunks": stats.get("n_chunks"),
            "overlay_docs": stats.get("overlay_docs"),
            "versionHash": stats.get("versionHash"),
            "indexed_at": stats.get("indexed_at"),
            "document_meta_total": stats.get("document_meta_total"),
        },
        "embedding": {
            "model_name": emb.get("model_name"),
            "dim": emb.get("dim"),
            "version_fingerprint": emb.get("version_fingerprint"),
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="T5 low-frequency read-only service stability check")
    ap.add_argument("--probe-url", default=os.environ.get("T5_PROBE_URL", "http://127.0.0.1:18110"))
    ap.add_argument("--llm-url", default=os.environ.get("T5_LLM_URL", "http://127.0.0.1:18090"))
    ap.add_argument("--provider-url", default=os.environ.get("T5_PROVIDER_URL", "http://127.0.0.1:18900"))
    ap.add_argument("--probe-token-env", default="OPENKB_EVALAGENT_PROBE_TOKEN")
    ap.add_argument("--llm-key-env", default="OPENKB_EVALAGENT_LLM_API_KEY")
    ap.add_argument("--question", default="研究生院")
    ap.add_argument("--out", required=True)
    ap.add_argument("--timeout", type=float, default=45.0)
    args = ap.parse_args(argv)
    probe = args.probe_url.rstrip("/")
    llm = args.llm_url.rstrip("/")
    provider = args.provider_url.rstrip("/")
    token = os.environ.get(args.probe_token_env, "").strip()
    llm_key = os.environ.get(args.llm_key_env, "").strip()
    if not token:
        raise SystemExit(f"missing probe token env {args.probe_token_env}")
    if not llm_key:
        raise SystemExit(f"missing LLM key env {args.llm_key_env}")

    steps: list[dict[str, Any]] = []
    probe_headers = {"Authorization": f"Bearer {token}"}
    llm_headers = {"Authorization": f"Bearer {llm_key}"}

    def add(name: str, rec: dict[str, Any], summary: dict[str, Any] | None = None) -> None:
        payload = rec.pop("_payload", None)
        rec["name"] = name
        if summary is not None:
            rec["summary"] = summary(payload) if payload is not None else {}
        steps.append(rec)

    add("probe_health", _request(probe + "/healthz", timeout=args.timeout))
    add("probe_capability", _request(probe + "/probe/v1/capability", headers=probe_headers, timeout=args.timeout),
        _summarize_probe_cap)
    add("probe_retrieve", _request(probe + "/probe/v1/retrieve", method="POST",
                                   body={"query": args.question, "k": 3},
                                   headers=probe_headers, timeout=args.timeout), _summarize_retrieve)
    add("probe_audit", _request(probe + "/probe/v1/audit", method="POST",
                                body={"scopes": ["corpus_stats", "embedding_version", "changelog"]},
                                headers=probe_headers, timeout=args.timeout), _summarize_audit)
    # One question only; read-only, no inject/rollback.  This may cost one
    # small model call on the target side, so it is never retried in this run.
    add("probe_query_once", _request(probe + "/probe/v1/query", method="POST",
                                     body={"question": args.question, "k": 3, "trace": True},
                                     headers=probe_headers, timeout=args.timeout), _summarize_query)
    add("llm_health", _request(llm + "/health", timeout=15))
    add("llm_models", _request(llm + "/v1/models", headers=llm_headers, timeout=15))
    add("provider_healthz", _request(provider + "/healthz", timeout=15))
    add("provider_catalog", _request(provider + "/api/v1/datasets/catalog", timeout=30),
        lambda p: {"code": p.get("code") if isinstance(p, dict) else None,
                   "datasets": len(((p or {}).get("data") or {}).get("items") or []) if isinstance(p, dict) else None})
    catalog = next((s for s in steps if s["name"] == "provider_catalog"), {})
    add("provider_cases_list", _request(provider + "/api/v1/metrics/recall_in_domain/cases/list", timeout=30),
        lambda p: {"code": p.get("code") if isinstance(p, dict) else None,
                   "items": len(p.get("items") or []) if isinstance(p, dict) else None})

    required = {
        "probe_health": 200, "probe_capability": 200, "probe_retrieve": 200,
        "probe_audit": 200, "probe_query_once": 200,
        "llm_health": 200, "llm_models": 200,
        "provider_healthz": 200, "provider_catalog": 200,
    }
    checks = {}
    envelope_ok = {
        "probe_capability": "ok", "probe_retrieve": "ok", "probe_audit": "ok",
        "probe_query_once": "ok",
    }
    for step in steps:
        name = step["name"]
        ok = step.get("http") == required.get(name)
        if name in envelope_ok:
            # The probe protocol can return HTTP 200 with ok=false for a
            # request-level failure (e.g. a validation error).  A health check
            # must not turn that into success.
            summary = step.get("summary") or {}
            ok = ok and summary.get(envelope_ok[name]) is True
        if name == "provider_cases_list":
            # A generic provider may expose an empty historical case list; only
            # record its HTTP/JSON fact, do not require non-empty.
            ok = step.get("http") == 200
        step["expected_http"] = required.get(name, 200)
        step["ok"] = bool(ok)
        checks[name] = bool(ok)

    out = {
        "schema": "openkb-t5-service-stability/v1",
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "targets": {"probe": probe, "llm": llm, "provider": provider},
        "steps": steps,
        "checks": checks,
        "all_ok": all(checks.values()),
        "notes": [
            "Read-only, low-frequency: one retrieval, one audit, one query; no inject/rollback.",
            "Raw answers/questions are not persisted; only lengths/hashes/status/latency are recorded.",
            "Connection reset / timeout / HTTP 502 / auth errors are classified separately; only GET health was not retried.",
        ],
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"all_ok": out["all_ok"], "checks": checks}, ensure_ascii=False, indent=2))
    return 0 if out["all_ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
