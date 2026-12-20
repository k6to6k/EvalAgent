"""预算账本三态、警示出口与 token 软预算的单元测试。"""
from __future__ import annotations

import pytest

from openkb_eval.agent_core.errors import LLMBudgetExceeded
from openkb_eval.evolve.context import BudgetLedger


def test_zero_limit_means_unlimited() -> None:
    ledger = BudgetLedger(llm_call_limit=0)
    for _ in range(50):
        ledger.consume_llm_call()
    assert ledger.llm_calls == 50
    assert not ledger.is_exhausted
    assert ledger.drain_warnings() == []


def test_hard_limit_blocks_next_call() -> None:
    ledger = BudgetLedger(llm_call_limit=2)
    ledger.consume_llm_call()
    ledger.consume_llm_call()
    assert ledger.is_exhausted
    with pytest.raises(LLMBudgetExceeded) as exc:
        ledger.consume_llm_call()
    assert exc.value.error_code == "LLM_BUDGET_EXCEEDED"
    assert ledger.llm_calls == 2


def test_warning_fires_at_ratio_and_only_pending_once() -> None:
    ledger = BudgetLedger(llm_call_limit=10, warn_ratio=0.9)
    for _ in range(8):
        ledger.consume_llm_call()
    assert ledger.drain_warnings() == []

    ledger.consume_llm_call()  # 9/10 = 90%
    warnings = ledger.drain_warnings()
    assert [w["code"] for w in warnings] == ["LLM_BUDGET_WARNING"]
    assert warnings[0]["used"] == 9 and warnings[0]["limit"] == 10
    # 取走后清空，不会在同一读数上重复堆积
    assert ledger.drain_warnings() == []


def test_custom_warn_ratio() -> None:
    ledger = BudgetLedger(llm_call_limit=10, warn_ratio=0.5)
    for _ in range(4):
        ledger.consume_llm_call()
    assert ledger.drain_warnings() == []
    ledger.consume_llm_call()
    assert [w["code"] for w in ledger.drain_warnings()] == ["LLM_BUDGET_WARNING"]


def test_llm_warning_fires_only_once_per_loop() -> None:
    """§7.8.4 是「达到 90% 时」的一次性事件，越线后不得每次调用都重复告警。"""
    ledger = BudgetLedger(llm_call_limit=10)
    for _ in range(9):
        ledger.consume_llm_call()
    assert [w["code"] for w in ledger.drain_warnings()] == ["LLM_BUDGET_WARNING"]
    ledger.consume_llm_call()  # 10/10，同一次循环内不再重复
    assert ledger.drain_warnings() == []


def test_small_limit_still_warns() -> None:
    """上限为 1 时 int(1*0.9)=0，若不兜底会静默关闭警示能力。"""
    ledger = BudgetLedger(llm_call_limit=1)
    assert ledger.warning_threshold == 1
    ledger.consume_llm_call()
    assert [w["code"] for w in ledger.drain_warnings()] == ["LLM_BUDGET_WARNING"]


def test_token_soft_budget_never_stops() -> None:
    ledger = BudgetLedger(llm_call_limit=0, token_budget=100)
    ledger.record_tokens(tokens_in=60, tokens_out=40)
    warnings = ledger.drain_warnings()
    assert [w["code"] for w in warnings] == ["TOKEN_BUDGET_WARNING"]
    # 软预算不抛异常，仍可继续计数
    for _ in range(3):
        ledger.consume_llm_call()
    assert ledger.llm_calls == 3


def test_token_warning_emitted_only_once() -> None:
    ledger = BudgetLedger(llm_call_limit=0, token_budget=10)
    ledger.record_tokens(tokens_in=10)
    assert len(ledger.drain_warnings()) == 1
    ledger.record_tokens(tokens_in=10)
    assert ledger.drain_warnings() == []


def test_invalid_warn_ratio_rejected() -> None:
    with pytest.raises(ValueError):
        BudgetLedger(llm_call_limit=1, warn_ratio=0)
    with pytest.raises(ValueError):
        BudgetLedger(llm_call_limit=1, warn_ratio=1.5)


def test_zero_llm_level_rejects_every_call() -> None:
    """T0 零评测侧 LLM：零调用的语义与「0 = 不限」冲突，必须由独立闸门表达。"""
    ledger = BudgetLedger(llm_call_limit=0, zero_llm=True)
    with pytest.raises(LLMBudgetExceeded) as exc:
        ledger.consume_llm_call()
    assert exc.value.error_code == "LLM_NOT_ALLOWED_FOR_LEVEL"
    assert ledger.llm_calls == 0


def test_plan_validation_and_tool_retry_are_independent() -> None:
    ledger = BudgetLedger(llm_call_limit=5, plan_validation_limit=2)
    assert ledger.consume_plan_validation() is True
    assert ledger.consume_plan_validation() is True
    assert ledger.consume_plan_validation() is False
    ledger.consume_tool_retry()
    assert ledger.llm_calls == 0
    assert ledger.plan_validations == 3
    assert ledger.tool_retries == 1
