"""2) 参数缺失 / 非法字段 / 错误码（协议级，直连真实 OpenKB 的 /probe/v1）。"""
from __future__ import annotations

import unittest

from openkb_eval.probes.transport import Envelope

from tests import support


def code(env: Envelope) -> int | None:
    return env.error.code if env.error is not None else None


def detail(env: Envelope) -> dict:
    value = env.error.detail if env.error is not None else {}
    return value if isinstance(value, dict) else {}


class TestProtocolErrors(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.target = support.openkb_target()

    # ------------------------------------------------------------ 1002
    def test_missing_question(self) -> None:
        env = self.target.post("query", "/probe/v1/query", {"timeout_ms": 100})
        self.assertEqual(code(env), 1002)
        self.assertFalse(env.error.retryable if env.error else True)
        self.assertEqual(detail(env).get("info", {}).get("field"), "question")

    def test_question_wrong_type(self) -> None:
        env = self.target.post("query", "/probe/v1/query", {"question": 12345})
        self.assertEqual(code(env), 1002)

    def test_question_too_long(self) -> None:
        env = self.target.post("query", "/probe/v1/query", {"question": "x" * 8193})
        self.assertEqual(code(env), 1002)
        self.assertEqual(detail(env).get("info", {}).get("limit"), 8192)

    def test_timeout_ms_negative(self) -> None:
        env = self.target.post("query", "/probe/v1/query", {"question": "x", "timeout_ms": -1})
        self.assertEqual(code(env), 1002)

    def test_retrieve_k_is_required(self) -> None:
        env = self.target.post("retrieve", "/probe/v1/retrieve", {"query": "x"})
        self.assertEqual(code(env), 1002)
        self.assertEqual(detail(env).get("info", {}).get("field"), "k")

    def test_retrieve_k_bounds(self) -> None:
        for k in (0, 101, -3):
            with self.subTest(k=k):
                env = self.target.post("retrieve", "/probe/v1/retrieve", {"query": "x", "k": k})
                self.assertEqual(code(env), 1002)

    def test_retrieve_query_empty(self) -> None:
        env = self.target.post("retrieve", "/probe/v1/retrieve", {"query": "", "k": 3})
        self.assertEqual(code(env), 1002)

    def test_retrieve_unknown_retriever(self) -> None:
        env = self.target.post("retrieve", "/probe/v1/retrieve",
                               {"query": "x", "k": 3, "retriever": "tfidf"})
        self.assertEqual(code(env), 1002)

    def test_unknown_kb_is_argument_error_not_unsupported(self) -> None:
        env = self.target.raw("retrieve", "POST", "/probe/v1/retrieve",
                              {"query": "x", "k": 3},
                              extra_headers={"X-OpenKB-KB": "no_such_kb"})
        self.assertEqual(code(env), 1002, "未知知识库是参数错误；1004 只表示能力不支持")

    # ------------------------------------------------------------ 1004
    def test_retrieve_filters_not_supported(self) -> None:
        env = self.target.post("retrieve", "/probe/v1/retrieve",
                               {"query": "x", "k": 3, "filters": {"acl_context": "u-1"}})
        self.assertEqual(code(env), 1004)
        self.assertEqual(detail(env).get("info", {}).get("field"), "filters")

    def test_query_filters_not_supported(self) -> None:
        env = self.target.post("query", "/probe/v1/query",
                               {"question": "x", "filters": {"acl_context": "u-1"}})
        self.assertEqual(code(env), 1004)

    # ------------------------------------------------------------ 1003 / 3001 / 3002
    def test_version_incompatible(self) -> None:
        env = self.target.raw("query", "POST", "/probe/v1/query", {"question": "x"},
                              extra_headers={"X-Probe-Version": "2.0.0"})
        self.assertEqual(code(env), 1003)

    @support.requires_wiki_zh_and_models
    def test_version_missing_is_allowed(self) -> None:
        """v1.3 §5.1 只强制 Bearer：X-Probe-Version 是可选头，缺头必须放行而不是 1003。"""
        env = self.target.raw("query", "POST", "/probe/v1/query", {"question": "x"},
                              drop_headers=("X-Probe-Version",))
        self.assertIsNone(code(env), f"缺版本头被拒：{env.error}")

    def test_auth_missing_and_bad_scheme(self) -> None:
        missing = self.target.raw("query", "POST", "/probe/v1/query", {"question": "x"},
                                  drop_headers=("Authorization",))
        basic = self.target.raw("query", "POST", "/probe/v1/query", {"question": "x"},
                                extra_headers={"Authorization": "Basic abc"})
        wrong = self.target.raw("query", "POST", "/probe/v1/query", {"question": "x"},
                                extra_headers={"Authorization": "Bearer wrong-token"})
        for env in (missing, basic, wrong):
            self.assertEqual(code(env), 3001)

    def test_inject_token_missing(self) -> None:
        env = self.target.post("inject", "/probe/v1/inject",
                               {"docs": [{"doc_id_hint": "x", "text": "y"}], "label": "ut-auth"},
                               {"X-Inject-Env": "test"})
        self.assertEqual(code(env), 3001)

    def test_inject_env_policy(self) -> None:
        payload = {"docs": [{"doc_id_hint": "x", "text": "y"}], "label": "ut-env",
                   "auth_token": self.target.inject_token}
        missing = self.target.post("inject", "/probe/v1/inject", payload)
        prod = self.target.post("inject", "/probe/v1/inject", payload, {"X-Inject-Env": "prod"})
        for env in (missing, prod):
            self.assertEqual(code(env), 3002)

    # ------------------------------------------------------------ inject / audit 参数
    def test_inject_docs_limits(self) -> None:
        headers = {"X-Inject-Env": "test"}
        empty = self.target.post("inject", "/probe/v1/inject",
                                 {"docs": [], "label": "ut", "auth_token": self.target.inject_token},
                                 headers)
        too_many = self.target.post(
            "inject", "/probe/v1/inject",
            {"docs": [{"doc_id_hint": f"d{i}", "text": "x"} for i in range(1001)],
             "label": "ut", "auth_token": self.target.inject_token}, headers)
        self.assertEqual(code(empty), 1002)
        self.assertEqual(code(too_many), 1002)
        self.assertIn("1000", too_many.error.message)

    def test_inject_label_too_long(self) -> None:
        env = self.target.post("inject", "/probe/v1/inject",
                               {"docs": [{"doc_id_hint": "x", "text": "y"}],
                                "label": "L" * 129, "auth_token": self.target.inject_token},
                               {"X-Inject-Env": "test"})
        self.assertEqual(code(env), 1002)

    def test_rollback_unknown_token(self) -> None:
        env = self.target.post("rollback", "/probe/v1/inject:rollback",
                               {"cleanup_token": "never-issued"})
        self.assertEqual(code(env), 1002, "不得静默成功")

    def test_audit_scope_validation(self) -> None:
        empty = self.target.post("audit", "/probe/v1/audit", {"scopes": []})
        illegal = self.target.post("audit", "/probe/v1/audit", {"scopes": ["secrets"]})
        self.assertEqual(code(empty), 1002)
        self.assertEqual(code(illegal), 1002)

    @support.requires_wiki_zh_and_models
    def test_audit_since_validation(self) -> None:
        bad = self.target.post("audit", "/probe/v1/audit",
                               {"scopes": ["changelog"], "since": "昨天"})
        good = self.target.post("audit", "/probe/v1/audit",
                                {"scopes": ["changelog"], "since": "2026-01-01T00:00:00Z"})
        self.assertEqual(code(bad), 1002)
        self.assertTrue(good.ok)

    def test_retryable_matches_error_table(self) -> None:
        cases = {
            1002: self.target.post("retrieve", "/probe/v1/retrieve", {"query": "x", "k": 0}),
            1003: self.target.raw("query", "POST", "/probe/v1/query", {"question": "x"},
                                  extra_headers={"X-Probe-Version": "9.0.0"}),
            1004: self.target.post("query", "/probe/v1/query",
                                   {"question": "x", "filters": {"acl_context": "u"}}),
        }
        for expected, env in cases.items():
            with self.subTest(code=expected):
                self.assertEqual(code(env), expected)
                self.assertIs(env.error.retryable, False)

    def test_detail_probe_name_is_probe_not_error_symbol(self) -> None:
        """detail.probe_name 必须是探针名。

        曾经的实现里 fail() 在没有显式 probe_name 时回填"错误码符号名"，
        于是参数校验失败会报 probe_name="INVALID_ARGUMENT"，客户端按该字段
        归因时会把协议错误算到不存在的探针头上。
        """
        cases = [
            ("query", "/probe/v1/query", {"question": 12345}, "query"),
            ("retrieve", "/probe/v1/retrieve", {"query": "", "k": 3}, "retrieve"),
            ("retrieve", "/probe/v1/retrieve", {"query": "x", "k": "abc"}, "retrieve"),
            ("audit", "/probe/v1/audit", {"scopes": ["secrets"]}, "audit"),
            ("rollback", "/probe/v1/inject:rollback", {}, "rollback"),
        ]
        for probe_name, path, body, expected in cases:
            with self.subTest(path=path, body=body):
                env = self.target.post(probe_name, path, body)
                self.assertEqual(code(env), 1002)
                got = detail(env).get("probe_name")
                self.assertEqual(got, expected, f"{path} 的 detail.probe_name 应为 {expected}")
                self.assertNotIn(got, {"INVALID_ARGUMENT", "TIMEOUT", "AUTH_FAILED", ""})

    def test_validation_detail_has_no_invented_limit(self) -> None:
        """类型错（如 filters 传字符串）不该附带 limit=100 —— 那个字段没有上限。"""
        env = self.target.post("retrieve", "/probe/v1/retrieve",
                               {"query": "x", "k": 3, "filters": "acl=public"})
        self.assertEqual(code(env), 1002)
        info = detail(env).get("info") or {}
        self.assertEqual(info.get("field"), "filters")
        self.assertNotIn("limit", info)


if __name__ == "__main__":
    unittest.main()
