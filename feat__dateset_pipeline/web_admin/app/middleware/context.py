"""请求上下文中间件（对齐《接口设计说明书》§2.2）。

- X-Request-Id：链路追踪 UUID，前端每次请求生成；缺省时由后端生成。
- X-Workspace-Id：空间隔离标识，本期单租户固定 "1"。
- X-Role：viewer / operator / admin 三档，本期按单角色放行，仅预留透传。
- X-Idempotency-Key：写操作幂等键，由后续写接口消费（骨架阶段仅透传）。
"""
from __future__ import annotations

import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.types import ASGIApp


class ContextMiddleware(BaseHTTPMiddleware):
    """把请求头落到 request.state，供路由与异常处理器取用。"""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(self, request: Request, call_next):  # noqa: D102
        request.state.request_id = request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:12]}"
        request.state.workspace_id = request.headers.get("X-Workspace-Id", "1")
        request.state.role = request.headers.get("X-Role", "operator")
        request.state.idempotency_key = request.headers.get("X-Idempotency-Key")
        response = await call_next(request)
        # request_id 回显到响应头，便于前后端对账
        response.headers["X-Request-Id"] = request.state.request_id
        return response
