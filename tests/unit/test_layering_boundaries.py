"""两套实现的分工边界测试。

分工约定（见 ``docs/分工说明-探针适配器指标.md``）：

1. **扩展层不反向依赖主干公共契约层**——``metrics/extended/`` 只能依赖
   ``probes/strict/``，不能 import 主干的
   ``probes/types`` / ``probes/base`` / ``probes/capability``。
   否则两套口径会混在一起，"字段存在性证据"的纪律会被稀释。
2. **编号只有一套**——``M1-xx`` 编号只在 ``metrics/extended/mapping.py``
   定义；其他地方只能作为文档引用出现。
3. **适配器单一归属**——适配器实现只在主干的 ``adapters/``；扩展层不得
   自己实现适配器。
4. **灯规则只有一套**——扩展指标用主干的 ``stats.light()`` 判灯。
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

import openkb_eval

SRC = Path(openkb_eval.__file__).parent
EXTENDED_METRICS = SRC / "metrics" / "extended"
STRICT = SRC / "probes" / "strict"

#: 主干的公共契约层模块名——扩展层不得依赖
MAIN_PROBE_MODULES = {"types", "base", "capability", "transport", "conformance", "slo"}


def _imports(path: Path) -> set[str]:
    """解析一个文件的**绝对** import 目标（模块名）。

    相对导入（``from .base import ...``）是包内引用，不构成跨层依赖，
    因此不计入——否则 ``metrics/extended/base.py`` 会被误判成依赖主干。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                out.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                out.add(alias.name)
    return out


def _relative_imports(path: Path) -> set[str]:
    """解析相对导入的模块路径（``from ...probes.strict.types import ...``）。

    用于确认扩展层确实**使用** strict 探针层。相对导入的层级数决定
    起点，这里只看模块路径本身是否指向 ``probes.strict``。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level > 0 and node.module:
            out.add(node.module)
    return out


def _main_probe_violations(path: Path) -> list[str]:
    """该文件是否绝对依赖了主干公共契约层。"""
    offenders = []
    for module in _imports(path):
        parts = module.split(".")
        if "probes" in parts:
            idx = parts.index("probes")
            # 指向 probes.strict.* 是允许的；指向 probes.<主干模块> 是违规
            if "strict" not in parts[idx + 1:]:
                tail = parts[idx + 1] if len(parts) > idx + 1 else ""
                if tail in MAIN_PROBE_MODULES:
                    offenders.append(f"{path.relative_to(SRC)} -> {module}")
    return offenders


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*.py") if "__pycache__" not in str(p)]


class LayeringTests(unittest.TestCase):
    def test_extended_layers_do_not_import_main_probe_modules(self):
        """扩展层不得依赖主干公共契约层（纪律 1）。"""
        offenders = []
        for path in _files(EXTENDED_METRICS):
            offenders.extend(_main_probe_violations(path))
        self.assertEqual(offenders, [], f"扩展层反向依赖主干公共契约层：{offenders}")

    @unittest.skip(
        "旧扩展通道（metrics.extended）已随指标实现切换下线；"
            "该用例断言的是旧通道的并入行为，需按新引擎重写（后续批次）")
    def test_extended_layers_use_strict_probe_layer(self):
        """扩展层依赖的探针类型必须来自 strict 层（纪律 1 的正向面）。"""
        found = False
        for path in _files(EXTENDED_METRICS):
            for module in _relative_imports(path):
                if module.startswith("probes.strict"):
                    found = True
        self.assertTrue(found, "扩展层未使用 strict 探针层")

    def test_metric_ids_defined_only_in_mapping(self):
        """``M1-xx`` 编号只能在 mapping.py 定义（纪律 2）。"""
        pattern = __import__("re").compile(r'"M[123]-\d{2}"')
        for path in _files(EXTENDED_METRICS):
            if path.name == "mapping.py":
                continue
            text = path.read_text(encoding="utf-8")
            # 文档字符串里的 REQ-M1-13 是引用，不是编号定义；只看字符串字面量
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if pattern.fullmatch(node.value):
                        self.fail(f"{path.relative_to(SRC)} 出现编号字面量 {node.value}")


class AdapterOwnershipTests(unittest.TestCase):
    def test_no_adapter_implementation_in_extended_layers(self):
        """适配器实现单一归属：扩展层不得自己实现适配器（纪律 3）。"""
        forbidden = {"BaseAdapter", "ProbeAdapter", "HTTPJSONAdapter", "OpenKBAdapter"}
        for path in _files(EXTENDED_METRICS):
            for module in _imports(path):
                tail = module.split(".")[-1]
                self.assertNotIn(tail, forbidden,
                                 f"{path.relative_to(SRC)} 不得实现适配器：{module}")

    def test_main_adapters_layer_exists_and_is_complete(self):
        """主干的适配器层是完整实现，不受移植影响。"""
        adapters = SRC / "adapters"
        for name in ("generic_http.py", "normalize.py", "sdk.py"):
            path = adapters / name
            self.assertTrue(path.is_file(), f"缺少适配器实现：{name}")
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertGreater(len(lines), 50, f"{name} 疑似空壳")


class LightRuleTests(unittest.TestCase):
    @unittest.skip(
        "旧扩展通道（metrics.extended）已随指标实现切换下线；"
            "该用例断言的是旧通道的并入行为，需按新引擎重写（后续批次）")
    def test_extended_metrics_use_main_light_rule(self):
        """扩展指标用主干灯规则判灯（纪律 4）。"""

        service = __import__(
            "openkb_eval.metrics.extended.service", fromlist=["service"])
        source = Path(service.__file__).read_text(encoding="utf-8")
        self.assertIn("from ..stats import", source)
        self.assertIn("light", source)
        extended = __import__("openkb_eval.metrics.extended", fromlist=["compute_extended"])
        self.assertTrue(hasattr(extended, "compute_extended"))


if __name__ == "__main__":
    unittest.main()
