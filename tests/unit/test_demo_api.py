"""演示页接口的离线回归。

这些用例不连真实知识库：探针调用走假适配器，适配器读写文件走临时目录。
目标是锁住页面依赖的几件事：
  * /demo/probes 与 /demo/adapter 能正常发出；
  * capability / query / retrieve / audit / inject→rollback 的返回字段可被页面消费；
  * 添加适配器先解析/校验 YAML，测试与保存接口会覆盖 name；
  * 注入流程一定 rollback，cleanup_token 不出现在页面上；
  * 保存适配器会写 adapter.yaml 并登记到注册表，目录已存在且未勾选覆盖时拒绝。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from openkb_eval import demo_api
from openkb_eval.adapters import sdk

ROOT = Path(__file__).resolve().parents[2]
DEMO_YAML = (ROOT / "adapters" / "demo-kb" / "adapter.yaml").read_text(encoding="utf-8")


class _FakeManifest:
    probes = ["query", "retrieve", "audit", "inject", "rollback"]
    modes = ["whitebox"]
    scopes = ["corpus_stats", "embedding_version"]
    fields = {"citations": True}

    def metrics(self):
        return ["M1-01"], {"M1-13": "缺 acl_label"}


class _FakeLayer:
    def __init__(self) -> None:
        self.rollback_calls = 0
        self.cleaned = False

    def manifest(self):
        return _FakeManifest()

    def query(self, question, *, trace=False):
        return SimpleNamespace(
            answer="答案文本", answer_len=4, refusal=False,
            citations=[SimpleNamespace(doc_id="d1", span="s1", score=0.9)],
            trace_info={"trace_id": "trace-demo"},
            raw={"contexts": [{"doc_id": "d1"}]},
        )

    def retrieve(self, question, *, k=5):
        doc = "d1" if self.cleaned else "a1"
        return SimpleNamespace(
            chunks=[SimpleNamespace(doc_id=doc, chunk_id="c1", score=0.8, text="片段")],
            latency_ms=3,
        )

    def audit(self, scopes):
        return {
            "corpus_stats": {"n_docs": 7, "n_chunks": 12},
            "embedding_version": {"model_name": "m", "dim": 768,
                                  "version_fingerprint": "abc"},
            "changelog": [],
        }

    def inject(self, docs, label, *, auth_token=None):
        return SimpleNamespace(accepted_ids=["a1"], rejected=[], cleanup_token="inj-secret-token")

    def rollback(self, token):
        self.rollback_calls += 1
        self.cleaned = True
        return SimpleNamespace(residual=0, cleaned_ids=["a1"], duration_ms=4)


class _FakeAdapter:
    def __init__(self) -> None:
        self.probe_layer = _FakeLayer()
        self.inject_token = "token-value"
        self.name = "fake_adapter"
        self.closed = False

    def close(self) -> None:
        self.closed = True


class TestDemoProbeRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.app = FastAPI()
        self.app.include_router(demo_api.router)
        self.client = TestClient(self.app)
        self.adapter = _FakeAdapter()

    def test_capability_describes_manifest(self) -> None:
        with mock.patch.object(demo_api, "_adapter_cfg", return_value=(Path("x"), {})), \
                mock.patch.object(demo_api, "_make_adapter", return_value=self.adapter):
            res = self.client.post("/ui/api/demo/probes/run",
                                   json={"slug": "fake", "probe": "capability"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["probes"], _FakeManifest.probes)
        self.assertIn("能力矩阵按权威 2 个 metric code 计算", data["catalog"])
        self.assertTrue(self.adapter.closed)

    def test_query_retrieve_audit_return_page_fields(self) -> None:
        with mock.patch.object(demo_api, "_adapter_cfg", return_value=(Path("x"), {})), \
                mock.patch.object(demo_api, "_make_adapter", return_value=self.adapter):
            query = self.client.post("/ui/api/demo/probes/run",
                                     json={"slug": "fake", "probe": "query"}).json()
            retrieve = self.client.post("/ui/api/demo/probes/run",
                                        json={"slug": "fake", "probe": "retrieve"}).json()
            audit = self.client.post("/ui/api/demo/probes/run",
                                     json={"slug": "fake", "probe": "audit"}).json()
        self.assertEqual(query["result"]["trace_id"], "trace-demo")
        self.assertEqual(query["result"]["citations_count"], 1)
        self.assertEqual(retrieve["result"]["chunks"][0]["doc_id"], "a1")
        self.assertEqual(audit["result"]["corpus_stats"]["n_docs"], 7)
        self.assertIn("embedding_version", audit["result"]["available"])

    def test_inject_cycle_rolls_back_and_masks_token(self) -> None:
        with mock.patch.object(demo_api, "_adapter_cfg", return_value=(Path("x"), {})), \
                mock.patch.object(demo_api, "_make_adapter", return_value=self.adapter):
            res = self.client.post("/ui/api/demo/probes/run",
                                   json={"slug": "fake", "probe": "inject_cycle"})
        data = res.json()
        self.assertTrue(data["ok"])
        self.assertEqual(self.adapter.probe_layer.rollback_calls, 1)
        self.assertNotIn("inj-secret-token", res.text)
        steps = {s["step"]: s for s in data["steps"]}
        self.assertEqual(steps["inject"]["cleanup_token"], "inj-se…")
        self.assertEqual(steps["rollback"]["residual"], 0)
        self.assertEqual(steps["retrieve_after_rollback"]["visible_count"], 0)

    def test_unknown_probe_is_reported_not_raised(self) -> None:
        with mock.patch.object(demo_api, "_adapter_cfg", return_value=(Path("x"), {})), \
                mock.patch.object(demo_api, "_make_adapter", return_value=self.adapter):
            res = self.client.post("/ui/api/demo/probes/run",
                                   json={"slug": "fake", "probe": "bogus"})
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["ok"])
        self.assertIn("未知探针类型", res.json()["error"])


class TestDemoAdapterRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.app = FastAPI()
        self.app.include_router(demo_api.router)
        self.client = TestClient(self.app)

    def test_pages_are_served(self) -> None:
        probes = self.client.get("/demo/probes")
        adapter = self.client.get("/demo/adapter")
        self.assertEqual(probes.status_code, 200)
        self.assertIn("四类探针及其功能", probes.text)
        self.assertEqual(adapter.status_code, 200)
        self.assertIn("新增适配器", adapter.text)

    def test_examples_include_demo_template(self) -> None:
        data = self.client.get("/ui/api/demo/adapter/examples").json()
        self.assertTrue(any(item["key"] == "demo-kb" for item in data["items"]))
        self.assertTrue(any(item["key"].startswith("template:") for item in data["items"]))

    def test_test_endpoint_overrides_name_and_question(self) -> None:
        captured = {}

        def fake_test(cfg, question):
            captured["cfg"] = cfg
            captured["question"] = question
            return {"ok": True, "name": cfg["name"], "probes": ["query", "retrieve"],
                    "errors": {}}

        with mock.patch.object(demo_api, "_test_adapter", side_effect=fake_test):
            res = self.client.post("/ui/api/demo/adapter/test", json={
                "name": "renamed_adapter", "yaml_text": DEMO_YAML, "question": "测试问题",
            })
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["ok"])
        self.assertEqual(captured["cfg"]["name"], "renamed_adapter")
        self.assertEqual(captured["question"], "测试问题")

    def test_invalid_yaml_returns_400(self) -> None:
        res = self.client.post("/ui/api/demo/adapter/test",
                               json={"yaml_text": "name: [unclosed"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("YAML", res.json()["error"])

    def test_missing_endpoint_is_rejected(self) -> None:
        bad = "name: x\nbase_url: http://127.0.0.1:1\nmodes: [blackbox]\nprobes: [retrieve]\nendpoints: {}\n"
        res = self.client.post("/ui/api/demo/adapter/test", json={"yaml_text": bad})
        self.assertEqual(res.status_code, 400)
        self.assertIn("endpoints", res.json()["error"])

    def test_save_writes_file_registers_and_rejects_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            adapters = Path(td) / "adapters"
            registry = Path(td) / "adapters.json"
            with mock.patch.object(demo_api, "ADAPTERS", adapters), \
                    mock.patch.object(sdk, "REGISTRY_PATH", registry):
                body = {"slug": "demo-test", "name": "demo_test", "yaml_text": DEMO_YAML}
                first = self.client.post("/ui/api/demo/adapter/save", json=body)
                self.assertEqual(first.status_code, 200, first.text)
                self.assertTrue(first.json()["registered"])
                cfg_path = adapters / "demo-test" / "adapter.yaml"
                self.assertTrue(cfg_path.is_file())
                self.assertIn("name: demo_test", cfg_path.read_text(encoding="utf-8"))
                self.assertIn("demo_test", registry.read_text(encoding="utf-8"))

                second = self.client.post("/ui/api/demo/adapter/save", json=body)
                self.assertEqual(second.status_code, 409)
                third = self.client.post("/ui/api/demo/adapter/save",
                                         json={**body, "overwrite": True})
                self.assertEqual(third.status_code, 200, third.text)


if __name__ == "__main__":
    unittest.main()
