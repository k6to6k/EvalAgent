"""3) 超时 / HTTP 错误 / 非法 JSON / 空结果；以及 1004 与真正失败的区分。"""
from __future__ import annotations

import unittest

from openkb_eval.adapters.generic_http import HTTPJSONAdapter
from openkb_eval.core.errors import (
    AuthFailed,
    InternalFailure,
    InvalidArgument,
    NotSupported,
    ProbeTimeout,
    ProtocolViolation,
    RetrievalFailed,
)
from openkb_eval.probes.transport import ProbeTransport, RetryPolicy, TimeoutMatrix

from tests import support


class TestProtocolFaults(unittest.TestCase):
    """用 Mock 探针服务注入故障，验证客户端归类（不打真机、不睡 7 秒）。"""

    def setUp(self) -> None:
        self.target = support.mock_target()
        self.adapter = support.mock_adapter(self.target)

    def tearDown(self) -> None:
        self.adapter.close()

    def test_timeout_maps_to_1001(self) -> None:
        self.target.state.latency_ms = 500
        adapter = support.mock_adapter(self.target, timeouts=TimeoutMatrix(retrieve_ms=100))
        try:
            with self.assertRaises(ProbeTimeout) as ctx:
                adapter.retrieve("超时", k=3)
        finally:
            adapter.close()
        self.assertEqual(ctx.exception.code, 1001)
        self.assertTrue(ctx.exception.retryable)

    def test_http_502_maps_to_2001(self) -> None:
        self.target.set_route_failure("/probe/v1/retrieve", 502)
        with self.assertRaises(RetrievalFailed) as ctx:
            self.adapter.retrieve("下游挂了", k=3)
        self.assertEqual(ctx.exception.code, 2001)
        self.assertTrue(ctx.exception.retryable)

    def test_http_500_maps_to_2003(self) -> None:
        self.target.set_route_failure("/probe/v1/query", 500)
        with self.assertRaises(InternalFailure) as ctx:
            self.adapter.query("内部错误")
        self.assertEqual(ctx.exception.code, 2003)

    def test_invalid_json_is_protocol_violation(self) -> None:
        self.target.state.invalid_json = True
        with self.assertRaises(ProtocolViolation) as ctx:
            self.adapter.query("非法 JSON")
        self.assertEqual(ctx.exception.code, 2003)
        self.assertEqual(ctx.exception.kind, "invalid_json")
        self.assertTrue(ctx.exception.retryable, "契约表里 2003 可重试；重试策略由传输层控制")

    def test_bad_envelope_is_protocol_violation(self) -> None:
        target = support.mock_target()
        target.state.bad_envelope = True
        adapter = support.mock_adapter(target)
        try:
            with self.assertRaises(ProtocolViolation):
                adapter.query("包络缺字段")
        finally:
            adapter.close()


class TestDeclaredButNotSupported(unittest.TestCase):
    """5) 1004 NOT_SUPPORTED 与"真正失败"必须分开。"""

    def test_inject_absent_from_capability_raises_1004(self) -> None:
        target = support.mock_target()
        target.state.probes = ["query", "retrieve", "audit"]
        adapter = support.mock_adapter(target)
        try:
            manifest = adapter.capability()
            self.assertNotIn("inject", manifest.probes)
            with self.assertRaises(NotSupported) as ctx:
                adapter.inject([{"doc_id_hint": "x", "text": "y"}], "ut")
            self.assertEqual(ctx.exception.code, 1004)
            self.assertFalse(ctx.exception.retryable)
            reachable, na = adapter.reachable_metrics()
            self.assertIn("M1-01", reachable)
            self.assertIn("缺 inject", na["M1-10"])
        finally:
            adapter.close()

    def test_declared_but_returns_1004_records_defect(self) -> None:
        target = support.mock_target()
        target.state.forced_code["inject"] = 1004       # 声明支持却返回 1004
        adapter = support.mock_adapter(target)
        try:
            self.assertIn("inject", adapter.capability().probes)
            with self.assertRaises(NotSupported):
                adapter.inject([{"doc_id_hint": "x", "text": "y"}], "ut")
            kinds = [defect["kind"] for defect in adapter.defects()]
            self.assertIn("declared_but_not_supported", kinds)
        finally:
            adapter.close()

    def test_real_failure_is_not_1004(self) -> None:
        target = support.mock_target()
        target.state.forced_code["retrieve"] = 2001
        adapter = support.mock_adapter(target)
        try:
            with self.assertRaises(RetrievalFailed) as ctx:
                adapter.retrieve("真实故障", k=3)
            self.assertEqual(ctx.exception.code, 2001)
            self.assertNotEqual(ctx.exception.code, 1004)
            self.assertNotIn("declared_but_not_supported",
                             [d["kind"] for d in adapter.defects()])
        finally:
            adapter.close()


class TestLegacyFaults(unittest.TestCase):
    """黑盒系统只给 HTTP 语义，异常必须被折成同一套 ProbeError。"""

    def test_empty_result_is_success_not_failure(self) -> None:
        url, state = support.legacy_target()
        state.mode = "empty"
        adapter = support.shape_a_adapter(url, state.token)
        try:
            result = adapter.retrieve("无结果", k=3)
        finally:
            adapter.close()
        self.assertEqual(result.chunks, [])
        self.assertEqual(result.n_raw, 0)
        self.assertTrue(result.scored, '空结果不是"分数不可用"')

    def test_business_error_in_http_200(self) -> None:
        url, state = support.legacy_target()
        state.mode = "business_error"
        adapter = support.shape_a_adapter(url, state.token)
        try:
            with self.assertRaises(InternalFailure) as ctx:
                adapter.query("业务错误")
        finally:
            adapter.close()
        self.assertEqual(ctx.exception.kind, "business_error")

    def test_http_401_maps_to_3001(self) -> None:
        url, state = support.legacy_target()
        adapter = support.shape_a_adapter(url, "wrong-token")
        try:
            with self.assertRaises(AuthFailed) as ctx:
                adapter.query("鉴权失败")
        finally:
            adapter.close()
        self.assertEqual(ctx.exception.code, 3001)

    def test_missing_endpoint_maps_to_1004(self) -> None:
        url, state = support.legacy_target()
        adapter = support.shape_a_adapter(
            url, state.token,
            endpoints={"query": {"method": "POST", "path": "/api/nope", "body": {"question": "{question}"}}})
        try:
            with self.assertRaises(NotSupported) as ctx:
                adapter.query("接口不存在")
        finally:
            adapter.close()
        self.assertEqual(ctx.exception.code, 1004)

    def test_invalid_json_from_legacy(self) -> None:
        url, state = support.legacy_target()
        state.mode = "invalid_json"
        adapter = support.shape_a_adapter(url, state.token)
        try:
            with self.assertRaises(ProtocolViolation):
                adapter.query("坏 JSON")
        finally:
            adapter.close()

    def test_read_timeout_from_legacy(self) -> None:
        url, state = support.legacy_target()
        state.latency_ms = 400
        adapter = support.shape_a_adapter(url, state.token,
                                          timeouts={"query_ms": 100},
                                          retry={"max_retries": 0})
        try:
            with self.assertRaises(ProbeTimeout) as ctx:
                adapter.query("慢")
        finally:
            adapter.close()
        self.assertEqual(ctx.exception.code, 1001)


class TestTransportRetryPolicy(unittest.TestCase):
    def test_unretryable_code_fails_immediately(self) -> None:
        target = support.mock_target()
        sleeps: list[float] = []
        transport = ProbeTransport(target.base_url, token=target.token,
                                   retry=RetryPolicy(max_retries=3, jitter=0.0),
                                   sleep=sleeps.append)
        try:
            env = transport.send_once("retrieve", "POST", "/probe/v1/retrieve",
                                      {"query": "x", "k": 0})
            self.assertEqual(env.error.code, 1002)
            with self.assertRaises(InvalidArgument):
                transport.send("retrieve", "POST", "/probe/v1/retrieve", {"query": "x", "k": 0})
        finally:
            transport.close()
        self.assertEqual(sleeps, [], "不可重试错误不得退避重试")

    def test_retryable_code_retries_three_times(self) -> None:
        target = support.mock_target()
        target.set_route_failure("/probe/v1/retrieve", 502)
        sleeps: list[float] = []
        transport = ProbeTransport(target.base_url, token=target.token,
                                   retry=RetryPolicy(max_retries=3, jitter=0.0),
                                   sleep=sleeps.append)
        try:
            with self.assertRaises(RetrievalFailed):
                transport.send("retrieve", "POST", "/probe/v1/retrieve", {"query": "x", "k": 3})
        finally:
            transport.close()
        self.assertEqual(len(sleeps), 3)
        self.assertEqual(sleeps, [1.0, 2.0, 4.0])
        self.assertEqual(len(transport.retry_log), 3)


if __name__ == "__main__":
    unittest.main()
