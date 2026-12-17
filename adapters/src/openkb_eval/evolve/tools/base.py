"""Mock 工具基类。

工具调用的唯一契约（全仓只此一份）：
    ``core.registry.Tool.invoke(params) -> ToolOutput``
    成功时返回 ``ok=True`` 的 ``ToolOutput``；失败时**抛** ``ToolCallFailed``
    （携带字符串 ``error_code``），由行动阶段映射成步骤状态。
    ``ToolOutput`` 与 ``ProbeErrorCode`` 定义在 ``core/tool_result.py``（core 与 evolve
    都要用，放在 core 才能避免循环导入），这里重新导出，保持既有导入路径可用。

本类只负责「把 ``_run`` 的失败结果转成可追溯异常」，不含准入判断
（准入由 ``ToolRegistry.check_callable`` 在调用前完成）。

行为边界：
    - 子类 ``_run`` 返回 ``ok=False`` → 本类 ``invoke`` **抛出** ``ToolCallFailed``（约定 A）。
    - 这只是"推荐写法"，不是运行时的唯一保障：不继承本类的工具若直接返回 ``ok=False``，
      由执行器 ``ActionStage._check_ok_output`` 兜底判失败（约定 B）。
    - 因此"失败不伪造成功"由**执行器**保证，而不是依赖所有工具都继承本类。
"""

from __future__ import annotations

from typing import Any

from openkb_eval.core.errors import ToolCallFailed
from openkb_eval.core.models import ToolSpec
from openkb_eval.core.tool_result import ProbeErrorCode, ToolOutput


class MockToolBase:
    """Mock 工具基类：统一带 ``is_mock`` 标记，并在失败时抛出可追溯异常。

    子类只实现 ``_run``。接入真实适配器时实现同样形状的 ``spec`` + ``invoke`` 即可替换
    （见 ``core.registry.Tool`` 协议），**不需要**继承本类。
    """

    spec: ToolSpec

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        outcome = self._run(params)
        if not outcome.ok:
            raise ToolCallFailed(
                outcome.error_message or f"工具 {self.spec.name} 执行失败",
                probe=self.spec.name,
                error_code=str(outcome.error_code),
                detail={
                    "tool": self.spec.name,
                    "error_code": outcome.error_code,
                    "retryable": outcome.retryable,
                    "is_mock": outcome.is_mock,
                },
            )
        return outcome

    def _run(self, params: dict[str, Any]) -> ToolOutput:  # pragma: no cover - 抽象
        raise NotImplementedError


__all__ = ["MockToolBase", "ProbeErrorCode", "ToolOutput"]
