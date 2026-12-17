"""控制台静态资源回归：函数名唯一、指标变化与 RUN 视图使用不同渲染函数。

历史问题：`app.js` 里有两个顶层 `function renderMetrics(...)`，后者（RUN 详情）
覆盖前者（指标变化），导致指标变化页一直停在“读取指标变化…”。这里用静态检查
挡住同类重名，避免只能靠手工点页面才发现。
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP_JS = ROOT / "web" / "assets" / "app.js"
INDEX = ROOT / "web" / "index.html"


class TestWebAssets(unittest.TestCase):
    def test_top_level_function_names_are_unique(self) -> None:
        text = APP_JS.read_text(encoding="utf-8")
        names = re.findall(r"^function\s+([A-Za-z_$][\w$]*)\s*\(", text, re.MULTILINE)
        duplicates = sorted({name for name in names if names.count(name) > 1})
        self.assertEqual(duplicates, [], f"app.js 顶层函数重名：{duplicates}")

    def test_metrics_change_and_run_detail_use_distinct_renderers(self) -> None:
        text = APP_JS.read_text(encoding="utf-8")
        self.assertIn("function renderMetrics(data)", text)
        self.assertIn("function renderRunMetrics()", text)
        self.assertIn("renderMetrics(data);", text)
        self.assertNotIn("\nfunction renderMetrics()", text)

    def test_asset_version_bumped_for_cache_bust(self) -> None:
        html = INDEX.read_text(encoding="utf-8")
        # 版本号必须与 index.html 里实际引用的那一个一致；改 JS/CSS 就顺手升它，
        # 否则浏览器拿缓存里的旧文件，页面看起来"改了没生效"。
        self.assertIn("app.js?v=0.2.8", html)
        self.assertIn("app.css?v=0.2.8", html)

    def test_agent_views_wired(self) -> None:
        """快照趋势 / 根因证据 / 提案案例三个页签必须同时有导航、容器和加载函数。

        只改 HTML 不加 loadView 分支，页签点开就是空白；只加 JS 没有容器则报错。
        """
        html = INDEX.read_text(encoding="utf-8")
        text = APP_JS.read_text(encoding="utf-8")
        for view in ("snapshots", "evidence", "evolve", "algorithms"):
            self.assertIn(f'data-view="{view}"', html)
            self.assertIn(f'id="view-{view}"', html)
            self.assertIn(f"if (view === '{view}') return load", text)
        self.assertIn("loadSnapshots", text)
        self.assertIn("loadEvidence", text)
        self.assertIn("loadEvolve", text)
        self.assertIn("/agent/v1/", text)
        self.assertIn("loadAlgorithms", text)
        self.assertIn("/ui/api/algorithms", text)
        self.assertIn("inspect.getsource", INDEX.read_text(encoding="utf-8"))

    def test_run_metrics_renders_sub_components(self) -> None:
        """一个编号下的多项拆解必须在页面上能展开，否则 38 项只剩 23 行可见。"""
        text = APP_JS.read_text(encoding="utf-8")
        self.assertIn("m.components", text)
        self.assertIn("component_count", text)
        self.assertIn("metric-toggle", text)
        self.assertIn("metric-sub", text)


if __name__ == "__main__":
    unittest.main()
