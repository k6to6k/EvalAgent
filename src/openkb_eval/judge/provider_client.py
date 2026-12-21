"""OpenAI-compatible remote LLM judge provider client (B-side W1.2).

This module is the *separate* home for the remote judge-provider client used
by the local calibration consumer (``judge_consumer.py``).  It intentionally
does **not** replace A's :mod:`openkb_eval.judge.client`, which keeps the
``CompletionClient`` / ``ChatCompletionsClient`` / ``JudgeError`` API used by
A's metric judges.

The provider is configured exclusively from runtime environment variables
(names only are documented here; secret values are never logged or persisted):
    OPENKB_JUDGE_BASE_URL   e.g. https://api.deepseek.com/v1
    OPENKB_JUDGE_MODEL      e.g. deepseek-flash
    OPENKB_JUDGE_API_KEY    runtime-injected key
    OPENKB_JUDGE_TIMEOUT_S  optional, default 60
    OPENKB_JUDGE_MAX_TOKENS optional, default 256

A-side deployments may already export ``OPENKB_EVAL_JUDGE_*`` for
:mod:`openkb_eval.judge.config`; those names are accepted as a fallback when
the ``OPENKB_JUDGE_*`` name is absent, so one environment can serve both judge
layers without copying secrets into files.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from openkb_eval.judge.calibration import JudgeCalibration

DEFAULT_SYSTEM_PROMPTS = {
    "p1": (
        "你是严格的知识库答案裁判。根据问题、参考答案和候选回答，给出 0 到 1 的忠实度分数，"
        "1 表示完全正确且有依据，0 表示错误或无依据。只返回 JSON 对象："
        '{"score": 0.0-1.0 的小数, "label": "pass" 或 "fail", "reason": "简短理由"}。'
    ),
    "p2": (
        "你是校准后的知识库答案裁判。先检查候选回答是否被参考依据支持，再检查是否回答了问题。"
        "给出 0 到 1 的忠实度分数；只返回 JSON 对象："
        '{"score": 0.0-1.0 的小数, "label": "pass" 或 "fail", "reason": "简短理由"}。'
    ),
}


class JudgeProviderError(RuntimeError):
    """Remote judge provider failed; message contains no credentials."""

    def __init__(self, message: str, *, status: int | None = None, code: str = "JUDGE_PROVIDER_ERROR") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _setting(source: Mapping[str, str], primary: str, fallback: str, default: str = "") -> str:
    """Read a B-side setting, then its A-side alias; never log the value."""
    value = str(source.get(primary, "")).strip()
    if not value:
        value = str(source.get(fallback, "")).strip()
    return value or default


@dataclass(frozen=True)
class JudgeConnection:
    base_url: str
    model: str
    api_key: str
    timeout_s: float = 60.0
    max_tokens: int = 256

    @property
    def chat_completions_url(self) -> str:
        base = self.base_url.rstrip("/")
        return base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> JudgeConnection:
        source = os.environ if env is None else env
        base = _setting(source, "OPENKB_JUDGE_BASE_URL", "OPENKB_EVAL_JUDGE_BASE_URL").rstrip(":/")
        model = _setting(source, "OPENKB_JUDGE_MODEL", "OPENKB_EVAL_JUDGE_MODEL")
        key = _setting(source, "OPENKB_JUDGE_API_KEY", "OPENKB_EVAL_JUDGE_API_KEY")
        if not base or not model or not key:
            missing = [name for name, value in (
                ("OPENKB_JUDGE_BASE_URL", base), ("OPENKB_JUDGE_MODEL", model),
                ("OPENKB_JUDGE_API_KEY", key),
            ) if not value]
            raise JudgeProviderError(
                "裁判 provider 未配置: " + ", ".join(missing), code="JUDGE_PROVIDER_CONFIG_MISSING",
            )
        if not base.startswith(("http://", "https://")):
            raise JudgeProviderError("OPENKB_JUDGE_BASE_URL 必须是 HTTP(S)", code="JUDGE_PROVIDER_CONFIG_INVALID")
        return cls(
            base_url=base, model=model, api_key=key,
            timeout_s=float(_setting(source, "OPENKB_JUDGE_TIMEOUT_S", "OPENKB_EVAL_JUDGE_TIMEOUT_S", "60") or 60),
            max_tokens=int(_setting(source, "OPENKB_JUDGE_MAX_TOKENS", "OPENKB_EVAL_JUDGE_MAX_TOKENS", "256") or 256),
        )

    def public_summary(self) -> dict[str, Any]:
        return {"base_url": self.base_url, "model": self.model, "timeout_s": self.timeout_s,
                "max_tokens": self.max_tokens, "api_key_configured": bool(self.api_key)}


@dataclass(frozen=True)
class JudgeScore:
    score: float
    label: str
    reason: str
    judge_version: str
    prompt_version: str
    model: str
    latency_ms: int
    usage: dict[str, Any]
    raw_response_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_messages(calibration: JudgeCalibration, *, question: str, answer: str,
                   reference: str = "", rubric: str = "") -> list[dict[str, str]]:
    system = DEFAULT_SYSTEM_PROMPTS.get(calibration.prompt_version)
    if system is None:
        raise JudgeProviderError(
            f"未知裁判提示词版本: {calibration.prompt_version}", code="JUDGE_PROMPT_VERSION_UNKNOWN",
        )
    user = (
        f"问题：{question}\n参考答案/依据：{reference}\n候选回答：{answer}\n"
        f"评分说明：{rubric or '按系统提示评分'}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _parse_json_content(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise JudgeProviderError("裁判返回不是合法 JSON", code="JUDGE_OUTPUT_INVALID") from exc
    if not isinstance(data, dict):
        raise JudgeProviderError("裁判返回必须是 JSON 对象", code="JUDGE_OUTPUT_INVALID")
    return data


class OpenAICompatJudgeClient:
    """Minimal real remote judge call: chat/completions -> validated JSON score."""

    def __init__(self, connection: JudgeConnection) -> None:
        self.connection = connection

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> OpenAICompatJudgeClient:
        return cls(JudgeConnection.from_env(env))

    def score(self, calibration: JudgeCalibration, *, question: str, answer: str,
              reference: str = "", rubric: str = "") -> JudgeScore:
        messages = build_messages(calibration, question=question, answer=answer,
                                  reference=reference, rubric=rubric)
        payload = {
            "model": self.connection.model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": self.connection.max_tokens,
            "stream": False,
        }
        request = urllib.request.Request(
            self.connection.chat_completions_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": "Bearer " + self.connection.api_key,
            },
            method="POST",
        )
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(request, timeout=self.connection.timeout_s) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # Never include headers/request body; only status + bounded provider error code/message.
            detail = ""
            try:
                body = json.loads(exc.read().decode("utf-8", errors="replace"))
                detail = str((body.get("error") or {}).get("code") or "")[:80]
            except Exception:
                pass
            raise JudgeProviderError(
                f"裁判 provider HTTP {exc.code}" + (f" ({detail})" if detail else ""),
                status=exc.code, code="JUDGE_PROVIDER_HTTP_ERROR",
            ) from exc
        except Exception as exc:
            raise JudgeProviderError(
                f"裁判 provider 不可达或超时: {type(exc).__name__}", code="JUDGE_PROVIDER_TRANSPORT_ERROR",
            ) from exc
        latency_ms = int((time.perf_counter() - started) * 1000)
        try:
            choices = data.get("choices") or []
            content = choices[0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise JudgeProviderError("裁判 provider 响应缺少 choices[0].message.content",
                                     code="JUDGE_PROVIDER_RESPONSE_INVALID") from exc
        parsed = _parse_json_content(content)
        try:
            score = float(parsed["score"])
            label = str(parsed["label"])
            reason = str(parsed.get("reason") or "")
        except (KeyError, TypeError, ValueError) as exc:
            raise JudgeProviderError("裁判输出缺少 score/label", code="JUDGE_OUTPUT_INVALID") from exc
        if not 0.0 <= score <= 1.0 or label not in ("pass", "fail"):
            raise JudgeProviderError("裁判输出 score/label 超出范围", code="JUDGE_OUTPUT_INVALID")
        return JudgeScore(
            score=score, label=label, reason=reason[:1000],
            judge_version=calibration.judge_version, prompt_version=calibration.prompt_version,
            model=str(data.get("model") or self.connection.model), latency_ms=latency_ms,
            usage=dict(data.get("usage") or {}), raw_response_id=data.get("id"),
        )


__all__ = [
    "JudgeConnection", "JudgeProviderError", "JudgeScore", "OpenAICompatJudgeClient",
    "DEFAULT_SYSTEM_PROMPTS", "build_messages",
]
