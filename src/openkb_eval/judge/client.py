"""OpenAI Compatible 文本裁判调用。"""

from __future__ import annotations

import json
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class JudgeError(ValueError):
    """可交给执行器的裁判失败，消息不包含凭证、题目或远端响应正文。"""


class _NoRedirect(HTTPRedirectHandler):
    # 授权头和评测材料只发给明确配置的网关。
    def redirect_request(
        self, req: Request, fp: object, code: int, msg: str, headers: object, newurl: str
    ) -> None:
        return None


class CompletionClient(Protocol):
    def complete(self, *, system: str, user: str) -> tuple[str, str]: ...


class ChatCompletionsClient:
    """一次调用返回助手文本和服务端返回的模型标识。"""

    def __init__(
        self, *, base_url: str, api_key: str, model: str, timeout_seconds: float = 60
    ) -> None:
        base = urlsplit(base_url)
        # [本仓改动 2026-12-13] 允许 **loopback 上的 http**：本地联调的裁判模型
        # （127.0.0.1:8090 的 qwen）没有 TLS，但同样是"本机、无凭证、无查询参数"。
        # 该例外只对 127.0.0.1 / localhost / ::1 生效，远端点仍强制 HTTPS。
        _loopback = (base.hostname or "") in {"127.0.0.1", "localhost", "::1"}
        if (
            not (base.scheme == "https" or (base.scheme == "http" and _loopback))
            or not base.hostname
            or base.username is not None
            or base.password is not None
            or base.query
            or base.fragment
        ):
            raise JudgeError("裁判基址须为无凭证、查询参数和片段的 HTTPS URL（本机 loopback 允许 http）")
        if not api_key.strip() or not model.strip() or not 0 < timeout_seconds <= 300:
            raise JudgeError("裁判 Key、模型标识或超时配置无效")
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key
        self._model = model
        self._timeout = timeout_seconds
        self._opener = build_opener(_NoRedirect())
        self.judge_calls = 0

    def complete(self, *, system: str, user: str) -> tuple[str, str]:
        from openkb_eval.judge.budget import require_model_budget

        require_model_budget()
        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
        }
        request = Request(
            self._url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json; charset=utf-8",
            },
            method="POST",
        )
        self.judge_calls += 1
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read(1_048_577)
        except HTTPError as exc:
            exc.close()
            raise JudgeError(f"裁判网关返回 HTTP {exc.code}") from None
        except (URLError, OSError):
            raise JudgeError("无法连接裁判网关或请求超时") from None
        if len(raw) > 1_048_576:
            raise JudgeError("裁判响应超出大小限制")
        try:
            body = json.loads(raw.decode("utf-8"))
            choice = body["choices"][0]
            text = choice["message"]["content"]
            model = body.get("model")
        except (TypeError, ValueError, KeyError, IndexError, AttributeError):
            raise JudgeError("裁判网关未返回有效的 Chat Completions 响应") from None
        if choice.get("finish_reason") not in (None, "stop"):
            raise JudgeError("裁判回复未正常结束")
        if not isinstance(text, str) or not text.strip():
            raise JudgeError("裁判未返回文本判定")
        return text, model.strip() if isinstance(model, str) and model.strip() else self._model
