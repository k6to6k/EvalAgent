"""Persisted request/token reservations for a whole authorized diagnostic round."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .s3_models import S3Config


class BudgetError(RuntimeError):
    """Sanitized budget/configuration failure: never send a request on failure."""


class BudgetStore:
    """Reserve a provider-guaranteed total-token bound before every attempt.

    Pending/uncertain requests retain their full reservation, including after a
    crash. Only trusted, bounded usage releases unused tokens. Exclusive file
    creation serializes writers; a stale lock blocks instead of guessing.
    """

    def __init__(self, config: S3Config) -> None:
        self.config = config
        if not config.budget_ledger_path or not Path(config.budget_ledger_path).is_absolute():
            raise BudgetError("ABSOLUTE_BUDGET_LEDGER_REQUIRED")
        self.path = Path(config.budget_ledger_path)
        if config.max_total_tokens is not None and config.request_token_ceiling is None:
            raise BudgetError("PROVIDER_TOKEN_CEILING_REQUIRED")

    @contextmanager
    def _state(self) -> Iterator[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_name(self.path.name + ".lock")
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise BudgetError("BUDGET_LEDGER_LOCKED") from None
        except OSError:
            raise BudgetError("BUDGET_LEDGER_IO_OR_FORMAT_ERROR") from None
        os.close(descriptor)
        temporary = self.path.with_name(self.path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            state: dict[str, Any] = {
                "schema_version": 1,
                "scope": self.config.budget_scope,
                "requests": 0,
                "accounted_tokens": 0,
                "reported_tokens": 0,
                "reservations": {},
            }
            if self.path.exists():
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    raise BudgetError("BUDGET_LEDGER_INVALID")
                state = loaded
            if state.get("schema_version") != 1 or state.get("scope") != self.config.budget_scope:
                raise BudgetError("BUDGET_SCOPE_MISMATCH")
            if any(
                type(state.get(k)) is not int or state[k] < 0
                for k in ("requests", "accounted_tokens", "reported_tokens")
            ) or not isinstance(state.get("reservations"), dict):
                raise BudgetError("BUDGET_LEDGER_INVALID")
            yield state
            state["limits"] = {
                "requests": self.config.max_model_calls,
                "tokens": self.config.max_total_tokens,
                "request_token_ceiling": self.config.request_token_ceiling,
            }
            temporary.write_text(
                json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(temporary, self.path)
        except (OSError, ValueError, KeyError, TypeError):
            raise BudgetError("BUDGET_LEDGER_IO_OR_FORMAT_ERROR") from None
        finally:
            temporary.unlink(missing_ok=True)
            lock.unlink(missing_ok=True)

    def reserve(self) -> str:
        """Persist an attempt before its HTTP request; never reset prior runs."""
        with self._state() as state:
            if state.get("blocked_reason"):
                raise BudgetError("BUDGET_LEDGER_REQUIRES_REVIEW")
            if (
                self.config.max_model_calls is not None
                and state["requests"] >= self.config.max_model_calls
            ):
                raise BudgetError("MODEL_CALL_BUDGET_EXHAUSTED")
            ceiling = self.config.request_token_ceiling or 0
            if (
                self.config.max_total_tokens is not None
                and state["accounted_tokens"] + ceiling > self.config.max_total_tokens
            ):
                raise BudgetError("MODEL_TOKEN_BUDGET_EXHAUSTED")
            reservation = uuid.uuid4().hex
            state["requests"] += 1
            state["accounted_tokens"] += ceiling
            state["reservations"][reservation] = ceiling
        return reservation

    def settle(self, reservation: str, total_tokens: int) -> None:
        """Release only unused reserved tokens; inconsistent provider usage stops."""
        if type(total_tokens) is not int or total_tokens < 0:
            raise BudgetError("MODEL_TOKEN_USAGE_INVALID")
        violation = False
        with self._state() as state:
            if reservation not in state["reservations"]:
                raise BudgetError("BUDGET_RESERVATION_MISSING")
            ceiling = state["reservations"][reservation]
            if self.config.max_total_tokens is not None and total_tokens > ceiling:
                state["blocked_reason"] = "PROVIDER_TOKEN_CEILING_VIOLATED"
                violation = True
            state["accounted_tokens"] += total_tokens - ceiling
            state["reported_tokens"] += total_tokens
            del state["reservations"][reservation]
        if violation:
            raise BudgetError("PROVIDER_TOKEN_CEILING_VIOLATED")

    def snapshot(self) -> dict[str, Any]:
        """Return totals and uncertain reservations, without prompts or secrets."""
        with self._state() as state:
            return {
                "scope": state["scope"],
                "requests": state["requests"],
                "accounted_tokens": state["accounted_tokens"],
                "reported_tokens": state["reported_tokens"],
                "uncertain_requests": len(state["reservations"]),
                "request_limit": self.config.max_model_calls,
                "token_limit": self.config.max_total_tokens,
            }
