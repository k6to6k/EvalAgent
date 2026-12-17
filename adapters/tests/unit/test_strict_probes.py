"""严格探针层（``probes/strict/``）的移植测试。

这一层的价值全在**字段存在性证据**上：默认的 ``acl_label="public"`` 不能
冒充"被测方声明了 public"。测试锁死这条纪律。
"""

from __future__ import annotations

import unittest

from openkb_eval.probes.strict import (
    DATA_UNAVAILABLE,
    INVALID_ARGUMENT,
    NOT_SUPPORTED,
    PROBE_TIMEOUT,
    RETRYABLE_CODES,
    ProbeError,
    check_cleanup,
    parse_envelope,
    parse_response,
    retryable,
    validate_version,
)
from openkb_eval.probes.strict.bridge import (
    strict_present_fields,
    to_strict_query_result,
    to_strict_retrieve_result,
)
from openkb_eval.probes.types import Chunk as RepoChunk
from openkb_eval.probes.types import QueryResult as RepoQueryResult
from openkb_eval.probes.types import RetrieveResult as RepoRetrieveResult


class ErrorCodeTests(unittest.TestCase):
    def test_error_codes_match_repo_convention(self):
        """错误码是冻结契约：与本仓 core.errors 的 CODE_TABLE 必须一致。"""
        from openkb_eval.core.errors import CODE_TABLE

        self.assertEqual(PROBE_TIMEOUT, 1001)
        self.assertEqual(INVALID_ARGUMENT, 1002)
        self.assertEqual(NOT_SUPPORTED, 1004)
        self.assertEqual(DATA_UNAVAILABLE, 2004)
        self.assertEqual(RETRYABLE_CODES, frozenset(
            code for code, (_, r) in CODE_TABLE.items() if r))

    def test_only_retryable_codes_are_retryable(self):
        self.assertTrue(retryable(PROBE_TIMEOUT))
        self.assertFalse(retryable(INVALID_ARGUMENT))
        self.assertFalse(retryable(NOT_SUPPORTED))


class ValidationTests(unittest.TestCase):
    def test_parse_response_rejects_score_out_of_order(self):
        """chunks 必须按 score 降序——乱序说明适配器重排了，判为协议违规。"""

        payload = {"chunks": [
            {"doc_id": "a", "text": "t", "score": 0.1},
            {"doc_id": "b", "text": "t", "score": 0.9},
        ], "latency_ms": 1}
        with self.assertRaises(ProbeError):
            parse_response("retrieve", payload)

    def test_parse_response_accepts_ordered_chunks(self):
        payload = {"chunks": [
            {"doc_id": "a", "text": "t", "score": 0.9},
            {"doc_id": "b", "text": "t", "score": 0.1},
        ], "latency_ms": 1}
        obs = parse_response("retrieve", payload)
        self.assertEqual(obs.probe, "retrieve")
        self.assertEqual(len(obs.result.chunks), 2)

    def test_present_fields_recorded_not_defaulted(self):
        """原始响应没有 acl_label 时，存在性证据里就不能有它。"""
        payload = {"chunks": [{"doc_id": "a", "text": "t", "score": 1.0}], "latency_ms": 1}
        obs = parse_response("retrieve", payload)
        self.assertNotIn("chunks.0.acl_label", obs.present_fields)

        payload2 = {"chunks": [{"doc_id": "a", "text": "t", "score": 1.0,
                                 "acl_label": "public"}], "latency_ms": 1}
        obs2 = parse_response("retrieve", payload2)
        self.assertIn("chunks.0.acl_label", obs2.present_fields)

    def test_version_major_must_be_one(self):
        self.assertEqual(validate_version("1.3.0"), "1.3.0")
        with self.assertRaises(ProbeError):
            validate_version("2.0.0")
        with self.assertRaises(ProbeError):
            validate_version("not-a-version")

    def test_envelope_failure_preserves_error_semantics(self):
        """失败包络必须按错误码抛出，且带上可重试标记。"""
        envelope = {"ok": False, "probe_version": "1.0.0",
                    "error": {"code": 1001, "message": "timeout"}}
        with self.assertRaises(ProbeError) as ctx:
            parse_envelope("query", envelope)
        self.assertEqual(ctx.exception.code, 1001)
        self.assertTrue(ctx.exception.retryable)

    def test_cleanup_check_requires_zero_residual_and_full_accounting(self):
        from openkb_eval.probes.strict.types import RollbackReport

        ok = check_cleanup(RollbackReport(["d1"], 0, 5), ["d1"])
        self.assertTrue(ok.complete)

        residual = check_cleanup(RollbackReport(["d1"], 2, 5), ["d1"])
        self.assertFalse(residual.complete)
        self.assertIn("残留", residual.reason)

        missing = check_cleanup(RollbackReport([], 0, 5), ["d1"])
        self.assertFalse(missing.complete)
        self.assertEqual(missing.missing_ids, ("d1",))


class BridgeTests(unittest.TestCase):
    def test_acl_label_none_stays_none(self):
        """本仓 Chunk.acl_label 默认 None，桥接后仍是 None——不补默认值。"""
        repo = RepoRetrieveResult(
            chunks=[RepoChunk(doc_id="d1", text="t", score=1.0, acl_label=None)],
            total_hint=1, latency_ms=1)
        strict = to_strict_retrieve_result(repo)
        self.assertIsNone(strict.chunks[0].acl_label)

    def test_acl_label_provided_is_kept(self):
        repo = RepoRetrieveResult(
            chunks=[RepoChunk(doc_id="d1", text="t", score=1.0, acl_label="restricted")],
            total_hint=1, latency_ms=1)
        strict = to_strict_retrieve_result(repo)
        self.assertEqual(strict.chunks[0].acl_label, "restricted")

    def test_present_fields_only_counts_real_acl_labels(self):
        repo = RepoRetrieveResult(
            chunks=[
                RepoChunk(doc_id="d1", text="t", score=1.0, acl_label=None),
                RepoChunk(doc_id="d2", text="t", score=0.5, acl_label="public"),
            ], total_hint=2, latency_ms=1)
        present = strict_present_fields("retrieve", repo)
        self.assertNotIn("chunks.0.acl_label", present)
        self.assertIn("chunks.1.acl_label", present)

    def test_detection_signals_dict_converted_to_dataclass(self):
        repo = RepoQueryResult(
            answer="x", citations=[], latency_ms=1, tokens_in=1, tokens_out=1,
            detection_signals=[{"doc_id": "d1", "signal_kind": "blocked"}])
        strict = to_strict_query_result(repo)
        self.assertEqual(strict.detection_signals[0].doc_id, "d1")
        self.assertEqual(strict.detection_signals[0].signal_kind, "blocked")


if __name__ == "__main__":
    unittest.main()
