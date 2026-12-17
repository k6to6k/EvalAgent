"""9) trace、日志脱敏与密钥保护。"""
from __future__ import annotations

import json
import unittest

from openkb_eval.probes.base import assert_inject_target
from openkb_eval.adapters.reference.openkb import OpenKBAdapter
from openkb_eval.core.errors import AuthFailed, PolicyRejected
from openkb_eval.probes.transport import ProbeTransport

from tests import support

TOKEN = "ut-secret-token-value"


class TestRedaction(unittest.TestCase):
    def test_authorization_and_tokens_are_redacted(self) -> None:
        transport = ProbeTransport("http://127.0.0.1:1", token=TOKEN)
        try:
            redacted = transport.redacted_headers({
                "Authorization": f"Bearer {TOKEN}",
                "X-API-Key": TOKEN,
                "X-Inject-Token": TOKEN,
                "X-Probe-Version": "1.0.0",
                "Content-Type": "application/json",
            })
        finally:
            transport.close()
        self.assertEqual(redacted["Authorization"], "***REDACTED***")
        self.assertEqual(redacted["X-API-Key"], "***REDACTED***")
        self.assertEqual(redacted["X-Inject-Token"], "***REDACTED***")
        self.assertEqual(redacted["X-Probe-Version"], "1.0.0")
        self.assertNotIn(TOKEN, json.dumps(redacted))

    def test_error_objects_do_not_leak_tokens(self) -> None:
        exc = AuthFailed("Authorization 格式或令牌无效",
                         probe_name="query", detail={"scheme": "Bearer"})
        blob = json.dumps(exc.to_dict(), ensure_ascii=False)
        self.assertNotIn(TOKEN, blob)

    def test_capability_payload_has_no_credentials(self) -> None:
        target = support.mock_target()
        adapter = support.mock_adapter(target)
        try:
            payload = adapter.capability(refresh=True).to_dict()
        finally:
            adapter.close()
        self.assertNotIn(target.token, json.dumps(payload, ensure_ascii=False))
        self.assertNotIn(target.inject_token, json.dumps(payload, ensure_ascii=False))

    def test_transport_does_not_log_or_store_token(self) -> None:
        target = support.mock_target()
        transport = ProbeTransport(target.base_url, token=target.token)
        try:
            transport.send("retrieve", "POST", "/probe/v1/retrieve", {"query": "x", "k": 2})
            blob = json.dumps({"calls": transport.call_log, "retries": transport.retry_log,
                               "headers": transport.redacted_headers(transport._headers(
                                   "retrieve", "trace-x", None))}, ensure_ascii=False)
        finally:
            transport.close()
        self.assertNotIn(target.token, blob)


@support.requires_wiki_zh_and_models
class TestTraceAndSecrets(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.adapter = support.openkb_adapter()

    def test_trace_has_ids_and_hash_but_no_token(self) -> None:
        result = self.adapter.query("HTTP 缓存是什么", trace=True)
        trace = result.trace_info or {}
        self.assertTrue(str(trace.get("trace_id", "")).startswith("trace-"))
        self.assertEqual(len(str(trace.get("response_sha256"))), 64)
        blob = json.dumps(trace, ensure_ascii=False)
        self.assertNotIn(support.openkb_target().token, blob)
        self.assertNotIn(support.openkb_target().inject_token, blob)

    def test_trace_is_off_by_default(self) -> None:
        result = self.adapter.query("HTTP 缓存是什么")
        self.assertIsNone(result.trace_info)

    def test_inject_target_must_be_local(self) -> None:
        with self.assertRaises(PolicyRejected) as ctx:
            assert_inject_target("https://kb.example.com:443")
        self.assertEqual(ctx.exception.code, 3002)
        self.assertEqual(assert_inject_target("https://kb.example.com", allow_remote=True),
                         "kb.example.com")

    def test_inject_without_token_is_auth_error(self) -> None:
        target = support.openkb_target()
        adapter = OpenKBAdapter(target.base_url, token=target.token, inject_token="")
        try:
            adapter.capability(refresh=True)
            with self.assertRaises(AuthFailed) as ctx:
                adapter.inject([{"doc_id_hint": "x", "text": "y"}], "ut-no-token")
            self.assertEqual(ctx.exception.code, 3001)
        finally:
            adapter.close()

    def test_write_probe_is_off_by_default_in_code(self) -> None:
        from openkb import config

        defaults = config._DEFAULTS["probe"]  # noqa: SLF001 - 明确断言安全默认值
        self.assertFalse(defaults["inject"]["enabled"],
                         "代码默认必须关闭写操作；本仓 config.yaml 才是显式打开")


@support.requires_wiki_zh_and_models
class TestLogHygiene(unittest.TestCase):
    def test_probe_log_lines_carry_no_question_text(self) -> None:
        from openkb_eval.probes.conformance.targets import LogCapture

        question = "这是一道不该出现在日志里的题目原文-9f3a"
        with LogCapture("openkb.probe") as logs:
            support.openkb_adapter().query(question)
        blob = json.dumps(logs.events, ensure_ascii=False)
        self.assertNotIn(question, blob, "EC-04：禁止把题目原文写进日志")
        self.assertTrue(any(e.get("event") == "probe_request" for e in logs.events))
        self.assertTrue(all("request_id" in e for e in logs.events))


if __name__ == "__main__":
    unittest.main()
