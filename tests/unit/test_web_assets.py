"""控制台静态资源回归：函数名唯一、导航与路由一一对应、CSS 不吞 hidden。

历史问题（保留下来当护栏）：
1. `app.js` 里曾有两个顶层 `renderMetrics`，后者覆盖前者，指标变化页永远空白。
2. `.drawer { display:flex }` 会覆盖 `hidden` 属性，导致空抽屉一直盖在页面右侧，
   看起来像"内容被裁掉"——这个坑排查了很久，用静态检查挡住。
3. 视图只加导航不加容器/加载分支，点开就是空白。

这些都能靠读文件发现，不必开浏览器。
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP_JS = ROOT / "web" / "assets" / "app.js"
APP_CSS = ROOT / "web" / "assets" / "app.css"
INDEX = ROOT / "web" / "index.html"

# 只保留有真实数据支撑的视图；下线视图见 test_removed_views_do_not_come_back
VIEWS = ("overview", "adapters", "metrics", "runs", "datasets", "conformance")


class TestWebAssets(unittest.TestCase):
    def test_top_level_function_names_are_unique(self) -> None:
        text = APP_JS.read_text(encoding="utf-8")
        names = re.findall(r"^function\s+([A-Za-z_$][\w$]*)\s*\(", text, re.MULTILINE)
        duplicates = sorted({name for name in names if names.count(name) > 1})
        self.assertEqual(duplicates, [], f"app.js 顶层函数重名：{duplicates}")

    def test_every_nav_view_has_route_branch(self) -> None:
        """导航项、VIEWS 表、route 分支三者必须对齐，否则点开是空白。"""
        html = INDEX.read_text(encoding="utf-8")
        js = APP_JS.read_text(encoding="utf-8")
        for view in VIEWS:
            self.assertIn(f'data-view="{view}"', html, f"导航缺少 {view}")
            self.assertIn(f"{view}: {{", js, f"VIEWS 表缺少 {view}")
            self.assertIn(f"S.view === '{view}'", js, f"route 缺少 {view} 分支")

    def test_removed_views_do_not_come_back(self) -> None:
        """没有数据支撑的视图（检索问答/探针调试/一致性报告…）不该再出现。"""
        html = INDEX.read_text(encoding="utf-8")
        for gone in ("search", "probe", "reports", "kb", "snapshots", "evidence", "evolve"):
            self.assertNotIn(f'data-view="{gone}"', html, f"{gone} 视图已下线")

    def test_hidden_attrs_are_not_overridden_by_display(self) -> None:
        """抽屉/遮罩靠 hidden 属性隐藏；CSS 里有 display 就必须配 [hidden] 规则。

        漏掉这条的表现是"页面右侧永远有一块空白把内容挤掉"，且不影响功能，
        很容易被当成布局问题反复调 CSS。
        """
        css = APP_CSS.read_text(encoding="utf-8")
        self.assertIn(".drawer[hidden]", css, "抽屉必须显式隐藏，否则会盖住页面右侧")
        self.assertIn("display: none !important", css)

    def test_asset_version_bumped_for_cache_bust(self) -> None:
        html = INDEX.read_text(encoding="utf-8")
        js = re.search(r"app\.js\?v=(\d+\.\d+\.\d+)", html)
        css = re.search(r"app\.css\?v=(\d+\.\d+\.\d+)", html)
        self.assertIsNotNone(js, "index.html 里的 app.js 没有版本号")
        self.assertIsNotNone(css, "index.html 里的 app.css 没有版本号")
        self.assertEqual(js.group(1), css.group(1), "app.js 与 app.css 的版本号必须一致")

    def test_capability_matrix_shows_three_states(self) -> None:
        """能力矩阵必须区分"能力不足"和"引擎未实现"——这是页面存在的理由。"""
        js = APP_JS.read_text(encoding="utf-8")
        for state in ("ready", "unimplemented", "unreachable", "deferred"):
            self.assertIn(f"{state}: [", js, f"缺 {state} 状态定义")
        self.assertIn("/capability", js)

    def test_probe_panel_disables_what_mode_forbids(self) -> None:
        """探针面板按能力清单禁用，而不是等用户点了再报错。"""
        js = APP_JS.read_text(encoding="utf-8")
        self.assertIn("allowed.has(p)", js, "必须按允许的探针集合启用按钮")
        self.assertIn("当前模式不允许", js)
        self.assertIn("未声明该探针", js)


if __name__ == "__main__":
    unittest.main()
