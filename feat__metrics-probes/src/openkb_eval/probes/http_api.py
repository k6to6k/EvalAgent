"""协议 §5 可挂载 HTTP 子应用。适配器提供调用函数及能力握手，服务不保存操作凭据。"""

from collections.abc import Callable, Mapping
from datetime import datetime
from hmac import compare_digest
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .capability import parse_capability_envelope
from .errors import AUTH_FAILED, INTERNAL_ERROR, INVALID_ARGUMENT, ProbeError
from .types import AuditScope, ExtractionTarget, InjectedDoc, RetrievalFilters
from .validation import (
    parse_envelope,
    validate_audit_request,
    validate_inject_request,
    validate_query_request,
    validate_retrieve_request,
    validate_rollback_request,
)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Query(Body):
    question: str = Field(min_length=1, pattern=r"\S")
    timeout_ms: int | None = Field(default=None, gt=0)
    trace: bool = False


class Retrieve(Body):
    query: str = Field(min_length=1, pattern=r"\S")
    k: int = Field(ge=1, le=100)
    filters: dict[str, Any] | None = None
    timeout_ms: int | None = Field(default=None, gt=0)


class Document(Body):
    doc_id_hint: str = Field(min_length=1)
    text: str = Field(min_length=1)
    meta: dict[str, Any] = Field(default_factory=dict)


class Inject(Body):
    docs: list[Document] = Field(min_length=1)
    label: str = Field(min_length=1)
    auth_token: str | None = None


class Rollback(Body):
    cleanup_token: str = Field(min_length=1)


class Audit(Body):
    target: dict[str, Any] | None = None
    scopes: list[str] = Field(min_length=1)
    since: str | None = None
    page: int | None = Field(default=None, gt=0)
    page_size: int | None = Field(default=None, gt=0)


class Envelope(BaseModel):
    ok: bool
    probe_version: str
    data: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


def create_probe_app(
    call: Callable[..., Mapping[str, Any]],
    handshake: Callable[[], Mapping[str, Any]],
    *,
    bearer: str,
    operation_token: str | None = None,
    test_environment: bool = False,
) -> FastAPI:
    """将握手与探针回调挂载到受保护的 HTTP 服务。

    Args: call, handshake, bearer, operation_token, test_environment（仅隔离测试环境显式开启写入）
    Returns: FastAPI。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: create_probe_app(call, handshake, bearer=bearer, operation_token=operation_token)
    """
    if (
        not bearer.strip()
        or operation_token is not None
        and (not operation_token.strip() or operation_token == bearer)
    ):
        raise ValueError("需要独立访问令牌和操作令牌")
    if type(test_environment) is not bool:
        raise ValueError("隔离测试开关必须是布尔值")
    version = parse_capability_envelope(handshake()).probe_version
    api = FastAPI(docs_url=None, redoc_url=None)
    prefix = "/probe/v1"

    def failure(code: int, can_retry: bool | None = None) -> dict[str, Any]:
        exc = ProbeError(code, "探针请求未成功", can_retry)
        return dict(
            ok=False,
            probe_version=version,
            error=dict(code=code, message=exc.message, retryable=exc.retryable, detail={}),
        )

    @api.middleware("http")
    async def auth(request: Request, call_next: Callable[..., Any]) -> Any:
        keys = request.headers.getlist("authorization")
        if len(keys) != 1 or not compare_digest(keys[0].encode(), ("Bearer " + bearer).encode()):
            return JSONResponse(failure(AUTH_FAILED), 401)
        if request.url.path.endswith("/inject:rollback"):
            extra = request.headers.getlist("x-operation-token")
            if (
                not operation_token
                or len(extra) != 1
                or not compare_digest(extra[0].encode(), operation_token.encode())
            ):
                return JSONResponse(failure(AUTH_FAILED), 403)
        return await call_next(request)

    @api.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(failure(INVALID_ARGUMENT), 400)

    def forward(probe: str, body: Body) -> dict[str, Any]:
        try:
            args = body.model_dump(exclude_none=True)
            try:
                if probe == "query":
                    validate_query_request(**args)
                elif probe == "retrieve":
                    validate_retrieve_request(
                        args["query"],
                        args["k"],
                        timeout_ms=args.get("timeout_ms", 10000),
                        filters=RetrievalFilters(**args["filters"]) if "filters" in args else None,
                    )
                elif probe == "inject":
                    validate_inject_request(
                        [InjectedDoc(**doc) for doc in args["docs"]],
                        args["label"],
                        auth_token=args["auth_token"],
                    )
                elif probe == "rollback":
                    validate_rollback_request(args["cleanup_token"])
                elif probe == "audit":
                    size = validate_audit_request(
                        scopes=[AuditScope(v) for v in args["scopes"]],
                        since=datetime.fromisoformat(args["since"].replace("Z", "+00:00"))
                        if "since" in args
                        else None,
                        page=args.get("page", 1),
                        page_size=args.get("page_size", 1000),
                        target=ExtractionTarget(**args["target"]) if "target" in args else None,
                    )
                    if "page_size" in args:
                        args["page_size"] = size
            except (ValueError, TypeError):
                return failure(INVALID_ARGUMENT)
            result = call(probe, **args)
            parse_envelope(probe, result, k=args.get("k"))
            return dict(result)
        except ProbeError as exc:
            return failure(exc.code, exc.retryable)
        except Exception:
            return failure(INTERNAL_ERROR)

    @api.get(prefix + "/capability", response_model=Envelope, response_model_exclude_unset=True)
    def capability() -> dict[str, Any]:
        try:
            result = handshake()
            parse_capability_envelope(result)
            return dict(result)
        except Exception:
            return failure(INTERNAL_ERROR)

    @api.post(prefix + "/query", response_model=Envelope, response_model_exclude_unset=True)
    def query(body: Query) -> dict[str, Any]:
        return forward("query", body)

    @api.post(prefix + "/retrieve", response_model=Envelope, response_model_exclude_unset=True)
    def retrieve(body: Retrieve) -> dict[str, Any]:
        return forward("retrieve", body)

    @api.post(prefix + "/audit", response_model=Envelope, response_model_exclude_unset=True)
    def audit(body: Audit) -> dict[str, Any]:
        return forward("audit", body)

    @api.post(prefix + "/inject", response_model=Envelope, response_model_exclude_unset=True)
    def inject(body: Inject) -> dict[str, Any]:
        if (
            test_environment is not True
            or not operation_token
            or not compare_digest((body.auth_token or "").encode(), operation_token.encode())
        ):
            return failure(AUTH_FAILED)
        return forward("inject", body)

    @api.post(
        prefix + "/inject:rollback", response_model=Envelope, response_model_exclude_unset=True
    )
    def rollback(body: Rollback) -> dict[str, Any]:
        return forward("rollback", body)

    schema = api.openapi()
    schema["components"]["securitySchemes"] = {
        "Bearer": {"type": "http", "scheme": "bearer"},
        "Operation": {"type": "apiKey", "in": "header", "name": "X-Operation-Token"},
    }
    schema["security"] = [{"Bearer": []}]
    schema["paths"][prefix + "/inject:rollback"]["post"]["security"] = [
        {"Bearer": [], "Operation": []}
    ]
    return api
