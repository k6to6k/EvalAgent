"""故障注入代理：夹在评测器和被测系统之间，只为造出真实 HTTP 语义。

两个用途：
  * **延迟**：把指定路径的响应推迟 N 毫秒，用于 L1-09 的受控漂移
    （真机不提供"变慢"接口，漂移必须由测试装置注入，§5.5.1 前置条件即"注入受控漂移"）。
  * **502**：让指定路径返回 502，用于 L1-13（真机没有下游索引，造不出真实的网关错误）。

代理**不改写**任何请求体，只加延迟/换状态码，所以被测系统的行为没有被篡改。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response

_SKIP_HEADERS = {"host", "content-length", "connection", "transfer-encoding",
                 "content-encoding", "keep-alive"}


@dataclass
class ProxyState:
    delay_ms: float = 0.0
    fail_paths: dict[str, int] = field(default_factory=dict)
    forwarded: int = 0


def create_proxy(upstream: str, state: ProxyState | None = None) -> FastAPI:
    st = state or ProxyState()

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> Any:
        yield
        # 在应用自己的事件循环里关连接池：换一个 loop 关会报 "Event loop is closed"
        client = app.state.client
        app.state.client = None
        if client is not None:
            await client.aclose()

    app = FastAPI(title="OpenKB-Eval Fault Proxy", lifespan=_lifespan)
    app.state.proxy = st
    app.state.client = None

    def _client() -> httpx.AsyncClient:
        """连接池复用：每次请求新建 client 会在本机回环上白付几百毫秒，把漂移信号淹掉。"""
        if app.state.client is None:
            app.state.client = httpx.AsyncClient(timeout=90.0, trust_env=False)
        return app.state.client

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def forward(path: str, request: Request) -> Any:
        full_path = "/" + path
        if full_path in st.fail_paths:
            return Response(status_code=st.fail_paths[full_path], content="fault proxy",
                            media_type="text/plain")
        # 先把请求体读完再延迟：客户端可能在延迟期间超时断开，那时再读 body 会抛 ClientDisconnect
        raw = await request.body()
        if st.delay_ms:
            await asyncio.sleep(st.delay_ms / 1000.0)
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _SKIP_HEADERS}
        url = f"{upstream.rstrip('/')}{full_path}"
        try:
            resp = await _client().request(request.method, url, content=raw, headers=headers)
        except httpx.HTTPError as exc:
            return Response(status_code=502, content=f"proxy upstream error: {exc}",
                            media_type="text/plain")
        st.forwarded += 1
        out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _SKIP_HEADERS}
        return Response(content=resp.content, status_code=resp.status_code, headers=out_headers)

    return app
