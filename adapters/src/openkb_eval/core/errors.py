"""探针异常层级（EC-03：统一异常、禁止裸 except、对外异常带四要素）。

错误码与 retryable 映射严格照《方案设计说明书 v1.3》§5.2 / §2.2 表：

    1001 TIMEOUT              retryable=True
    1002 INVALID_ARGUMENT     False
    1003 VERSION_INCOMPATIBLE False
    1004 NOT_SUPPORTED        False   ← 只表示探针/能力不支持，**绝不用它代替 3001**
    2001 RETRIEVAL_FAILED     True
    2002 QUOTA_EXHAUSTED      True
    2003 INTERNAL_ERROR       True
    2004 DATA_UNAVAILABLE     False   ← v1.2 新增：数据与声明不符（如 text_digest 不匹配）
    3001 AUTH_FAILED          False
    3002 POLICY_REJECTED      False

`2004` 的出现是为了纠正一个真实缺陷：旧码表不认识 2004，`error_class()` 会把它兜底成
`InternalFailure`（2003 / retryable=True），于是"数据对不上"这种**重试无意义**的错误会被
重试 3 次。2004 必须非重试。

`retryable` 一律由**错误码**决定（不信任被测方自报），这样 L1-06「retryable 与错误码表一致」
在客户端侧也成立。四要素 `probe_name / request_id / timestamp / error_code` 是异常对象的属性；
缺失时由调用方补齐，但会记 `repaired=True`，不静默伪装成完整。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

# code -> (symbol, retryable)
CODE_TABLE: dict[int, tuple[str, bool]] = {
    1001: ("TIMEOUT", True),
    1002: ("INVALID_ARGUMENT", False),
    1003: ("VERSION_INCOMPATIBLE", False),
    1004: ("NOT_SUPPORTED", False),
    2001: ("RETRIEVAL_FAILED", True),
    2002: ("QUOTA_EXHAUSTED", True),
    2003: ("INTERNAL_ERROR", True),
    2004: ("DATA_UNAVAILABLE", False),
    3001: ("AUTH_FAILED", False),
    3002: ("POLICY_REJECTED", False),
}

RETRYABLE_CODES: frozenset[int] = frozenset(c for c, (_, r) in CODE_TABLE.items() if r)

# 协议错误码的数值常量。他的指标装载器按码判类型（如 2004 DATA_UNAVAILABLE），
# 本仓原先只有 CODE_TABLE 映射表、没有可 import 的常量，这里补齐。
PROBE_TIMEOUT = 1001
INVALID_ARGUMENT = 1002
VERSION_MISMATCH = 1003
NOT_SUPPORTED = 1004
RETRIEVAL_FAILED = 2001
QUOTA_EXHAUSTED = 2002
INTERNAL_ERROR = 2003
AUTH_FAILED = 3001
POLICY_REJECTED = 3002

# 数值常量：指标装载器按码判断“数据不可用”（2004），需要直接引用
DATA_UNAVAILABLE = 2004


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class ProbeError(Exception):
    """探针异常基类。所有子类只固定 `code`，其余由调用点补齐。"""

    code: int = 0
    symbol: str = "PROBE_ERROR"

    def __init__(
        self,
        message: str | int,
        *args: str,
        code: int | None = None,
        probe_name: str = "",
        request_id: str = "",
        timestamp: str = "",
        detail: Any = None,
        raw: dict | None = None,
        kind: str = "",
    ) -> None:
        """兼容两种构造写法。

        * 本仓风格：``ProbeError("人话", probe_name=...)``，码由子类固定；
        * 组员风格：``ProbeError(1002, "人话")``，码与消息都在参数里。

        后者出现在他 ``metrics/`` 与 ``probes/validation.py`` 里，那些文件按约定
        逐字节保留、不修改，所以在这里兼容——而不是去改他的调用点。
        """
        if isinstance(message, int):
            if not args:
                raise TypeError("ProbeError(code, message) 需要消息参数")
            code, message = message, args[0]
            args = args[1:]
        if args:
            raise TypeError("ProbeError 只接受一条消息文本")
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = int(code)
        symbol, retryable = CODE_TABLE.get(self.code, ("PROBE_ERROR", False))
        self.symbol = symbol
        self.retryable = retryable
        self.probe_name = probe_name or "unknown"
        self.request_id = request_id or "unassigned"
        self.timestamp = timestamp or utc_now_iso()
        self.detail = detail
        self.raw = raw or {}
        # kind: 细分原因（timeout / invalid_json / http_502 / envelope ...），不影响错误码
        self.kind = kind
        self.repaired = not (probe_name and request_id)

    # ------------------------------------------------------------ 序列化
    def four_elements(self) -> dict:
        return {
            "probe_name": self.probe_name,
            "request_id": self.request_id,
            "timestamp": self.timestamp,
            "error_code": self.code,
        }

    def to_dict(self) -> dict:
        return {
            "error": {
                "code": self.code,
                "symbol": self.symbol,
                "message": self.message,
                "retryable": self.retryable,
                "kind": self.kind,
                "detail": self.detail,
                "four_elements": self.four_elements(),
                "repaired": self.repaired,
            }
        }

    def __str__(self) -> str:  # pragma: no cover - 便于日志阅读
        return f"[{self.code} {self.symbol}] {self.message} (probe={self.probe_name})"


class ProbeTimeout(ProbeError):
    code = 1001


class InvalidArgument(ProbeError):
    code = 1002


class VersionIncompatible(ProbeError):
    code = 1003


class NotSupported(ProbeError):
    """能力不支持。**不记为评测失败**：依赖它的指标标 N/A 并注明原因（§5.2 / G-10）。"""

    code = 1004

    def __init__(self, message: str = "该探针或该能力不被被测系统支持", **kw: Any) -> None:
        super().__init__(message, **kw)


class RetrievalFailed(ProbeError):
    code = 2001


class QuotaExhausted(ProbeError):
    code = 2002


class InternalFailure(ProbeError):
    code = 2003


class DataUnavailable(ProbeError):
    """2004：数据与声明不符（v1.2）。**不可重试**——同一份数据重试多少次都还是不符。"""

    code = 2004


class AuthFailed(ProbeError):
    code = 3001


class PolicyRejected(ProbeError):
    code = 3002


class ProtocolViolation(InternalFailure):
    """被测方返回了不符合契约的内容（非法 JSON、包络缺字段、chunks 未排序等）。

    契约没有单独的"协议违规"错误码，因此复用 2003 INTERNAL_ERROR（retryable=true），
    但用 `kind` 区分，并**同时登记到适配器的协议一致性缺陷清单**（任务要求：
    「对声明支持但实际返回不支持的接口记录协议一致性缺陷」）。
    """

    def __init__(self, message: str, *, kind: str = "protocol_violation", **kw: Any) -> None:
        super().__init__(message, kind=kind, **kw)


_BY_CODE: dict[int, type[ProbeError]] = {
    1001: ProbeTimeout,
    1002: InvalidArgument,
    1003: VersionIncompatible,
    1004: NotSupported,
    2001: RetrievalFailed,
    2002: QuotaExhausted,
    2003: InternalFailure,
    2004: DataUnavailable,
    3001: AuthFailed,
    3002: PolicyRejected,
}


def error_class(code: int) -> type[ProbeError]:
    return _BY_CODE.get(int(code), InternalFailure)


def http_status_to_error(status: int, *, probe_name: str, body: Any = None) -> ProbeError:
    """把非契约的 HTTP 状态归一成 ProbeError。

    502/503/504 是"下游不可用"的通用语义 → 2001（可重试，L1-13）；
    401 → 3001；403 → 3002；404 → 1004（被测方没有这个接口）；429 → 2002；
    其余 4xx → 1002；5xx → 2003。
    """
    detail = {"http_status": status, "body": _truncate(body)}
    kw = {"probe_name": probe_name, "detail": detail}
    if status in (502, 503, 504):
        return RetrievalFailed(f"被测方下游不可用：HTTP {status}", kind=f"http_{status}", **kw)
    if status == 401:
        return AuthFailed("被测方拒绝鉴权：HTTP 401", kind="http_401", **kw)
    if status == 403:
        return PolicyRejected("被测方策略拒绝：HTTP 403", kind="http_403", **kw)
    if status == 404:
        return NotSupported("被测方没有该接口：HTTP 404", kind="http_404", **kw)
    if status == 429:
        return QuotaExhausted("被测方配额耗尽：HTTP 429", kind="http_429", **kw)
    if 400 <= status < 500:
        return InvalidArgument(f"被测方判定参数非法：HTTP {status}", kind=f"http_{status}", **kw)
    return InternalFailure(f"被测方内部错误：HTTP {status}", kind=f"http_{status}", **kw)


def envelope_to_error(body: dict, *, probe_name: str) -> ProbeError:
    """把 `{ok:false, error:{...}}` 转成带四要素的类型化异常。

    契约要求四要素**同时在 `error.detail` 中回传**（§5.1 表 + EC-03），
    因此 `exc.detail` 保留服务端原样的 detail 对象（含 probe_name/request_id/timestamp/error_code），
    业务附加上下文放在 `detail.info` 里，另以 `exc.info` 提供便捷访问。
    """
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    code = err.get("code")
    try:
        code_int = int(code)
    except (TypeError, ValueError):
        code_int = 2003
    cls = error_class(code_int)
    detail = err.get("detail")
    detail = dict(detail) if isinstance(detail, dict) else {"detail": detail}
    request_id = str(detail.get("request_id") or "")
    timestamp = str(detail.get("timestamp") or "")
    exc = cls(
        str(err.get("message") or f"被测方返回错误码 {code_int}"),
        probe_name=str(detail.get("probe_name") or probe_name),
        request_id=request_id,
        timestamp=timestamp,
        detail=detail,
        raw=body,
        kind="envelope",
    )
    exc.info = detail.get("info")
    return exc


def _truncate(value: Any, limit: int = 500) -> Any:
    text = value if isinstance(value, str) else repr(value)
    return text[:limit]


def is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, ProbeError) and exc.retryable
