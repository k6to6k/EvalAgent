"""控制台（/ui）的接口与页面回归。

只验证"页面能拿到真实数据"这条链路，不重跑评测：
  - 页面与静态资源能从 FastAPI 正常发出，路径穿越被拒
  - /ui/api/* 读的是 eval/ 下的真实归档，字段够前端渲染
  - 知识库分页直接读 jsonl，未知库 404
  - 探针代理经过真实 /probe/v1（含鉴权/版本校验），浏览器不需要令牌
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

# 必须在 import openkb 之前：dashboard 的 WEB_DIR 是模块级常量，import 时就定死了。
# 控制台前端属于评测框架（本仓 web/），被测系统的包在 D:/openkb-facade。
os.environ.setdefault("OPENKB_WEB_DIR", str(Path(__file__).resolve().parents[2] / "web"))
os.environ.setdefault("OPENKB_CHANGELOG_DIR", tempfile.mkdtemp(prefix="openkb-dash-changelog-"))

from openkb import dashboard as dashboard_module  # noqa: E402
from openkb.service import app  # noqa: E402

from tests import support  # noqa: E402


class TestConsolePage(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)

    def test_page_served(self) -> None:
        """控制台外壳：只保留有真实数据支撑的六个视图 + 抽屉容器。"""
        res = self.client.get("/ui")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/html", res.headers["content-type"])
        html = res.text
        self.assertIn("OpenKB 评测控制台", html)
        self.assertIn("/ui/assets/app.js", html)
        self.assertIn("/ui/assets/app.css", html)
        for view in ("overview", "adapters", "metrics", "runs", "datasets", "conformance"):
            self.assertIn(f'data-view="{view}"', html)
        # 抽屉与遮罩是能力矩阵/探针面板的容器，缺了它们点开就是空
        self.assertIn('id="drawer"', html)
        self.assertIn('id="mask"', html)
        # 视图内容由 JS 渲染，HTML 里不该再堆静态容器
        self.assertNotIn('id="view-search"', html, "已下线的视图容器不该回潮")

    def test_assets_served_with_charset(self) -> None:
        css = self.client.get("/ui/assets/app.css")
        js = self.client.get("/ui/assets/app.js")
        self.assertEqual(css.status_code, 200)
        self.assertIn("text/css", css.headers["content-type"])
        self.assertIn("charset=utf-8", css.headers["content-type"])
        self.assertEqual(js.status_code, 200)
        self.assertIn("javascript", js.headers["content-type"])
        self.assertIn("hashchange", js.text, "侧边栏切视图靠 hashchange，缺了就得手动刷新")
        self.assertIn("/capability", js.text, "指标矩阵要读适配器能力清单")
        self.assertIn("stateBadge", js.text, "指标三态（可出数/引擎未实现/能力不足）要能渲染")

    def test_assets_path_traversal_rejected(self) -> None:
        for bad in ("..%2f..%2fconfig.yaml", "%2e%2e%2fconfig.yaml", "nope.js"):
            with self.subTest(bad=bad):
                self.assertEqual(self.client.get(f"/ui/assets/{bad}").status_code, 404)


class TestConsoleData(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)

    @support.requires_kbs
    def test_overview_shape(self) -> None:
        res = self.client.get("/ui/api/overview")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("cache-control"), "no-store")
        data = res.json()
        for key in ("service", "probe", "kbs", "changelog", "conformance", "runs",
                    "blackbox", "results"):
            self.assertIn(key, data)
        self.assertTrue(data["changelog"]["persistent"])
        self.assertGreaterEqual(data["changelog"]["retention_days"], 365)
        self.assertIn("version", data["service"])
        names = {k["name"] for k in data["kbs"]}
        self.assertIn("wiki_zh", names)
        self.assertIn("demo_kb", names)
        wiki = next(k for k in data["kbs"] if k["name"] == "wiki_zh")
        self.assertEqual(wiki["n_docs"], 8907)
        self.assertEqual(wiki["n_chunks"], 100020)
        self.assertTrue(wiki["vectors_ready"])
        self.assertNotIn("token", data["probe"])  # 只暴露"是否要令牌"，不泄令牌
        self.assertTrue(data["probe"]["token_required"])

    def test_conformance_list_and_detail(self) -> None:
        items = self.client.get("/ui/api/conformance").json()["items"]
        self.assertIsInstance(items, list)
        if not items:
            self.skipTest("eval/conformance 下没有归档")
        latest = items[0]
        for key in ("file", "generated_at", "case_count", "targets"):
            self.assertIn(key, latest)
        self.assertEqual(latest["case_count"], 15)
        self.assertGreaterEqual(latest["extended_case_count"], 10)
        target = latest["targets"][0]
        for key in ("name", "kind", "l1", "l2", "counts", "conformant"):
            self.assertIn(key, target)

        detail = self.client.get(f"/ui/api/conformance/{latest['file']}")
        self.assertEqual(detail.status_code, 200)
        doc = detail.json()
        self.assertEqual(doc["case_count"], 15)
        self.assertEqual(len(doc["targets"]), len(latest["targets"]))
        first = doc["targets"][0]
        self.assertIn("cases", first)
        # 用例条数由当次归档内容决定（可能因中断少跑几条），只校验它不超过总数
        self.assertLessEqual(len(first["cases"]),
                             latest["case_count"] + latest["extended_case_count"])
        self.assertIn("status", first["cases"][0])
        self.assertIn("evidence", first["cases"][0])

    def test_conformance_unknown_404(self) -> None:
        for bad in ("nope.json", "..%2f..%2fconfig.yaml"):
            with self.subTest(bad=bad):
                self.assertEqual(self.client.get(f"/ui/api/conformance/{bad}").status_code, 404)

    def test_runs_list_and_detail(self) -> None:
        items = self.client.get("/ui/api/runs").json()["items"]
        if not items:
            self.skipTest("eval/runs 下没有 RUN")
        latest = items[0]
        for key in ("run_id", "created_at", "kb", "n_metrics", "lights"):
            self.assertIn(key, latest)
        detail = self.client.get(f"/ui/api/runs/{latest['run_id']}")
        self.assertEqual(detail.status_code, 200)
        doc = detail.json()
        self.assertEqual(doc["run_id"], latest["run_id"])
        self.assertIsInstance(doc["metrics"], list)
        self.assertEqual(len(doc["metrics"]), latest["n_metrics"])
        self.assertIn("light", doc["metrics"][0])
        self.assertIn("na_reason", doc["metrics"][0])

    def test_datasets_list_and_cases(self) -> None:
        """数据集页：卷清单要和实际题数对得上，抽样分页不能越界。"""
        data = self.client.get("/ui/api/datasets").json()
        items = data["items"]
        if not items:
            self.skipTest("eval/datasets 下没有题卷")
        self.assertEqual(data["total_cases"], sum(i["n_cases"] for i in items))
        first = items[0]
        for key in ("name", "n_cases", "mids", "in_latest_run", "sha_matches_latest"):
            self.assertIn(key, first)
        # 卷内题数必须与抽样接口的 total 一致，否则页面上两个数字会打架
        one = self.client.get(
            f"/ui/api/datasets/{first['name']}/cases?offset=0&limit=3").json()
        self.assertEqual(one["total"], first["n_cases"])
        self.assertLessEqual(len(one["cases"]), 3)
        if one["cases"]:
            self.assertIn("question", one["cases"][0])
            self.assertIn("case_id", one["cases"][0])
        for bad in ("nope", "..%2f..%2fconfig.yaml"):
            with self.subTest(bad=bad):
                self.assertEqual(
                    self.client.get(f"/ui/api/datasets/{bad}/cases").status_code, 404)

    def test_adapters_list(self) -> None:
        """适配器页：配置字段要能直接渲染；conformance 有归档时状态必须可查。"""
        data = self.client.get("/ui/api/adapters").json()
        for item in data["items"]:
            for key in ("name", "modes", "probes", "endpoints", "fields"):
                self.assertIn(key, item)
            if item["conformance"]:
                for key in ("conformant", "counts", "matched_by"):
                    self.assertIn(key, item["conformance"])
                self.assertIn("PASS", item["conformance"]["counts"])

    def test_blackbox_and_results_lists(self) -> None:
        bb = self.client.get("/ui/api/blackbox").json()["items"]
        for item in bb:
            self.assertIn("checks", item)
            self.assertIn("target", item)
        results = self.client.get("/ui/api/results").json()["items"]
        for item in results:
            self.assertIn("summary", item)
            self.assertIn("hit_at_k", item["summary"])

    @support.requires_kbs
    def test_kb_pagination(self) -> None:
        res = self.client.get("/ui/api/kb/demo_kb/chunks?limit=2")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["total"], 3)
        self.assertEqual(len(data["chunks"]), 2)
        for key in ("chunk_id", "doc_id", "text"):
            self.assertIn(key, data["chunks"][0])

        second = self.client.get("/ui/api/kb/demo_kb/chunks?offset=2&limit=2").json()
        self.assertEqual(len(second["chunks"]), 1)
        self.assertNotEqual(second["chunks"][0]["chunk_id"], data["chunks"][0]["chunk_id"])

        qa = self.client.get("/ui/api/kb/wiki_zh/qa?limit=2").json()
        self.assertEqual(qa["total"], 192)
        self.assertEqual(len(qa["qa"]), 2)
        self.assertIn("gold_chunk_ids", qa["qa"][0])

    def test_unknown_kb_404(self) -> None:
        self.assertEqual(self.client.get("/ui/api/kb/nope/chunks").status_code, 404)
        self.assertEqual(self.client.get("/ui/api/kb/nope/qa").status_code, 404)


class TestChangelogAndSloApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)

    @support.requires_demo_kb
    def test_changelog_endpoint_lists_events(self) -> None:
        from openkb import changelog

        changelog.reset_day_counters()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"OPENKB_CHANGELOG_DIR": tmp}):
                changelog.append("demo_kb", "inject", doc_id="d1", label="L", ephemeral=True)
                changelog.append("demo_kb", "build", detail="重建")
                res = self.client.get("/ui/api/changelog?kb=demo_kb&page=1&page_size=10")
                self.assertEqual(res.status_code, 200)
                data = res.json()
                self.assertEqual(data["pagination"]["total"], 2)
                self.assertEqual([e["op"] for e in data["events"]], ["build", "inject"])
                self.assertTrue(data["persistent"])
                self.assertEqual(data["available_ops"], list(changelog.EVENT_CLASSES))

                filtered = self.client.get("/ui/api/changelog?kb=demo_kb&op=build").json()
                self.assertEqual([e["op"] for e in filtered["events"]], ["build"])

    @support.requires_demo_kb
    def test_changelog_rejects_bad_params(self) -> None:
        self.assertEqual(self.client.get("/ui/api/changelog?kb=nope").status_code, 404)
        self.assertEqual(self.client.get("/ui/api/changelog?kb=demo_kb&op=magic").status_code, 400)
        self.assertEqual(self.client.get("/ui/api/changelog?kb=demo_kb&since=昨天").status_code, 400)

    def test_metrics_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            metrics_dir = Path(tmp) / "metrics"
            metrics_dir.mkdir(parents=True)
            with mock.patch.object(dashboard_module, "eval_dir", lambda: Path(tmp)):
                empty = self.client.get("/ui/api/metrics?kb=wiki_zh").json()
                self.assertFalse(empty["available"])
                self.assertIn("bench run", empty["reason"])

                record = {
                    "event_id": "MCH-20261120-0001", "at": "2026-11-20T18:08:57+08:00",
                    "kb": "wiki_zh", "delta": {"recall@10": -0.01}, "changed": True,
                    "benchmark": {"name": "pub-zh-wiki-v1", "version": "1.0.0"},
                    "system": {"adapter": "openkb"}, "run": {"status": "ok"},
                    "before": {"metrics": {"recall@10": {"value": 0.98, "n": 192}}},
                    "after": {"metrics": {"recall@10": {"value": 0.97, "n": 192}}},
                    "writes": [{"event_id": "CHG-20261120-0002", "op": "build"}],
                    "n_writes": 1, "n_persistent_writes": 1,
                }
                (metrics_dir / "wiki_zh.jsonl").write_text(
                    json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
                data = self.client.get("/ui/api/metrics?kb=wiki_zh").json()
                self.assertTrue(data["available"])
                self.assertEqual(len(data["items"]), 1)
                self.assertEqual(data["items"][0]["delta"], {"recall@10": -0.01})
                self.assertIn("wiki_zh", data["kbs"])
                self.assertEqual(self.client.get("/ui/api/metrics?since=昨天").status_code, 400)

    def test_slo_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bench = Path(tmp) / "benchmarks"
            bench.mkdir(parents=True)
            with mock.patch.object(dashboard_module, "eval_dir", lambda: Path(tmp)):
                empty = self.client.get("/ui/api/slo").json()
                self.assertFalse(empty["available"])

                (bench / "slo_baseline.json").write_text(json.dumps(
                    {"results": {"whitebox-openkb": {"retrieve": {"p95_ms": 40.0}}}}),
                    encoding="utf-8")
                (bench / "adapters_20261112T000000Z.json").write_text(json.dumps(
                    {"ts": "20261112T000000Z",
                     "results": {"whitebox-openkb": {"retrieve": {"p95_ms": 42.0}}}}),
                    encoding="utf-8")
                data = self.client.get("/ui/api/slo").json()
                self.assertTrue(data["available"])
                self.assertTrue(data["ok"], data)
                self.assertEqual(data["checks"][0]["p95_ms"], 42.0)

                (bench / "adapters_20261112T000001Z.json").write_text(json.dumps(
                    {"ts": "20261112T000001Z",
                     "results": {"whitebox-openkb": {"retrieve": {"p95_ms": 80.0}}}}),
                    encoding="utf-8")
                failed = self.client.get("/ui/api/slo").json()
                self.assertFalse(failed["ok"])
                self.assertGreaterEqual(failed["failed"], 1)


class TestProbeProxy(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)

    @support.requires_demo_kb
    def test_capability_proxy_injects_token(self) -> None:
        # 默认 wiki_zh 太大；显式带 X-OpenKB-KB: demo_kb 验证头被透传
        res = self.client.get("/ui/api/probe/capability",
                              headers={"X-OpenKB-KB": "demo_kb"})
        self.assertEqual(res.status_code, 200)
        env = res.json()
        self.assertTrue(env["ok"])
        self.assertEqual(env["data"]["default_kb"], "demo_kb")
        self.assertIn("query", env["data"]["probes"])
        self.assertIn("query", env["data"]["probe_version_manifest"]["probes"])
        self.assertIn("audit_scopes_detail", env["data"])
        dumped = json.dumps(env, ensure_ascii=False)
        self.assertNotIn("openkb-" + "test-token", dumped)
        self.assertNotIn("openkb-" + "inject-token", dumped)

    def test_proxy_passes_version_header(self) -> None:
        res = self.client.post("/ui/api/probe/query",
                               json={"question": "x"},
                               headers={"X-Probe-Version": "2.0.0"})
        env = res.json()
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], 1003)
        self.assertEqual(env["error"]["detail"]["probe_name"], "query")

    def test_proxy_validation_error_is_envelope(self) -> None:
        res = self.client.post("/ui/api/probe/retrieve",
                               json={"query": "x", "k": 0},
                               headers={"X-OpenKB-KB": "demo_kb"})
        self.assertEqual(res.status_code, 200)  # 业务错误也是 HTTP 200
        env = res.json()
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], 1002)
        self.assertFalse(env["error"]["retryable"])
        self.assertEqual(env["error"]["detail"]["probe_name"], "retrieve")

    def test_unknown_probe_404(self) -> None:
        self.assertEqual(self.client.post("/ui/api/probe/nope", json={}).status_code, 404)


class TestAlgorithmsEndpoint(unittest.TestCase):
    """/ui/api/algorithms 必须给每个编号都带出真实计算源码。

    回归两件事：
    1. 跨编号共用函数（M1-01..M1-04 都用 compute_recall）时，
       每个编号都必须有自己的组件——去重只在编号内做；
    2. 同编号多语义（M1-06 的 8 项）必须归并到一份源码，语义名列全。
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)

    def test_every_mid_has_source(self) -> None:
        d = self.client.get("/ui/api/algorithms").json()
        self.assertTrue(d["metrics"])
        by_mid = {m["mid"]: m for m in d["metrics"]}
        for mid in ("M1-01", "M1-02", "M1-05", "M1-06", "M1-09", "P-01"):
            comps = by_mid[mid]["components"]
            self.assertTrue(comps, f"{mid} 没有计算入口（掉进未映射兜底）")
            for c in comps:
                self.assertTrue(c.get("source"), f"{mid} 的 {c.get('entrypoint')} 缺源码")
                self.assertNotIn("error", c)

    def test_shared_function_merged_within_mid(self) -> None:
        d = self.client.get("/ui/api/algorithms").json()
        by_mid = {m["mid"]: m for m in d["metrics"]}
        m6 = by_mid["M1-06"]["components"]
        self.assertEqual(len(m6), 1, "M1-06 的 8 个语义应归并为一份源码")
        names = [m6[0]["semantic"]] + (m6[0].get("semantics") or [])
        self.assertEqual(len(names), 8, f"语义名缺失：{names}")

    def test_bench_channel_has_formulas(self) -> None:
        d = self.client.get("/ui/api/algorithms").json()
        names = [f["name"] for f in d["bench"]["functions"]]
        self.assertIn("recall_at_k", names)
        self.assertIn("bootstrap_ci", names)
        for f in d["bench"]["functions"]:
            self.assertTrue(f["source"])


if __name__ == "__main__":
    unittest.main()
