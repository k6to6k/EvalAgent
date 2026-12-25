"""Agent-protocol Probe adapter for the local FastGPT KB API.

This is an adapter-side translation only. It converts the FastGPT bridge's
``/search``, ``/chat`` and ``/probe/v1/audit`` responses to the read-only
``/probe/v1/{capability,query,retrieve,audit}`` contract used by EvalAgent.
The generic Eval Provider continues to treat it as an opaque Probe upstream.
"""

from __future__ import annotations

import argparse
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

PROBE_VERSION = "1.0.0"
_UPSTREAM = "http://127.0.0.1:8091"
_DEFAULT_KB = "fastgpt"


def _ok(data: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"ok": True, "data": data, "probe_version": PROBE_VERSION})


def _fail(code: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content={
            "ok": False,
            "error": {"code": code, "message": message, "retryable": False,
                      "detail": {"adapter": "fastgpt-kb-agent-probe"}},
            "probe_version": PROBE_VERSION,
        },
    )


def create_app(upstream: str = _UPSTREAM, default_kb: str = _DEFAULT_KB) -> FastAPI:
    app = FastAPI(title="FastGPT KB Agent Probe Adapter", version=PROBE_VERSION)
    up = upstream.rstrip("/")

    def _client() -> httpx.Client:
        return httpx.Client(timeout=120.0, follow_redirects=False, trust_env=False)

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "upstream": up, "default_kb": default_kb}

    @app.get("/probe/v1/capability")
    def capability(request: Request) -> JSONResponse:
        try:
            with _client() as client:
                response = client.get(f"{up}/probe/v1/capability")
                body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return _fail(2003, f"FastGPT KB API capability 失败: {type(exc).__name__}")
        if not response.is_success or not isinstance(body, dict) or not body.get("ok"):
            return _fail(2003, "FastGPT KB API capability 返回失败或非 JSON")
        data = dict(body.get("data") or {})
        # The Agent transport binds every observed response to services.target.
        data["default_kb"] = str(request.headers.get("X-OpenKB-KB") or default_kb)
        data["probes"] = ["query", "retrieve", "audit"]
        data["modes"] = ["whitebox"]
        return _ok(data)

    @app.post("/probe/v1/retrieve")
    def retrieve(body: dict[str, Any]) -> JSONResponse:
        query = body.get("query")
        k = body.get("k", 10)
        if not isinstance(query, str) or not query.strip():
            return _fail(1002, "query 不能为空")
        if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= 100:
            return _fail(1002, "k 必须在 1-100")
        filters = body.get("filters") or {}
        upstream_body: dict[str, Any] = {"query": query, "topK": k}
        # The FastGPT bridge supports role and year/batch; the generic Agent
        # protocol only carries acl_context, so no synthetic filter is added.
        acl_context = filters.get("acl_context") if isinstance(filters, dict) else None
        if isinstance(acl_context, str) and acl_context:
            upstream_body["role"] = acl_context
        try:
            with _client() as client:
                response = client.post(f"{up}/search", json=upstream_body)
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return _fail(2001, f"FastGPT KB API search 失败: {type(exc).__name__}")
        if not response.is_success or not isinstance(payload, dict):
            return _fail(2001, "FastGPT KB API search 返回失败或非 JSON")
        chunks = []
        for item in payload.get("results") or []:
            if not isinstance(item, dict):
                continue
            chunks.append({
                "doc_id": str(item.get("docKey") or ""),
                "chunk_id": str(item.get("chunkKey") or ""),
                "text": str(item.get("text") or ""),
                "score": item.get("score"),
                "acl_label": item.get("aclLabel") or "",
                "source_metadata": {
                    "title": item.get("title") or "",
                    "source_url": item.get("sourceUrl") or "",
                    "collection": item.get("collection") or "",
                    "chunk_index": item.get("chunkIndex"),
                },
            })
        return _ok({
            "chunks": chunks[:k],
            "latency_ms": int(payload.get("took_ms") or 0),
            "total_hint": int(payload.get("count") or len(chunks)),
            "scored": True,
        })

    @app.post("/probe/v1/query")
    def query(body: dict[str, Any]) -> JSONResponse:
        question = body.get("question")
        if not isinstance(question, str) or not question.strip():
            return _fail(1002, "question 不能为空")
        upstream_body = {
            "messages": [{"role": "user", "content": question}],
            "topK": 5,
            "trace": bool(body.get("trace")),
        }
        try:
            with _client() as client:
                response = client.post(f"{up}/chat", json=upstream_body)
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return _fail(2001, f"FastGPT KB API chat 失败: {type(exc).__name__}")
        if not response.is_success or not isinstance(payload, dict):
            return _fail(2001, "FastGPT KB API chat 返回失败或非 JSON")
        citations = [
            {
                "doc_id": str(item.get("docKey") or ""),
                "span": "",
                "score": item.get("score"),
            }
            for item in payload.get("citations") or []
            if isinstance(item, dict) and item.get("docKey")
        ]
        data: dict[str, Any] = {
            "answer": str(payload.get("answer") or ""),
            "latency_ms": int(payload.get("took_ms") or 0),
            "tokens_in": 0,
            "tokens_out": 0,
            "citations": citations,
            "refusal": bool(payload.get("refused")),
            "refusal_reason": payload.get("refusalReason"),
            "detection_signals": payload.get("detection_signals") or [],
        }
        if payload.get("trace") is not None:
            data["trace"] = payload["trace"]
        return _ok(data)

    @app.post("/probe/v1/audit")
    def audit(body: dict[str, Any]) -> JSONResponse:
        try:
            with _client() as client:
                response = client.post(f"{up}/probe/v1/audit", json=body)
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return _fail(2003, f"FastGPT KB API audit 失败: {type(exc).__name__}")
        if not response.is_success or not isinstance(payload, dict):
            return _fail(2003, "FastGPT KB API audit 返回失败或非 JSON")
        data = dict(payload.get("data") or {})
        data.setdefault("latency_ms", 0)
        return _ok(data)

    return app


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8092)
    parser.add_argument("--upstream", default=_UPSTREAM)
    parser.add_argument("--default-kb", default=_DEFAULT_KB)
    args = parser.parse_args()
    import uvicorn

    uvicorn.run(create_app(args.upstream, args.default_kb), host="127.0.0.1", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
