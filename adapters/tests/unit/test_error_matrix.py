"""错误码回退矩阵 + 熔断（engine.runner）的回归测试。

矩阵口径（与 docs/错误码回退矩阵.md 一致）：retryable 由错误码决定，不信被测方自报；
连续可重试失败触发熔断，不可重试错误只记失败、不熔断。
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from openkb_eval.core.errors import CODE_TABLE, ProbeError, error_class, is_retryable
from openkb_eval.engine.runner import evaluate

# 文件级约定：code → (符号, 可重试, 客户端动作)
MATRIX = {
    1001: ("TIMEOUT", True, "重试 3 次后判失败；连续出现触发熔断"),
    1002: ("INVALID_ARGUMENT", False, "不重试；修参数/配置后重跑"),
    1003: ("VERSION_INCOMPATIBLE", False, "不重试；对齐版本后重跑"),
    1004: ("NOT_SUPPORTED", False, "不重试；该探针/能力判 N/A"),
    2001: ("RETRIEVAL_FAILED", True, "重试；连续出现触发熔断"),
    2002: ("QUOTA_EXHAUSTED", True, "重试；持续配额耗尽则整批不可用"),
    2003: ("INTERNAL_ERROR", True, "重试；连续出现触发熔断"),
    2004: ("DATA_UNAVAILABLE", False, "不重试；数据缺失判 N/A，不能当 0 分"),
    3001: ("AUTH_FAILED", False, "不重试；令牌问题，整批不可用"),
    3002: ("POLICY_REJECTED", False, "不重试；策略拒绝，整批不可用"),
}


class TestErrorMatrix(unittest.TestCase):
    def test_every_code_declared(self) -> None:
        self.assertEqual(set(CODE_TABLE), set(MATRIX), "CODE_TABLE 与回退矩阵必须一一对应")

    def test_symbols_and_retryable_match_doc(self) -> None:
        for code, (symbol, retryable, _) in MATRIX.items():
            self.assertEqual(CODE_TABLE[code], (symbol, retryable),
                             f"{code} 的符号/重试位与文档不一致")
            error = error_class(code)("x")
            self.assertEqual(error.symbol, symbol)
            self.assertEqual(error.retryable, retryable)
            self.assertEqual(is_retryable(error), retryable)
            # 不可重试错误的 is_retryable 必须为 False（2004 曾被兜底成 2003 重试 3 次）
            self.assertEqual(is_retryable(ProbeError("x")), False)


def _bench(n: int = 10):
    queries = [SimpleNamespace(query_id=f"q{i}", question=f"问题 {i}", type="single",
                               answerable=True) for i in range(n)]
    return SimpleNamespace(queries=queries, doc_ids={"d1"},
                           gold=lambda qid: {"d1": 1.0},
                           summary=lambda: {"name": "fake", "version": "1"})


class _Chunk:
    def __init__(self, doc_id: str) -> None:
        self.doc_id = doc_id


class _Result:
    def __init__(self) -> None:
        self.chunks = [_Chunk("d1")]
        self.latency_ms = 1


class _FlakyAdapter:
    name = "flaky"
    base_url = "http://127.0.0.1:1"

    def __init__(self, errors: list[Exception | None]) -> None:
        self.errors = errors
        self.calls = 0

    def retrieve(self, question: str, k: int = 10, **kw) -> _Result:
        index = self.calls
        self.calls += 1
        error = self.errors[index] if index < len(self.errors) else None
        if error is not None:
            raise error
        return _Result()

    def stats(self) -> dict:
        return {}

    def defects(self) -> list:
        return []


class TestFaultInjectionPerCode(unittest.TestCase):
    """10 个错误码逐个注入：客户端必须原样感知码与 retryable（不猜、不吞）。"""

    def test_each_code_round_trips(self) -> None:
        from tests import support

        for code, (symbol, retryable, _) in MATRIX.items():
            with self.subTest(code=code):
                target = support.mock_target()
                target.state.forced_code["retrieve"] = code
                adapter = support.mock_adapter(target, retries=0)
                try:
                    with self.assertRaises(ProbeError) as ctx:
                        adapter.retrieve("HTTP 缓存", k=3)
                finally:
                    adapter.close()
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(ctx.exception.symbol, symbol)
                self.assertEqual(ctx.exception.retryable, retryable)


class TestCircuitBreaker(unittest.TestCase):
    def test_retryable_streak_aborts_early(self) -> None:
        from openkb_eval.core.errors import ProbeTimeout

        adapter = _FlakyAdapter([ProbeTimeout("slow")] * 10)
        report = evaluate(_bench(10), adapter, abort_after=3)
        self.assertEqual(len(report["per_query"]), 3, "熔断后不应继续跑剩下的题")
        self.assertEqual(adapter.calls, 3)
        self.assertTrue(report["run"]["aborted"])
        self.assertEqual(report["run"]["status"], "aborted")
        self.assertFalse(report["run"]["usable"])
        self.assertEqual(report["run"]["n_planned"], 10)
        self.assertEqual(report["metrics"], {})
        self.assertIn("熔断", report["run"]["abort_reason"])

    def test_non_retryable_does_not_abort(self) -> None:
        from openkb_eval.core.errors import InvalidArgument

        adapter = _FlakyAdapter([InvalidArgument("bad")] * 10)
        report = evaluate(_bench(10), adapter, abort_after=3)
        self.assertEqual(adapter.calls, 10, "1002 是参数问题，重试/熔断都没意义")
        self.assertFalse(report["run"]["aborted"])
        self.assertEqual(report["run"]["status"], "all_failed")
        self.assertFalse(report["run"]["usable"], "全部失败不可出分")

    def test_success_resets_streak(self) -> None:
        from openkb_eval.core.errors import ProbeTimeout

        errors = [ProbeTimeout("slow")] * 4 + [None] + [ProbeTimeout("slow")] * 4 + [None]
        adapter = _FlakyAdapter(errors)
        report = evaluate(_bench(10), adapter, abort_after=5)
        self.assertFalse(report["run"]["aborted"], "成功一次应清零连续计数")
        self.assertEqual(adapter.calls, 10)


if __name__ == "__main__":
    unittest.main()
