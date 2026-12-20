"""通用黑盒适配器：采样参数钉死（温度/种子）与相关配置校验。

对应答疑汇编 Q6 决策①：黑盒必须能把 temperature/seed 钉死才谈得上可复现。
"""
from __future__ import annotations

import unittest

from fastapi import FastAPI, Request

from openkb_eval.adapters.generic_http import HTTPJSONAdapter
from openkb_eval.core.errors import InvalidArgument
from openkb_eval.testing.mocks.harness import ServerThread


def _stub_app(seen: list[dict]) -> FastAPI:
    app = FastAPI(title="sampling stub")

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> dict:
        seen.append(await request.json())
        return {
            "id": "chatcmpl-stub",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "答案"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        }

    return app


class TestSamplingPinning(unittest.TestCase):
    def setUp(self) -> None:
        self.seen: list[dict] = []
        self.server = ServerThread(_stub_app(self.seen))
        self.base_url = self.server.start()
        self._adapters: list[HTTPJSONAdapter] = []

    def tearDown(self) -> None:
        for adapter in self._adapters:
            adapter.close()
        self.server.stop()

    def _config(self, *, endpoint_extra: dict | None = None, sampling: dict | None = None,
                body: dict | None = None) -> dict:
        endpoint = {
            "method": "POST",
            "path": "/v1/chat/completions",
            "body": body or {"model": "m", "messages": [{"role": "user", "content": "{question}"}]},
        }
        endpoint.update(endpoint_extra or {})
        config = {
            "name": "sampling_probe",
            "probes": ["query"],
            "base_url": self.base_url,
            "endpoints": {"query": endpoint},
            "response": {"answer_paths": ["choices[0].message.content"]},
            "retry": {"max_retries": 0},
        }
        if sampling is not None:
            config["sampling"] = sampling
        return config

    def _adapter(self, **kw) -> HTTPJSONAdapter:
        adapter = HTTPJSONAdapter(self._config(**kw))
        self._adapters.append(adapter)
        return adapter

    # ------------------------------------------------------------ 行为
    def test_no_pinning_without_endpoint_opt_in(self) -> None:
        self._adapter().query("问题")
        self.assertNotIn("temperature", self.seen[-1])
        self.assertNotIn("seed", self.seen[-1])

    def test_endpoint_opt_in_pins_temperature_and_seed(self) -> None:
        self._adapter(endpoint_extra={"sampling": True}).query("问题")
        self.assertEqual(self.seen[-1]["temperature"], 0.0)
        self.assertEqual(self.seen[-1]["seed"], 42)

    def test_endpoint_can_override_adapter_defaults(self) -> None:
        self._adapter(sampling={"temperature": 0.0, "seed": 42},
                      endpoint_extra={"sampling": {"temperature": 0.7}}).query("问题")
        self.assertEqual(self.seen[-1]["temperature"], 0.7)
        self.assertEqual(self.seen[-1]["seed"], 42, "未覆盖的采样参数仍用适配器默认值")

    def test_placeholders_are_available_without_flag(self) -> None:
        body = {"model": "m", "messages": [{"role": "user", "content": "{question}"}],
                "temperature": "{temperature}", "seed": "{seed}"}
        self._adapter(body=body).query("问题")
        self.assertEqual(self.seen[-1]["temperature"], 0.0)
        self.assertEqual(self.seen[-1]["seed"], 42)

    def test_unknown_sampling_key_is_rejected(self) -> None:
        with self.assertRaises(InvalidArgument) as ctx:
            HTTPJSONAdapter(self._config(sampling={"temprature": 0.2}))
        self.assertEqual(ctx.exception.code, 1002)

    def test_non_numeric_sampling_value_is_rejected(self) -> None:
        with self.assertRaises(InvalidArgument):
            HTTPJSONAdapter(self._config(sampling={"temperature": "hot"}))

    # ------------------------------------------------------------ 声明
    def test_capability_declares_sampling_and_refusal_strategy(self) -> None:
        manifest = self._adapter().capability()
        self.assertEqual(manifest.extra["sampling"], {"temperature": 0.0, "seed": 42})
        self.assertEqual(manifest.fields["refusal"], "inferred")
        strategy = manifest.extra["refusal_strategy"]
        self.assertTrue(strategy["empty_answer"])
        self.assertTrue(strategy["marker_fallback"])

    def test_describe_exposes_sampling(self) -> None:
        described = self._adapter(endpoint_extra={"sampling": True}).describe()
        self.assertEqual(described["sampling"]["seed"], 42)
        self.assertEqual(described["capability"]["extra"]["sampling_endpoints"], ["query"])


if __name__ == "__main__":
    unittest.main()
