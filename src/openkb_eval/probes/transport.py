"""探针传输层：超时矩阵、包络解析、类型化错误、指数退避重试、trace_id 透传。

契约要点（§2.2 / §5.2）：
  * 超时矩阵：query 30s / retrieve 10s / inject 60s / rollback 120s / audit 30s（changelog 流式 60s）
    / capability 1s。
  * 重试：**只重试 retryable 错误**（1001/2001/2002/2003），1s / 2s / 4s（±25% 抖动），最多 3 次；
    不可重试错误（1002/1003/1004/3001/3002）**立即失败**，绝不重放写操作之外的副作用。
  * 每次调用生成独立 `trace_id`，作为 `X-Request-ID` 发给被测方，
    使被测方日志里的 `request_id` 与评测器日志的 `trace_id` 可对齐（L1-15）。
  * 令牌只存在于内存与请求头，**不进日志、不进异常 detail**。
"""
from __future__ import annotations

import json
import random
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..core.errors import (
    AuthFailed,
    InternalFailure,
    InvalidArgument,
    NotSupported,
    ProbeError,
    ProbeTimeout,
    ProtocolViolation,
    http_status_to_error,
)

DEFAULT_PROBE_VERSION = "1.0.0"
# 连接池上限：评测是串行/低并发，但同一适配器会连续跑几百题；
# 显式 keep-alive 避免每题重新建连（本地回环也能省 0.3–0.8ms）。
DEFAULT_LIMITS = httpx.Limits(max_connections=32, max_keepalive_connections=16,
                              keepalive_expiry=30.0)

# call_log / retry_log 只保留最近这么多条作证据；计数（n_calls 等）不受影响，
# 避免跨多个 SUT 的长跑把日志撑到几万条。
LOG_LIMIT = 2000


@dataclass
class TimeoutMatrix:
    """每类探针的默认超时（毫秒）。`changelog` 是 audit 的流式分支（§5.2.4⑧）。"""

    query_ms: int = 30_000
    retrieve_ms: int = 10_000
    inject_ms: int = 60_000
    rollback_ms: int = 120_000
    audit_ms: int = 30_000
    changelog_ms: int = 60_000
    capability_ms: int = 1_000

    def for_probe(self, probe: str, *, streaming_changelog: bool = False) -> int:
        if probe == "audit" and streaming_changelog:
            return self.changelog_ms
        return int(getattr(self, f"{probe}_ms", self.query_ms))


@dataclass
class RetryPolicy:
    """指数退避：1s / 2s / 4s（±25% 抖动），最多 3 次重试（即最多 4 次尝试）。"""

    max_retries: int = 3
    base_delays: tuple[float, ...] = (1.0, 2.0, 4.0)
    jitter: float = 0.25

    def delay(self, attempt: int, rng: random.Random | None = None) -> float:
        base = self.base_delays[min(attempt, len(self.base_delays) - 1)]
        r = rng or random
        return round(base * (1.0 + r.uniform(-self.jitter, self.jitter)), 4)


@dataclass
class Envelope:
    """一次探针响应的解析结果（成功或契约内失败都保留原始 body，供 conformance 逐字断言）。"""

    probe: str
    status: int
    body: dict
    data: dict = field(default_factory=dict)
    ok: bool = False
    probe_version: str = ""
    request_id: str = ""
    latency_ms: int = 0
    attempts: int = 1
    error: ProbeError | None = None
    raw_text: str = ""

    @property
    def top_level_keys(self) -> list[str]:
        return sorted(self.body.keys())

    def require_ok(self) -> dict:
        if self.error is not None:
            raise self.error
        if not self.ok:
            raise ProtocolViolation(f"{self.probe}: 包络 ok 非真", probe_name=self.probe,
                                    detail={"body_keys": self.top_level_keys})
        return self.data

    def to_dict(self) -> dict:
        return {
            "probe": self.probe,
            "status": self.status,
            "ok": self.ok,
            "probe_version": self.probe_version,
            "request_id": self.request_id,
            "latency_ms": self.latency_ms,
            "attempts": self.attempts,
            "error": self.error.to_dict() if self.error else None,
            "top_level_keys": self.top_level_keys,
        }


class ProbeTransport:
    """同步 HTTP 传输层。可注入 `client`（测试）与 `sleep`（避免测试真的睡 7 秒）。"""

    def __init__(
        self,
        base_url: str,
        *,
        token: str = "",
        probe_version: str = DEFAULT_PROBE_VERSION,
        headers: dict[str, str] | None = None,
        timeouts: TimeoutMatrix | None = None,
        retry: RetryPolicy | None = None,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        max_response_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.probe_version = probe_version
        self.headers = dict(headers or {})
        self.timeouts = timeouts or TimeoutMatrix()
        self.retry = retry or RetryPolicy()
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._max_bytes = max_response_bytes
        self._own_client = client is None
        # trust_env=False：这台机器上存在重复/畸形的 *_PROXY 环境变量，httpx 解析会直接抛
        # InvalidURL。评测器本来就不该走系统代理（不联网），因此显式忽略环境代理设置。
        self.client = client or httpx.Client(timeout=30.0, follow_redirects=False,
                                             trust_env=False, limits=DEFAULT_LIMITS)
        self.retry_log: list[dict] = []
        self.call_log: list[dict] = []
        # 计数与日志分开：长时间跑多套 SUT 时日志只留最近 LOG_LIMIT 条，计数不丢
        self.n_calls = 0
        self.n_retries = 0
        self.n_failures = 0
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 生命周期
    def close(self) -> None:
        if self._own_client:
            self.client.close()

    def __enter__(self) -> ProbeTransport:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------ 请求头
    def _headers(self, probe: str, request_id: str, extra: dict[str, str] | None,
                 drop: tuple[str, ...] = ()) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Probe-Version": self.probe_version,
            "X-Request-ID": request_id,
        }
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        h.update(self.headers)
        h.update(extra or {})
        for name in drop:
            for key in [k for k in h if k.lower() == name.lower()]:
                h.pop(key, None)
        return h

    def redacted_headers(self, headers: dict[str, str]) -> dict[str, str]:
        """任何要写进日志/报告的头部都要过这里：Authorization / token 一律脱敏。"""
        out = {}
        for key, value in headers.items():
            low = key.lower()
            if low in {"authorization", "x-api-key", "x-inject-token", "cookie"} or "token" in low:
                out[key] = "***REDACTED***"
            else:
                out[key] = value
        return out

    # ------------------------------------------------------------ 单次请求
    def send_once(
        self,
        probe: str,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout_ms: int | None = None,
        streaming_changelog: bool = False,
        request_id: str | None = None,
        drop_headers: tuple[str, ...] = (),
    ) -> Envelope:
        rid = request_id or f"trace-{uuid.uuid4().hex[:16]}"
        timeout_s = (timeout_ms if timeout_ms is not None
                     else self.timeouts.for_probe(probe, streaming_changelog=streaming_changelog)) / 1000.0
        url = f"{self.base_url}{path}"
        headers = self._headers(probe, rid, extra_headers, drop_headers)
        t0 = time.perf_counter()
        try:
            resp = self.client.request(method, url, json=body, headers=headers, timeout=timeout_s)
        except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout) as exc:
            raise ProbeTimeout(
                f"{probe} 超过 {int(timeout_s * 1000)}ms 未返回（客户端超时）",
                probe_name=probe, request_id=rid, detail={"timeout_ms": int(timeout_s * 1000)},
                kind="client_timeout",
            ) from exc
        except httpx.ConnectTimeout as exc:
            raise ProbeTimeout(
                f"{probe} 建连超时 {int(timeout_s * 1000)}ms", probe_name=probe, request_id=rid,
                detail={"timeout_ms": int(timeout_s * 1000)}, kind="connect_timeout",
            ) from exc
        except httpx.ConnectError as exc:
            raise InternalFailure(f"{probe} 无法建立连接：{exc}", probe_name=probe, request_id=rid,
                                  detail={"base_url": self.base_url}, kind="connect_error") from exc
        except httpx.HTTPError as exc:  # 其余传输故障：可重试的内部错误
            raise InternalFailure(f"{probe} 传输失败：{exc}", probe_name=probe, request_id=rid,
                                  detail={"kind": type(exc).__name__}, kind="transport_error") from exc
        latency_ms = int((time.perf_counter() - t0) * 1000)

        # 用原始字节判上限，不对整包再 encode 一次；成功包络也不保留完整文本
        content = resp.content
        if len(content) > self._max_bytes:
            raise ProtocolViolation(f"{probe} 响应体超过 {self._max_bytes} 字节上限",
                                    probe_name=probe, request_id=rid, kind="response_too_large")
        if resp.status_code != 200:
            raise http_status_to_error(resp.status_code, probe_name=probe,
                                       body=content.decode("utf-8", "replace"))

        try:
            payload = resp.json()  # 直接解析字节，省一次 UTF-8 解码
        except (json.JSONDecodeError, ValueError) as exc:
            head = content[:200].decode("utf-8", "replace")
            raise ProtocolViolation(
                f"{probe} 返回了非法 JSON：{exc}", probe_name=probe, request_id=rid,
                detail={"body_head": head}, kind="invalid_json",
            ) from exc
        if not isinstance(payload, dict):
            head = content[:200].decode("utf-8", "replace")
            raise ProtocolViolation(
                f"{probe} 包络不是 JSON 对象（收到 {type(payload).__name__}）",
                probe_name=probe, request_id=rid, detail={"body_head": head}, kind="bad_envelope",
            )
        if "ok" not in payload:
            raise ProtocolViolation(f"{probe} 包络缺少 ok 字段", probe_name=probe, request_id=rid,
                                    detail={"keys": sorted(payload)[:10]}, kind="bad_envelope")
        if payload.get("ok") is True:
            data = payload.get("data")
            if not isinstance(data, dict):
                raise ProtocolViolation(f"{probe} 成功包络的 data 不是对象",
                                        probe_name=probe, request_id=rid,
                                        detail={"type": type(data).__name__}, kind="bad_envelope")
            server_rid = rid
            trace = data.get("trace")
            if isinstance(trace, dict) and trace.get("trace_id"):
                server_rid = str(trace["trace_id"])
            return Envelope(probe=probe, status=resp.status_code, body=payload, data=data, ok=True,
                            probe_version=str(payload.get("probe_version") or ""),
                            request_id=server_rid, latency_ms=latency_ms)
        # ok=false：包络内错误，保持"HTTP 200 + error.code"的口径
        from ..core.errors import envelope_to_error

        err = envelope_to_error(payload, probe_name=probe)
        err.request_id = err.request_id if err.request_id != "unassigned" else rid
        return Envelope(probe=probe, status=resp.status_code, body=payload, ok=False,
                        probe_version=str(payload.get("probe_version") or ""),
                        request_id=err.request_id, latency_ms=latency_ms, error=err)

    # ------------------------------------------------------------ 带重试的请求
    def send(
        self,
        probe: str,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout_ms: int | None = None,
        streaming_changelog: bool = False,
        retry: bool = True,
    ) -> Envelope:
        """发一次探针调用（含重试）。成功返回 Envelope；失败抛类型化 ProbeError（已耗尽重试）。"""
        # 写操作不确定是否已生效，超时/2003 后绝不可盲重试，否则可能重复写入。
        # 失败由上层 finally 触发 rollback；rollback 自身也必须单次执行。
        write_probe = probe in {"inject", "rollback"}
        attempt = 0
        rid = f"trace-{uuid.uuid4().hex[:16]}"
        while True:
            try:
                env = self.send_once(probe, method, path, body, extra_headers=extra_headers,
                                     timeout_ms=timeout_ms,
                                     streaming_changelog=streaming_changelog, request_id=rid)
            except ProbeError as exc:
                exc.request_id = rid if exc.request_id in ("", "unassigned") else exc.request_id
                if not (retry and not write_probe and exc.retryable
                        and attempt < self.retry.max_retries):
                    self._record_call(probe, rid, attempt + 1, False, 0, exc.code)
                    raise
                delay = self.retry.delay(attempt, self._rng)
                self._record_retry(probe, attempt + 1, exc.code, delay, rid)
                self._sleep(delay)
                attempt += 1
                continue
            env.attempts = attempt + 1
            if env.ok:
                self._record_call(probe, rid, env.attempts, True, env.latency_ms, None)
                return env
            assert env.error is not None
            if not (retry and not write_probe and env.error.retryable
                    and attempt < self.retry.max_retries):
                self._record_call(probe, rid, env.attempts, False, env.latency_ms, env.error.code)
                raise env.error
            delay = self.retry.delay(attempt, self._rng)
            self._record_retry(probe, attempt + 1, env.error.code, delay, rid)
            self._sleep(delay)
            attempt += 1

    def _record_retry(self, probe: str, attempt: int, code: int | None, delay: float,
                      rid: str) -> None:
        with self._lock:
            self.n_retries += 1
            self.retry_log.append({"probe": probe, "attempt": attempt, "code": code,
                                   "delay_s": delay, "request_id": rid})
            if len(self.retry_log) > LOG_LIMIT:
                del self.retry_log[:len(self.retry_log) - LOG_LIMIT]

    def _record_call(self, probe: str, rid: str, attempts: int, ok: bool, latency_ms: int,
                     code: int | None) -> None:
        with self._lock:
            self.n_calls += 1
            if not ok:
                self.n_failures += 1
            self.call_log.append({"probe": probe, "request_id": rid, "attempts": attempts,
                                  "ok": ok, "latency_ms": latency_ms, "code": code})
            if len(self.call_log) > LOG_LIMIT:
                del self.call_log[:len(self.call_log) - LOG_LIMIT]

    # ------------------------------------------------------------ 便捷方法
    def get(self, probe: str, path: str, **kw: Any) -> Envelope:
        return self.send(probe, "GET", path, None, **kw)

    def post(self, probe: str, path: str, body: dict, **kw: Any) -> Envelope:
        return self.send(probe, "POST", path, body, **kw)

    def stats(self) -> dict:
        with self._lock:
            calls = list(self.call_log)
        return {
            "calls": self.n_calls,
            "retries": self.n_retries,
            "failures": self.n_failures,
            "retry_rate": round(self.n_retries / max(self.n_calls + self.n_retries, 1), 4),
            "p95_latency_ms": _p95([c["latency_ms"] for c in calls]),
        }


def _p95(values: list[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
    return int(ordered[idx])


def build_transport(
    base_url: str,
    *,
    token_env: str = "",
    token: str = "",
    probe_version: str = DEFAULT_PROBE_VERSION,
    retry: RetryPolicy | None = None,
    timeouts: TimeoutMatrix | None = None,
    sleep: Callable[[float], None] = time.sleep,
    client: httpx.Client | None = None,
) -> ProbeTransport:
    """从环境变量取令牌（EC-05：密钥只走环境变量，不硬编码）。变量缺失时报错而不是静默空跑。"""
    import os

    resolved = token or (os.environ.get(token_env, "") if token_env else "")
    if token_env and not resolved:
        raise AuthFailed(f"环境变量 {token_env} 未设置：拒绝以空令牌调用被测系统",
                         probe_name="capability", detail={"env": token_env})
    return ProbeTransport(base_url, token=resolved, probe_version=probe_version,
                          retry=retry, timeouts=timeouts, sleep=sleep, client=client)


__all__ = [
    "DEFAULT_PROBE_VERSION", "Envelope", "ProbeTransport", "RetryPolicy", "TimeoutMatrix",
    "AuthFailed", "InvalidArgument", "NotSupported", "build_transport",
]
