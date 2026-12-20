"""OpenKB-Eval:开源的知识库质量评测工具。

给它一个被测知识库的适配器,它输出一组可解释、可复现、可审计的指标数字。

当前版本（0.2.0）实装 **EvalAgent 工程骨架**（``evolve/`` 五阶段确定性模拟运行）与
真实执行端闭环（裁判重校准 / 阈值 / 红队库三类变更对象的实施、撤销、复测与归档），
其余分层包（probes/adapters/datasets/metrics/engine/report/judge）为规划占位，
尚未接入真实 Probe / Metric / Dataset，不写正式评测结果。

分层依赖铁律(CI import-linter 强制,见 pyproject ``[tool.importlinter]``):
    cli -> engine/report/evolve/judge -> metrics/datasets/core -> probes -> adapters
"""

from openkb_eval.version import VERSION as __version__

__all__ = ["__version__"]
