"""Web 管理端接口公共层：响应包络、错误码、角色占位与分页参数。

依据：《OpenKB-Eval_Web管理端接口设计说明书.md》§2.2–§2.6、§15.1。

本模块不连接数据库、不执行业务逻辑，只提供各接口共用的协议约定：
- 成功响应统一为 ``{code, message, data, request_id}``；
- 错误码按文档 §15.1 映射 HTTP 状态码；
- ``X-Role`` 头预留 viewer / operator / admin 三档：本期放行缺省角色，
  viewer 不得调用写接口（无权限返回 1004）；
- 分页统一 ``limit``（默认 20，上限 200）+ ``offset``（默认 0）。
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping

#: 文档 §15.1 错误码 → HTTP 状态码。
ERROR_HTTP: dict[int, int] = {
    1002: 400,
    1003: 401,
    1004: 403,
    1042: 409,
    2001: 404,
    2011: 409,
    2021: 409,
    2022: 409,
    2031: 409,
    2032: 409,
    2033: 409,
    2034: 409,
    2035: 409,
    2036: 409,
    2037: 409,
    2041: 409,
    2042: 409,
    2043: 409,
    3001: 502,
    3002: 504,
    3003: 500,
    5000: 500,
}

#: 错误码 → 默认提示语（调用方未触发时用于兜底，不替换业务文案）。
ERROR_DEFAULT_MESSAGE: dict[int, str] = {
    1002: "参数校验失败",
    1003: "未认证",
    1004: "无权限",
    1042: "重复提交",
    2001: "资源不存在",
    2011: "适配器尚未完成能力协商，暂不可新增评测",
    2021: "评测状态不允许该操作",
    2022: "已完成批次不可删除",
    2041: "无验证批次不可关闭事件",
    2042: "变更单无可回滚方案",
    5000: "内部错误",
}

ROLE_VIEWER = "viewer"
ROLE_OPERATOR = "operator"
ROLE_ADMIN = "admin"
VALID_ROLES = frozenset({ROLE_VIEWER, ROLE_OPERATOR, ROLE_ADMIN})

DEFAULT_LIMIT = 20
MAX_LIMIT = 200


class ApiError(Exception):
    """业务错误；携带文档错误码、HTTP 状态码与可选 data。"""

    def __init__(
        self,
        code: int,
        message: str | None = None,
        *,
        data: Any = None,
        http_status: int | None = None,
    ) -> None:
        if code not in ERROR_HTTP:
            code = 5000
        text = message or ERROR_DEFAULT_MESSAGE.get(code, "错误")
        super().__init__(text)
        self.code = code
        self.message = text
        self.data = data
        self.http_status = http_status if http_status is not None else ERROR_HTTP[code]


@dataclass(frozen=True)
class Response:
    """已封装的响应，由 HTTP 层原样序列化。"""

    body: dict[str, Any]
    http_status: int


@dataclass
class RequestMeta:
    """单次请求的上下文（角色、请求号、幂等键、审批人身份占位）。"""

    role: str = ROLE_OPERATOR
    role_supplied: bool = False
    request_id: str = field(default_factory=lambda: f"req_{uuid.uuid4().hex[:12]}")
    idempotency_key: str | None = None
    workspace_id: str | None = None
    #: 仅由宿主认证中间件提供。不从 HTTP 请求头或 JSON 读取。
    user: str | None = None

    @property
    def can_write(self) -> bool:
        # 第二期启用统一鉴权前的简化规则：角色非 viewer 视为可写。
        return self.role in (ROLE_OPERATOR, ROLE_ADMIN)

    def require_write(self) -> None:
        if not self.can_write:
            raise ApiError(1004, "当前角色只读，不能执行写操作")

    def require_operator(self) -> None:
        """审批等敏感写操作要求 operator/admin，并需宿主认证身份。"""
        self.require_write()
        if not self.user:
            raise ApiError(1003, "缺少经过宿主认证的身份")


def request_meta(headers: Mapping[str, str]) -> RequestMeta:
    """从请求头构造 RequestMeta（不强制认证，按文档 §2.2 本期简化）。"""
    lowered = {key.lower(): value for key, value in headers.items()}
    raw_role = lowered.get("x-role")
    if raw_role is None or not str(raw_role).strip():
        role = ROLE_OPERATOR
        supplied = False
    else:
        role = str(raw_role).strip().lower()
        if role not in VALID_ROLES:
            raise ApiError(1002, "X-Role 只能是 viewer / operator / admin")
        supplied = True
    request_id = str(lowered.get("x-request-id") or "").strip() or None
    idem = str(
        lowered.get("x-idempotency-key")
        or lowered.get("idempotency-key")
        or ""
    ).strip() or None
    workspace = str(lowered.get("x-workspace-id") or "").strip() or None
    return RequestMeta(
        role=role,
        role_supplied=supplied,
        request_id=request_id or f"req_{uuid.uuid4().hex[:12]}",
        idempotency_key=idem,
        workspace_id=workspace,
    )


def envelope(
    data: Any = None,
    *,
    code: int = 0,
    message: str = "ok",
    request_id: str | None = None,
) -> dict[str, Any]:
    """构造统一响应包络（文档 §2.3）。"""
    return {
        "code": code,
        "message": message,
        "data": data,
        "request_id": request_id or "",
    }


def success(data: Any, *, message: str = "ok", meta: RequestMeta | None = None,
            http_status: int = 200) -> Response:
    rid = meta.request_id if meta is not None else None
    return Response(envelope(data, code=0, message=message, request_id=rid), http_status)


def page(items: list[Any], *, total: int, limit: int, offset: int) -> dict[str, Any]:
    """分页包络（文档 §2.3）。"""
    return {"total": total, "limit": limit, "offset": offset, "items": items}


def parse_pagination(args: Mapping[str, Any]) -> tuple[int, int]:
    """解析 limit/offset；非法值按 1002 拒绝。"""
    raw_limit = args.get("limit")
    raw_offset = args.get("offset")
    limit = DEFAULT_LIMIT
    offset = 0
    if raw_limit is not None and str(raw_limit).strip() != "":
        try:
            limit = int(str(raw_limit))
        except ValueError:
            raise ApiError(1002, "limit 必须是整数") from None
        if limit < 1 or limit > MAX_LIMIT:
            raise ApiError(1002, f"limit 必须在 1 至 {MAX_LIMIT} 之间")
    if raw_offset is not None and str(raw_offset).strip() != "":
        try:
            offset = int(str(raw_offset))
        except ValueError:
            raise ApiError(1002, "offset 必须是整数") from None
        if offset < 0:
            raise ApiError(1002, "offset 不得为负")
    return limit, offset


def parse_bool_flag(raw: Any, name: str) -> bool:
    if raw is None:
        return False
    text = str(raw).strip().lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no", ""}:
        return False
    raise ApiError(1002, f"{name} 必须是布尔值")


def parse_query_int(raw: Any, name: str, *, minimum: int | None = None) -> int | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = int(str(raw))
    except ValueError:
        raise ApiError(1002, f"{name} 必须是整数") from None
    if minimum is not None and value < minimum:
        raise ApiError(1002, f"{name} 不得小于 {minimum}")
    return value


def require_object(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ApiError(1002, "请求体必须是 JSON 对象")
    return dict(payload)


def normalize_adapter_lookup(raw: Any) -> tuple[str, int | None]:
    """适配器入参通常是业务编号 ``ADP-001``，也兼容内部数字主键。"""
    if raw is None:
        raise ApiError(1002, "缺少参数 adapter_id")
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise ApiError(1002, "adapter_id 必须是字符串")
    text = str(raw).strip()
    if not text:
        raise ApiError(1002, "缺少参数 adapter_id")
    if text.isdigit():
        return text, int(text)
    return text, None


def sqlite_json(text: str | None, default: Any = None) -> Any:
    """解析数据库中的 JSON 文本；空值或损坏时返回 default。"""
    if text is None or text == "":
        return default
    import json

    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def iso_now(clock: Any) -> str:
    """统一 ISO 8601 带时区时间（UTC）。"""
    return clock().isoformat()


def connect_database(path: str) -> sqlite3.Connection:
    """打开管理端 SQLite 连接并设置外键/等待策略。"""
    connection = sqlite3.connect(path, check_same_thread=False)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


__all__ = [
    "ApiError",
    "DEFAULT_LIMIT",
    "ERROR_DEFAULT_MESSAGE",
    "ERROR_HTTP",
    "MAX_LIMIT",
    "RequestMeta",
    "Response",
    "ROLE_ADMIN",
    "ROLE_OPERATOR",
    "ROLE_VIEWER",
    "VALID_ROLES",
    "connect_database",
    "envelope",
    "iso_now",
    "normalize_adapter_lookup",
    "page",
    "parse_bool_flag",
    "parse_pagination",
    "parse_query_int",
    "request_meta",
    "require_object",
    "success",
    "sqlite_json",
]
