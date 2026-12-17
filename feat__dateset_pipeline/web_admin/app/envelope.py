"""统一响应包络（对齐《接口设计说明书》§2.3）。

所有接口返回统一结构：
    {"code": 0, "message": "ok", "data": {...}, "request_id": "..."}

列表分页统一使用 data 内嵌的 {total, limit, offset, items}。
"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class Envelope(BaseModel, Generic[T]):
    """成功响应包络。"""

    code: int = Field(default=0, description="0 成功；非 0 为业务错误码")
    message: str = Field(default="ok")
    data: T | None = Field(default=None)
    request_id: str = Field(default="")


class Page(BaseModel, Generic[T]):
    """分页包络，嵌在 Envelope.data 内。"""

    total: int
    limit: int
    offset: int
    items: list[T] = Field(default_factory=list)


def ok(data: Any = None, request_id: str = "") -> dict[str, Any]:
    """构造成功响应字典。"""
    return {"code": 0, "message": "ok", "data": data, "request_id": request_id}


def page(
    items: list[Any],
    total: int,
    limit: int,
    offset: int,
    request_id: str = "",
) -> dict[str, Any]:
    """构造分页成功响应。"""
    data = {"total": total, "limit": limit, "offset": offset, "items": items}
    return ok(data, request_id)
