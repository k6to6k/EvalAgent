"""OpenKB-Eval：黑盒、确定性、可审计的知识库质量评测工具。

对外稳定入口只暴露版本号与少量公共类型，具体能力由子包提供：

- :mod:`openkb_eval.probes` —— 四探针契约层（签名冻结，只增不破）
- :mod:`openkb_eval.metrics` —— 确定性指标引擎
- :mod:`openkb_eval.engine` —— 执行编排（唯一装配点）
- :mod:`openkb_eval.cli` —— 命令行入口

依据：《OpenKB-Eval_Python开源工程规划》§2.1 / §3.1。
"""

from __future__ import annotations

from openkb_eval.version import __version__

__all__ = ["__version__"]
