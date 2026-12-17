"""业务错误码与异常处理（对齐《接口设计说明书》§2.5、§15.1）。

三段式编码：1xxx 请求层 / 2xxx 业务层 / 3xxx 依赖层 / 5xxx 系统层。
HTTP 状态码与业务码并行：4xx 对应 1xxx/2xxx，5xx 对应 3xxx/5xxx。
"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

# ---- 错误码定义（值 = (业务码, HTTP 状态, 默认提示)） ----
# 1xxx 请求层
ERR_VALIDATION = (1002, 400, "参数校验失败")
ERR_UNAUTHORIZED = (1003, 401, "未认证")
ERR_FORBIDDEN = (1004, 403, "无权限")
ERR_DUPLICATE = (1042, 409, "重复提交 / 版本冲突")
# 2xxx 业务层（数据集与语料子集，对齐说明书 §7）
ERR_NOT_FOUND = (2001, 404, "资源不存在")
ERR_PUBLIC_TRACK_LOCKED = (2031, 409, "官方轨不可变更")
ERR_SWAP_RATIO_EXCEEDED = (2033, 409, "换血比例超限（>20%）")
ERR_MAJOR_NEEDS_DOUBLE_APPROVAL = (2034, 409, "重大变更缺双审批")
ERR_TRACK_MISMATCH = (2035, 409, "语料轨与目标数据集轨不匹配")
ERR_DATASET_FROZEN = (2036, 409, "数据集版本已冻结")
ERR_CORPUS_TOO_SMALL = (2037, 409, "语料样本量不足（<10）")
# 3xxx 依赖层 / 5xxx 系统层
ERR_ADAPTER_UNREACHABLE = (3001, 502, "适配器不可达")
ERR_JUDGE_TIMEOUT = (3002, 504, "判分内核超时")
ERR_INTERNAL = (5000, 500, "内部错误")


class BizError(Exception):
    """业务异常，携带业务码 / HTTP 状态 / 提示。"""

    def __init__(self, code: int, http_status: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.message = message
        self.data = data

    @classmethod
    def from_tuple(cls, spec: tuple[int, int, str], message: str | None = None) -> "BizError":
        code, http, default_msg = spec
        return cls(code, http, message or default_msg)


def err(spec: tuple[int, int, str], message: str | None = None) -> BizError:
    """按错误码元组构造业务异常。"""
    return BizError.from_tuple(spec, message)


def install_exception_handlers(app: FastAPI) -> None:
    """注册全局异常处理器，把异常统一转为响应包络。"""

    @app.exception_handler(BizError)
    async def _biz_error_handler(request: Request, exc: BizError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "")
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "code": exc.code,
                "message": exc.message,
                "data": exc.data,
                "request_id": request_id,
            },
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "")
        code, http, msg = ERR_VALIDATION
        return JSONResponse(
            status_code=http,
            content={
                "code": code,
                "message": msg,
                "data": {"detail": exc.errors()},
                "request_id": request_id,
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "")
        # 404 映射到 2001 资源不存在，其余透传 HTTP 状态
        if exc.status_code == 404:
            code, _, msg = ERR_NOT_FOUND
        else:
            code, msg = exc.status_code, str(exc.detail)
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": code, "message": msg, "data": None, "request_id": request_id},
        )

    @app.exception_handler(Exception)
    async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "")
        code, http, msg = ERR_INTERNAL
        return JSONResponse(
            status_code=http,
            content={"code": code, "message": msg, "data": None, "request_id": request_id},
        )
