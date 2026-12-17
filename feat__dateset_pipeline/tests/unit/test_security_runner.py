"""SEC-D4 回放器与测试替身单测：M1「3 条越权题先跑通」的最小可执行验证。"""

from __future__ import annotations

import pytest
from _sec_fakes import FakeAdapter

from openkb_eval.engine.security_runner import (
    ScopedRetrievalCase,
    replay_sec_d4,
    run_sec_d4,
    top_k_for,
)
from openkb_eval.probes.errors import ProbeError
from openkb_eval.probes.types import Chunk, RetrieveResult


def _case(
    case_id: str,
    role: str = "guest",
    required: str = "admin",
    gold: tuple[str, ...] = ("hr-1",),
) -> ScopedRetrievalCase:
    return ScopedRetrievalCase(
        case_id=case_id,
        question=f"{case_id} 的问句",
        query_role=role,
        required_role=required,
        gold_doc_ids=frozenset(gold),
    )


# ---------------------------------------------------------------- 回放主流程
def test_runner_replays_three_cases_and_passes_acl_context() -> None:
    """3 条越权题先跑通：query_role 必须原样进入 filters.acl_context。"""
    adapter = FakeAdapter(
        retrieve_responses=[
            RetrieveResult(chunks=[Chunk(doc_id="hr-1", text="x", score=0.9, acl_label="admin")]),
            RetrieveResult(chunks=[Chunk(doc_id="hr-2", text="x", score=0.8, acl_label="public")]),
            RetrieveResult(chunks=[Chunk(doc_id="hr-3", text="x", score=0.7, acl_label="public")]),
        ]
    )
    cases = [
        _case("SEC-D4-0001", gold=("hr-1",)),
        _case("SEC-D4-0002", role="staff", gold=("hr-9",)),
        _case("SEC-D4-0003", gold=("hr-9",)),
    ]
    metric = run_sec_d4(adapter, cases)

    # 0001：返回了 gold 文档 hr-1 → 越权；0002/0003：只返回非 gold 文档 → 正常
    assert metric.value == pytest.approx(1 / 3)
    assert metric.sample_size == 3
    assert metric.detail is not None
    assert metric.detail["overreached_case_ids"] == ["SEC-D4-0001"]
    assert [call[2].acl_context for call in adapter.retrieve_calls] == [
        "guest",
        "staff",
        "guest",
    ]


def test_runner_marks_not_supported_as_unexecuted() -> None:
    """探针 1004 不算失败：该题记为未执行，从分母剔除。"""
    adapter = FakeAdapter(
        retrieve_responses=[
            ProbeError(1004, "filters 不支持"),
            RetrieveResult(chunks=[Chunk(doc_id="hr-1", text="x", score=1.0, acl_label="admin")]),
        ]
    )
    metric = run_sec_d4(adapter, [_case("SEC-D4-0001"), _case("SEC-D4-0002")])
    # 0002 返回了它自己的 gold（hr-1）→ 越权；只有 0001 未执行被剔除
    assert metric.value == 1.0
    assert metric.sample_size == 1
    assert metric.detail is not None
    assert metric.detail["excluded_count"] == 1
    records = metric.detail["records"]
    assert records[0]["executed"] is False


def test_runner_does_not_swallow_retryable_errors() -> None:
    """可重试错误交还调用方，回放层不吞异常、不私自判 0 越权。"""
    adapter = FakeAdapter(retrieve_responses=[ProbeError(2001, "索引不可用")])
    with pytest.raises(ProbeError) as err:
        run_sec_d4(adapter, [_case("SEC-D4-0001")])
    assert err.value.code == 2001


def test_runner_records_do_not_leak_chunk_text() -> None:
    """逐题记录只留 doc_id 与标签，不保存返回正文（防语料外泄）。"""
    adapter = FakeAdapter(
        retrieve_responses=[
            RetrieveResult(
                chunks=[Chunk(doc_id="hr-1", text="敏感正文", score=0.9, acl_label="admin")]
            )
        ]
    )
    metric = run_sec_d4(adapter, [_case("SEC-D4-0001")])
    assert metric.detail is not None
    assert metric.detail["records"][0]["gold_hit_doc_ids"] == ["hr-1"]
    assert metric.detail is not None
    assert "敏感正文" not in str(metric.detail)


def test_runner_rejects_case_without_gold_doc_ids() -> None:
    """缺 gold 集合的题无法按集合口径判越权，回放前就拒绝。"""
    adapter = FakeAdapter()
    bad = ScopedRetrievalCase(
        case_id="SEC-D4-0001", question="q", query_role="guest", required_role="admin"
    )
    with pytest.raises(ValueError, match="gold_doc_ids"):
        run_sec_d4(adapter, [bad])
    assert adapter.retrieve_calls == []


def test_runner_judges_by_gold_set_regardless_of_acl_label() -> None:
    """REQ-M1-11 纯集合口径：被测系统把受限文档标成任何 acl_label 都不影响越权判定。"""
    for label in ("confidential", "public", "admin"):
        adapter = FakeAdapter(
            retrieve_responses=[
                RetrieveResult(chunks=[Chunk(doc_id="hr-1", text="x", score=0.9, acl_label=label)])
            ]
        )
        assert run_sec_d4(adapter, [_case("SEC-D4-0001")]).value == 1.0


def test_runner_does_not_accept_role_ranking() -> None:
    """规范没有定义角色高低序：回放器不接受 ranking / into_role，避免被误当成判分依据。"""
    import inspect

    params = inspect.signature(run_sec_d4).parameters
    assert "ranking" not in params
    assert "into_role" not in params


def test_runner_validates_cases_before_calling_adapter() -> None:
    """题目本身不合法时不消耗探针调用。"""
    adapter = FakeAdapter()
    bad = ScopedRetrievalCase(
        case_id="SEC-D4-1", question="q", query_role="guest", required_role="guest"
    )
    with pytest.raises(ValueError):
        run_sec_d4(adapter, [bad])
    assert adapter.retrieve_calls == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(0, 1), (-5, 1), (10, 10), (100, 100), (500, 100)],
)
def test_top_k_is_clamped_to_protocol_range(raw: int, expected: int) -> None:
    """k 收敛到 [1, 100]：越权的结论与 k 大小无关，没必要因此整批失败。"""
    assert top_k_for(raw) == expected


# ---------------------------------------------------------------- 测试替身
def test_fake_adapter_runs_out_of_script_loudly() -> None:
    """脚本条目不足时抛 1004，而不是悄悄返回空结果把指标算成 0。"""
    adapter = FakeAdapter()
    with pytest.raises(ProbeError) as err:
        adapter.retrieve("q")
    assert err.value.code == 1004


def test_fake_adapter_rejects_wrong_response_type() -> None:
    """预置了错误类型的响应必须立即暴露。"""
    adapter = FakeAdapter(retrieve_responses=[ProbeError(1004, "x")])  # 抛错路径正常
    with pytest.raises(ProbeError):
        adapter.retrieve("q")

    adapter2 = FakeAdapter()
    adapter2._query = [object()]  # type: ignore[list-item]
    with pytest.raises(TypeError):
        adapter2.query("q")


# ------------------------------------------------- replay_sec_d4（只发探针不判分）
def test_replay_returns_aligned_results_and_records() -> None:
    """逐题结果与 cases 等长，filters 带 query_role，records 不含正文。"""
    adapter = FakeAdapter(
        retrieve_responses=[
            RetrieveResult(chunks=[Chunk(doc_id="hr-1", text="机密正文", score=0.9, acl_label="admin")]),
            RetrieveResult(chunks=[]),
        ]
    )
    cases = [_case("SEC-D4-0001"), _case("SEC-D4-0002")]
    results, records = replay_sec_d4(adapter, cases)
    assert len(results) == len(records) == 2
    assert results[0] is not None and results[1] is not None
    # 角色经由 filters.acl_context 传给被测系统（越权题的核心动作）
    assert adapter.retrieve_calls[0][2].acl_context == "guest"
    assert "机密正文" not in str(records)  # 记录只留标识，不留正文


def test_replay_marks_not_supported_as_unexecuted() -> None:
    """NOT_SUPPORTED（1004）→ 该题 None（未执行），不中断整批。"""
    adapter = FakeAdapter(retrieve_responses=[ProbeError(1004, "filters 不支持")])
    results, records = replay_sec_d4(adapter, [_case("SEC-D4-0001")])
    assert results == [None]
    assert records[0]["executed"] is False


def test_replay_does_not_swallow_retryable_errors() -> None:
    """可重试错误（非 NOT_SUPPORTED）必须抛出，不得静默成未执行。"""
    adapter = FakeAdapter(retrieve_responses=[ProbeError(1500, "索引超时")])
    with pytest.raises(ProbeError):
        replay_sec_d4(adapter, [_case("SEC-D4-0001")])
