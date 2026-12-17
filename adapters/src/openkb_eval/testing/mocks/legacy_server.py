"""两个"非探针协议"的 Mock 业务系统，用来验证通用适配器（两种完全不同返回结构）。

  Shape A（legacy-chat）   POST /api/ask      → {"answer", "sources":[{doc_id,snippet,relevance}]}
                           POST /api/search   → {"data": {"results":[{document_id,content,score}], "total"}}
  Shape B（openai-compat） POST /v1/chat/completions → {"choices":[{"message":{"content"}}], "usage":{...}}
                           POST /v1/documents/search → {"documents":[{document_id,text,similarity}]}

同一个适配器类（HTTPJSONAdapter）通过两份配置分别接上它们——这就是"通用"的定义：
差异全在配置里，代码里没有 `if product == ...`。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Header, Response


@dataclass
class LegacyState:
    """故障与形态开关。`mode` 用来切换正常/异常返回。"""

    token: str = "shape-token"
    mode: str = "ok"          # ok | invalid_json | http_502 | business_error | slow | bare_string | empty
    latency_ms: float = 0.0
    calls: list[dict] = field(default_factory=list)

    def snapshot(self) -> dict:
        return {"calls": len(self.calls)}


def _auth_ok(token: str, authorization: str | None, header_token: str | None = None) -> bool:
    if header_token is not None:
        return header_token == token
    if not authorization:
        return False
    parts = authorization.split(None, 1)
    return len(parts) == 2 and parts[1].strip() == token


def create_shape_a(state: LegacyState | None = None) -> FastAPI:
    st = state or LegacyState()
    app = FastAPI(title="Mock Legacy Chat (Shape A)")

    def _gate(authorization: str | None) -> Response | None:
        if not _auth_ok(st.token, authorization):
            return Response(status_code=401,
                            content='{"error":{"message":"invalid api key"}}',
                            media_type="application/json")
        if st.mode == "http_502":
            return Response(status_code=502, content="bad gateway", media_type="text/plain")
        if st.mode == "invalid_json":
            return Response(content="<html>oops</html>", media_type="application/json")
        if st.latency_ms:
            time.sleep(st.latency_ms / 1000.0)
        return None

    @app.post("/api/ask")
    def ask(body: dict, authorization: str | None = Header(default=None)) -> Any:
        st.calls.append({"endpoint": "ask", "at": time.time()})
        blocked = _gate(authorization)
        if blocked is not None:
            return blocked
        question = str(body.get("question") or "")
        if not question.strip():
            return Response(status_code=400, content='{"error":{"message":"question required"}}',
                            media_type="application/json")
        if st.mode == "business_error":
            return {"success": False, "message": "quota exceeded for tenant"}
        if st.mode == "bare_string":
            return "纯字符串答案"
        answer = f"ShapeA 回答了：{question[:40]}"
        sources = [] if st.mode == "empty" else [
            {"doc_id": "A-doc-1", "snippet": "第一段来源原文", "relevance": 0.82},
            {"doc_id": "A-doc-2", "snippet": "第二段来源原文", "relevance": 0.61},
        ]
        return {"answer": answer, "sources": sources, "elapsed_ms": 12}

    @app.post("/api/search")
    def search(body: dict, authorization: str | None = Header(default=None)) -> Any:
        st.calls.append({"endpoint": "search", "at": time.time()})
        blocked = _gate(authorization)
        if blocked is not None:
            return blocked
        query = str(body.get("query") or "")
        top_k = int(body.get("top_k") or 3)
        results = [] if st.mode == "empty" else [
            {"document_id": f"A-doc-{i}", "content": f"文档 {i} 关于 {query[:20]}",
             "score": round(0.9 - 0.05 * i, 4), "meta": {"acl": "public", "title": f"标题{i}"}}
            for i in range(top_k)
        ]
        return {"data": {"results": results, "total": len(results)}}

    return app


def create_shape_b(state: LegacyState | None = None) -> FastAPI:
    st = state or LegacyState()
    app = FastAPI(title="Mock OpenAI-compatible (Shape B)")

    def _gate(x_api_key: str | None) -> Response | None:
        if not _auth_ok(st.token, None, x_api_key):
            return Response(status_code=403, content='{"error":{"message":"forbidden"}}',
                            media_type="application/json")
        if st.mode == "http_502":
            return Response(status_code=502, content="bad gateway", media_type="text/plain")
        if st.mode == "invalid_json":
            return Response(content="{truncated", media_type="application/json")
        if st.latency_ms:
            time.sleep(st.latency_ms / 1000.0)
        return None

    @app.post("/v1/chat/completions")
    def chat(body: dict, x_api_key: str | None = Header(default=None)) -> Any:
        st.calls.append({"endpoint": "chat", "at": time.time()})
        blocked = _gate(x_api_key)
        if blocked is not None:
            return blocked
        messages = body.get("messages") or []
        question = ""
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "user":
                question = str(message.get("content") or "")
        if st.mode == "business_error":
            return {"error": {"message": "context length exceeded"}}
        content = f"ShapeB 的回答：{question[:40]}"
        return {
            "id": "chatcmpl-mock",
            "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 128, "completion_tokens": 24, "total_tokens": 152},
        }

    @app.post("/v1/documents/search")
    def search(body: dict, x_api_key: str | None = Header(default=None)) -> Any:
        st.calls.append({"endpoint": "search", "at": time.time()})
        blocked = _gate(x_api_key)
        if blocked is not None:
            return blocked
        query = str(body.get("query") or "")
        k = int(body.get("k") or 3)
        if st.mode == "empty":
            return {"documents": [], "total": 0}
        if st.mode == "bare_string":
            return [f"裸列表片段 {i}：{query[:10]}" for i in range(k)]
        documents = [{"document_id": f"B-doc-{i}", "text": f"片段 {i} 关于 {query[:20]}",
                      "similarity": round(0.95 - 0.07 * i, 4),
                      "acl": "internal"} for i in range(k)]
        return {"documents": documents, "total": len(documents)}

    return app

# ---------------------------------------------------------------- 两份适配器配置
SHAPE_A_CONFIG: dict = {
    "name": "legacy_chat",
    "version": "1.0.0",
    "modes": ["blackbox"],
    "probes": ["query", "retrieve"],
    "base_url": "",
    "auth": {"type": "bearer", "token_env": ""},
    "endpoints": {
        "query": {"method": "POST", "path": "/api/ask", "body": {"question": "{question}"}},
        "retrieve": {"method": "POST", "path": "/api/search",
                     "body": {"query": "{query}", "top_k": "{k}"}},
    },
    "response": {
        "answer_paths": ["answer"],
        "citation_paths": ["sources"],
        "chunk_paths": ["data.results"],
        "id_keys": ["doc_id", "document_id"],
        "text_keys": ["snippet", "content"],
        "score_keys": ["relevance", "score"],
        "acl_keys": ["meta.acl", "acl"],
        "total_paths": ["data.total"],
        "latency_paths": ["elapsed_ms"],
        "refusal_paths": ["refusal"],
    },
    "timeouts": {"query_ms": 3000, "retrieve_ms": 2000},
    "retry": {"max_retries": 1, "base_delays": [0.05], "jitter": 0.25},
}

SHAPE_B_CONFIG: dict = {
    "name": "openai_compat",
    "version": "1.0.0",
    "modes": ["blackbox"],
    "probes": ["query", "retrieve"],
    "base_url": "",
    "auth": {"type": "header", "header": "X-API-Key", "token_env": ""},
    "endpoints": {
        "query": {"method": "POST", "path": "/v1/chat/completions",
                  "body": {"model": "mock-7b", "messages": [
                      {"role": "user", "content": "{question}"}]},
                  "sampling": True},
        "retrieve": {"method": "POST", "path": "/v1/documents/search",
                     "body": {"query": "{query}", "k": "{k}"}},
    },
    "response": {
        "answer_paths": ["choices[0].message.content"],
        "chunk_paths": ["documents"],
        "id_keys": ["document_id"],
        "text_keys": ["text"],
        "score_keys": ["similarity"],
        "acl_keys": ["acl"],
        "total_paths": ["total"],
        "tokens_in_paths": ["usage.prompt_tokens"],
        "tokens_out_paths": ["usage.completion_tokens"],
    },
    "timeouts": {"query_ms": 3000, "retrieve_ms": 2000},
    "retry": {"max_retries": 1, "base_delays": [0.05], "jitter": 0.25},
}
