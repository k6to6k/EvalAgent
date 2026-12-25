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

from openkb_eval.agent_core.errors import ToolCallFailed
from openkb_eval.agent_core.models import ToolSpec
from openkb_eval.agent_core.tool_result import ProbeErrorCode, ToolOutput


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


class UnimplementedTool(MockToolBase):
    """已注册但尚未实现真实能力的工具占位。

    为什么单独建一类，而不是让工具直接抛异常：

    - 返回协议错误码 ``1004 NOT_SUPPORTED``，经 ``ActionStage._ERROR_CODE_TO_STATUS``
      映射为 ``StepStatus.NOT_SUPPORTED``，而不是 ``FAILED``；
    - 符合设计方案「**能力不支持 ≠ 执行失败**」的纪律（v3.2 §4.4）：归因据此判断
      「该能力本轮不可用」，不会误判成「工具坏了」。

    工具全集的目的是让 ``ToolRegistry`` 与规划提示词反映**完整契约**；未实现的工具
    仍如实报告自身不可用，绝不伪造成功结果，也不虚构任何 payload。
    """

    #: 未实现原因；子类可覆盖以说明具体等待哪个模块对接。
    unimplemented_reason: str = "本期尚未实现，等待外部模块对接"

    def _run(self, params: dict[str, Any]) -> ToolOutput:
        return ToolOutput(
            ok=False,
            payload={"tool": self.spec.name, "is_mock": True, "unimplemented": True},
            error_code=ProbeErrorCode.NOT_SUPPORTED,
            error_message=f"工具 {self.spec.name} {self.unimplemented_reason}",
            retryable=False,
            summary=f"{self.spec.name} 未实现（1004 NOT_SUPPORTED）",
        )


__all__ = ["MockToolBase", "ProbeErrorCode", "ToolOutput", "UnimplementedTool"]
