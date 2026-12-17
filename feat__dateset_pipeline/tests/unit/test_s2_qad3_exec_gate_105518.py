# -*- coding: utf-8 -*-
"""105518 单测：批次执行闸门（白名单/每题 1 次/整批封顶/暂停放行/身份守卫）。

三拦截硬要求（105518 原文）：冻结清单外请求、同题重复发送、第 13 次请求
都会被拦截；程序失败暂停等放行；身份守卫沿用（model_reported ≠ 请求
model → 失败留痕并暂停）。零模型调用。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import (  # noqa: E402
    BatchExecGate,
    GateBlockedError,
    GateBlockedReason,
    PlanEntry,
    estimate_tokens_for_chars,
)


def entry(task_id: str) -> PlanEntry:
    return PlanEntry(task_id=task_id, seed_id=f"D3-105506-{task_id}",
                     chain_id=f"REF|x|y|第{task_id}条", canonical_digest="d" * 64,
                     doc_a_id="a", doc_b_id="b", prompt_sha256="p" * 64,
                     prompt_chars=5_000, est_input_tokens=None)


def gate(n: int = 12) -> BatchExecGate:
    return BatchExecGate([entry(f"N{i:02d}") for i in range(1, n + 1)],
                         batch_calls_cap=12)


PARAMS = {"model": "glm-5.3", "temperature": 0.0, "seed": 20261110}


def test_out_of_freeze_list_blocked():
    g = gate()
    with pytest.raises(GateBlockedError) as e:
        g.authorize("X99")
    assert e.value.reason is GateBlockedReason.NOT_IN_FREEZE_LIST
    assert g.summary()["requests_sent"] == 0  # 拦截不消耗次数


def test_duplicate_send_blocked():
    g = gate()
    g.record_send("N01", PARAMS, outcome="accepted", model_reported="glm-5.3")
    with pytest.raises(GateBlockedError) as e:
        g.authorize("N01")
    assert e.value.reason is GateBlockedReason.DUPLICATE_SEND


def test_thirteenth_request_blocked_any_form():
    g = gate()
    for i in range(1, 13):
        g.record_send(f"N{i:02d}", PARAMS, outcome="accepted",
                      model_reported="glm-5.3")
    # 清单外第 13 次：拦在最早可判断环节（白名单层）
    with pytest.raises(GateBlockedError) as e:
        g.authorize("X01")
    assert e.value.reason is GateBlockedReason.NOT_IN_FREEZE_LIST
    # 清单内第 13 次（重发/他题）：整批封顶拦截
    for task in ("N01", "N07"):
        with pytest.raises(GateBlockedError) as e:
            g.authorize(task)
        assert e.value.reason is GateBlockedReason.BATCH_CAP_REACHED
    assert g.summary()["requests_sent"] == 12


def test_program_failure_pauses_until_release():
    g = gate()
    for i in range(1, 6):
        g.record_send(f"N{i:02d}", PARAMS, outcome="accepted",
                      model_reported="glm-5.3")
    g.fail("N06", "parse_failed_syntax")
    assert g.paused
    with pytest.raises(GateBlockedError) as e:
        g.authorize("N07")
    assert e.value.reason is GateBlockedReason.BATCH_PAUSED
    assert not g.release("wrong-token")          # 错误 token 不放行
    assert g.release(g.release_token)            # 用户明确放行
    g.record_send("N07", PARAMS, outcome="accepted", model_reported="glm-5.3")
    assert g.summary()["accepted"] == 6


def test_identity_guard_failure_logged_and_pauses():
    g = gate()
    rec = g.record_send("N01", PARAMS, outcome="identity_mismatch",
                        model_reported="wrong-model")
    assert rec.identity_ok is False
    assert g.paused and "identity_mismatch" in g.paused_reason
    with pytest.raises(GateBlockedError):
        g.authorize("N02")


def test_calls_per_task_fixed_at_one():
    with pytest.raises(AssertionError):
        BatchExecGate([entry("N01")], batch_calls_cap=12, calls_per_task=2)


def test_estimate_formula_matches_check_budget_ceil():
    assert estimate_tokens_for_chars(5_000, 2.5) == 2_000
    assert estimate_tokens_for_chars(5_001, 2.5) == 2_001  # ceil
