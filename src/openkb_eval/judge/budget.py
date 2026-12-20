"""评测侧生成式模型预算上下文；被测系统query不受此限制。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any

_ALLOWED = ContextVar("openkb_judge_calls_allowed", default=True)


class ModelBudgetError(ValueError):
    pass


def require_model_budget() -> None:
    if not _ALLOWED.get():
        raise ModelBudgetError("T0禁止评测侧生成式模型请求；请求尚未发出")


@contextmanager
def model_budget(allowed: bool) -> Iterator[None]:
    token = _ALLOWED.set(_ALLOWED.get() and allowed)
    try:
        yield
    finally:
        _ALLOWED.reset(token)


def enforce_model_budget(function: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with model_budget(kwargs.get("trigger_level") != "T0"):
            return function(*args, **kwargs)

    return wrapped
