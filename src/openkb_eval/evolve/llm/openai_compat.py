"""OpenAI 兼容接口的真实 LLM 客户端。

职责边界(设计 v3.1「LLM Client / Parser+Validator / Executor」三层):
- 本客户端**只负责通信、响应解析与调用计数**;计划/归因是否合法由 Stage + Validator 判断。
- 业务代码继续依赖 ``LLMClient`` Protocol,不认识 httpx;具体传输实现藏在本模块。

配置来源(与 LLM Judge 完全隔离,见 ``core/config.py``)::

    OPENKB_EVALAGENT_LLM_BASE_URL
    OPENKB_EVALAGENT_LLM_API_KEY
    OPENKB_EVALAGENT_LLM_MODEL
    OPENKB_EVALAGENT_LLM_TIMEOUT_S    (默认 60)
    OPENKB_EVALAGENT_LLM_MAX_RETRIES  (默认 0 = 禁用自动重试)

预算口径(设计 v3.1 §3.6.2 / D-20):**每次实际发出的 HTTP 请求计一次**(重试同样计入)。

1. 每次实际发送请求**前**调用 ``budget.consume_llm_call()``;预算耗尽时直接抛
   ``LLMBudgetExceeded``,**不发送请求**——重试也不例外。
2. 计数成功后才发送 HTTP 请求;因此连接失败、超时、对端 4xx/5xx 都**已经计过一次**。
3. 有界重试(A4.2-1):仅对暂时性网络异常、超时、HTTP 429 与可恢复 5xx 重试;
   鉴权失败(401/403)、请求参数错误(其余 4xx)与业务输出非法(``LLMResponseInvalid``)
   **不重试**。``max_retries`` 表示首次失败后允许的额外重试次数。

重试时间控制:单次请求超时沿用 ``config.timeout_s``(生产 300 s);重试等待采用
「优先服务返回的 Retry-After、否则指数退避」,退避以 1 s 起步、逐次翻倍并封顶 8 s,
Retry-After 封顶 30 s,避免服务给超大等待值导致无限阻塞。总耗时上界 =
``(1 + max_retries) * timeout_s`` + 退避等待(≤ ``max_retries * 8 s``)。

安全要求:API Key 只存在于请求头;本模块的异常信息、``detail`` 与 ``repr``
**不得**包含 Key 或完整认证头。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

import httpx

from openkb_eval.agent_core.config import EvalAgentLLMConfig
from openkb_eval.agent_core.errors import AgentErrorKind, ConfigError, EvolveError
from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.llm.base import LLMRequest, LLMResponse

#: OpenAI 兼容接口的对话补全路径(相对 ``base_url``)。
CHAT_COMPLETIONS_PATH = "/chat/completions"

#: 认证头前缀。Key 只拼进请求头,不进入任何异常与日志。
AUTH_SCHEME = "Bearer"

#: 可触发客户端自动重试的错误码(A4.2-1)。业务输出非法(``LLMResponseInvalid``)与
#: 鉴权/参数错误(401/403/其余 4xx)不在其中,由阶段层处理而非客户端盲目重试。
_RETRYABLE_ERROR_CODES = frozenset({
    "LLM_CALL_TIMEOUT",
    "LLM_CALL_NETWORK_ERROR",
    "LLM_CALL_RATE_LIMITED",
    "LLM_CALL_SERVER_ERROR",
})

#: 指数退避起点(秒)。
_RETRY_BASE_DELAY_S = 1.0
#: 指数退避单次封顶(秒)。
_RETRY_MAX_DELAY_S = 8.0
#: 服务返回 Retry-After 的封顶(秒),防服务给超大等待值阻塞运行。
_RETRY_AFTER_MAX_S = 30.0


class LLMCallFailed(EvolveError):
    """模型服务调用失败(设计 v3.1 §8.4.3 ``LLM_CALL_FAILED``)。

    ``detail`` 只保留脱敏后的诊断信息(HTTP 状态、错误类别等),永不包含 API Key。
    """

    kind = AgentErrorKind.LLM_CALL_FAILED


class LLMResponseInvalid(EvolveError):
    """模型服务响应无法解析为 JSON 对象(设计 v3.1 §8.4.3 ``LLM_OUTPUT_INVALID``)。

    与 ``validator.parse_*`` 的区别:这里拦的是「响应不是合法 JSON 对象」,属于传输层问题;
    后者拦的是「JSON 合法但不符合业务 Schema」。
    """

    kind = AgentErrorKind.LLM_OUTPUT_INVALID


def _join_url(base_url: str, path: str) -> str:
    return base_url.rstrip("/") + path


class OpenAICompatClient:
    """OpenAI 兼容 ``POST {base_url}/chat/completions`` 客户端。

    :param config: 由 ``core.config.load_evalagent_llm_config()`` 得到;三个必需项缺一则
        构造期抛 ``ConfigError``(只报缺失的变量名,不回显任何取值)。
    :param transport: 可选的 ``httpx`` 传输层;测试注入 ``httpx.MockTransport``。
    """

    def __init__(
        self,
        config: EvalAgentLLMConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        missing = config.missing_env
        if missing:
            raise ConfigError(
                "EvalAgent 诊断模型配置缺失: " + ", ".join(missing),
                error_code="EVALAGENT_LLM_CONFIG_MISSING",
            )
        self._config = config
        self.model_name = config.model
        self.max_retries = config.max_retries
        # 测试注入 0 等待,避免退避拖慢用例;生产默认 time.sleep。
        self._sleep_fn = sleep_fn
        self._http = httpx.Client(timeout=config.timeout_s, transport=transport, trust_env=False)

    # -- 生命周期 ---------------------------------------------------------

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> OpenAICompatClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return f"OpenAICompatClient(model={self.model_name!r}, base_url={self._config.base_url!r})"

    # -- LLMClient 协议 ---------------------------------------------------

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        """发起一次对话补全调用(带 A4.2-1 有界重试)。

        :raises BudgetLedger 侧的 ``LLMBudgetExceeded``: 预算耗尽,未发送请求。
        :raises LLMCallFailed: 网络异常、超时或 HTTP 4xx/5xx(重试耗尽后)。
        :raises LLMResponseInvalid: 响应不是对象、缺 ``choices``、内容为空或不是 JSON。
        """
        payload = self._build_payload(request)
        retry_count = 0
        last_error: LLMCallFailed | None = None
        max_attempts = self.max_retries + 1
        for attempt in range(max_attempts):
            # 每次实际发送前消耗预算;预算耗尽直接抛 LLMBudgetExceeded(重试同样受约束)。
            budget.consume_llm_call()
            try:
                body = self._post(payload)
            except LLMCallFailed as exc:
                last_error = exc
                if exc.error_code not in _RETRYABLE_ERROR_CODES or attempt >= self.max_retries:
                    # 不可重试或重试耗尽:保留最终失败原因 + 重试统计,交由阶段处理。
                    exc.detail = {**(exc.detail or {}),
                                  "retry_count": retry_count, "attempts": attempt + 1}
                    raise
                retry_count += 1
                self._sleep_before_retry(attempt, exc)
                continue
            # 业务输出非法不重试(HTTP 200 但内容不可用,重试无意义)。
            response = self._parse(body)
            # 拿到 usage 后回填 token 成本(只统计 + 软预警,不参与限额判定,§7.8.4)。
            budget.record_tokens(tokens_in=response.tokens_in, tokens_out=response.tokens_out)
            return response
        # 理论上不可达:for 循环内要么 return 要么 raise;此处仅为类型收束。
        raise last_error  # type: ignore[misc]

    def _build_payload(self, request: LLMRequest) -> dict[str, Any]:
        """构造请求体(不含凭证;重试复用同一 payload,不重复计数)。"""
        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "temperature": 0,
        }
        # 单次输出上限可配置：0 = 不发送该键（不同模型服务对键名与取值范围要求不同）
        if self._config.max_output_tokens > 0:
            payload[self._config.output_token_field or "max_tokens"] = (
                self._config.max_output_tokens
            )
        return payload

    # -- 内部 -------------------------------------------------------------

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = _join_url(self._config.base_url, CHAT_COMPLETIONS_PATH)
        headers = {
            "Authorization": f"{AUTH_SCHEME} {self._config.api_key}",
            "Content-Type": "application/json",
        }
        self._audit_outbound(payload)
        try:
            response = self._http.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMCallFailed(
                f"模型服务请求超时(>{self._config.timeout_s:g}s)",
                error_code="LLM_CALL_TIMEOUT",
                detail={"phase": "timeout"},
            ) from exc
        except httpx.HTTPError as exc:
            # 只保留异常类型名:异常文本可能夹带请求头内容。
            raise LLMCallFailed(
                f"模型服务网络异常: {type(exc).__name__}",
                error_code="LLM_CALL_NETWORK_ERROR",
                detail={"phase": "network", "error_type": type(exc).__name__},
            ) from exc

        if response.status_code >= 400:
            detail: dict[str, Any] = {"status_code": response.status_code, "phase": "http"}
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                detail["retry_after"] = _parse_retry_after(retry_after)
            raise LLMCallFailed(
                _status_message(response.status_code),
                error_code=_status_error_code(response.status_code),
                detail=detail,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise LLMResponseInvalid(
                "模型服务响应不是合法 JSON",
                error_code="LLM_RESPONSE_INVALID",
                detail={"status_code": response.status_code, "reason": "invalid_json"},
            ) from exc
        if not isinstance(data, dict):
            raise LLMResponseInvalid(
                "模型服务响应不是 JSON 对象",
                error_code="LLM_RESPONSE_INVALID",
                detail={"status_code": response.status_code, "reason": "not_object"},
            )
        return data

    def _sleep_before_retry(self, attempt: int, exc: LLMCallFailed) -> None:
        """退避等待:优先服务返回的 Retry-After,否则指数退避(均有界)。"""
        retry_after = (exc.detail or {}).get("retry_after")
        if isinstance(retry_after, (int, float)) and retry_after > 0:
            delay = min(float(retry_after), _RETRY_AFTER_MAX_S)
        else:
            delay = min(_RETRY_BASE_DELAY_S * (2 ** attempt), _RETRY_MAX_DELAY_S)
        if delay > 0:
            self._sleep_fn(delay)

    def _audit_outbound(self, payload: dict[str, Any]) -> None:
        """把本次实际发送的请求(仅 model + messages,不含凭证)写入审计目录。"""
        audit_dir = os.environ.get("OPENKB_EVAL_LLM_AUDIT_DIR", "").strip()
        if not audit_dir:
            return
        try:
            target = Path(audit_dir)
            target.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            (target / f"llm-outbound-{stamp}-{uuid.uuid4().hex[:8]}.json").write_text(
                json.dumps({
                    "sent_at": datetime.now(timezone.utc).isoformat(),
                    "model": self.model_name,
                    "messages": payload["messages"],
                }, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            # Auditing must never break a diagnosis; the caller can still
            # inspect the no-key/no-body evidence summaries in the run DB.
            pass

    def _parse(self, data: dict[str, Any]) -> LLMResponse:
        choices = data.get("choices")
        first: Any = choices[0] if isinstance(choices, list) and choices else None
        if not isinstance(first, dict):
            raise LLMResponseInvalid(
                "模型服务响应缺少 choices",
                error_code="LLM_RESPONSE_INVALID",
                detail={"reason": "missing_choices"},
            )
        message = first.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise LLMResponseInvalid(
                "模型返回内容为空",
                error_code="LLM_RESPONSE_EMPTY",
                detail={"reason": "empty_content"},
            )
        try:
            raw = json.loads(content)
        except json.JSONDecodeError as exc:
            raise LLMResponseInvalid(
                "模型返回内容不是合法 JSON",
                error_code="LLM_OUTPUT_INVALID",
                detail={"reason": "invalid_json", "position": exc.pos},
            ) from exc
        if not isinstance(raw, dict):
            raise LLMResponseInvalid(
                "模型返回的 JSON 不是对象",
                error_code="LLM_OUTPUT_INVALID",
                detail={"reason": "not_object", "json_type": type(raw).__name__},
            )

        # usage 缺席时保持 0;不伪造 Token 数。
        usage = data.get("usage")
        tokens_in = tokens_out = 0
        if isinstance(usage, dict):
            tokens_in = _as_int(usage.get("prompt_tokens"))
            tokens_out = _as_int(usage.get("completion_tokens"))

        model = data.get("model")
        return LLMResponse(
            raw=raw,
            model=model if isinstance(model, str) and model else self.model_name,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _parse_retry_after(value: str) -> float:
    """解析 Retry-After 头:秒数或 HTTP-date;失败返回 0.0(回退到指数退避)。"""
    value = value.strip()
    if not value:
        return 0.0
    try:
        seconds = float(value)
        return max(0.0, min(seconds, _RETRY_AFTER_MAX_S))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, min(delta, _RETRY_AFTER_MAX_S))
    except Exception:
        return 0.0


def _status_message(status_code: int) -> str:
    return {
        401: "模型服务认证失败(401),请检查 API Key 是否有效",
        403: "模型服务拒绝访问(403),当前凭证无权调用该模型",
        429: "模型服务限流(429),请稍后重试",
    }.get(status_code, f"模型服务返回 HTTP {status_code}")


def _status_error_code(status_code: int) -> str:
    if status_code in (401, 403):
        return "LLM_CALL_AUTH_FAILED"
    if status_code == 429:
        return "LLM_CALL_RATE_LIMITED"
    if status_code >= 500:
        return "LLM_CALL_SERVER_ERROR"
    return "LLM_CALL_FAILED"


__all__ = [
    "AUTH_SCHEME",
    "CHAT_COMPLETIONS_PATH",
    "LLMCallFailed",
    "LLMResponseInvalid",
    "OpenAICompatClient",
]
