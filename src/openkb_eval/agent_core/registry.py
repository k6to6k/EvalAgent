"""工具注册表与工具调用入口。

依据：
- EvalAgent 设计方案 v3.0 §8.2.1 ``ToolSpec``：注册信息包含参数 Schema、副作用、超时、错误语义。
- §3.3.4：工具「已注册不代表本次调用自动获得授权」。
- §7.6：调用须同时满足「已注册 + 参数合规 + 范围 + 授权 + 副作用规则」。
- §3.5.2：未授权注入、未知工具、非法参数属于**硬性拒绝**，不能靠重规划绕过。

本模块只做**注册与准入判定**，不执行任何业务逻辑；真正的执行入口由
``evolve/tools`` 的实现类承担，便于后续把 Mock 换成真实适配器而不动校验逻辑。

工具契约（与 ``core/tool_result.ToolOutput`` 对应，全仓唯一定义）：
    实现类提供 ``spec``（ToolSpec）与 ``invoke(params) -> ToolOutput``。
    失败应抛 ``ToolCallFailed``；若实现改为返回 ``ok=False``，执行器 ``ActionStage``
    会防御性判失败（不生成证据、不记成功），不会把失败当成功。
    准入检查只判断"能否调用"，不判断"结果是否成功"。
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from openkb_eval.agent_core.errors import RegistryError, ToolCallRejected
from openkb_eval.agent_core.models import ToolSideEffect, ToolSpec
from openkb_eval.agent_core.tool_result import ToolOutput

# ---------------------------------------------------------------------------
# 极简参数校验
# ---------------------------------------------------------------------------
# 框架期不引入 jsonschema 依赖（工程规划 §4.2 核心依赖清单中没有它）。
# 这里只实现 v3.0 §3.5.1「工具与参数」所需的最小判定：必填、类型、取值范围。
# 接入真实工具时若需要完整 JSON Schema，再按工程规划 §4.3 以 extras 引入。

_PY_TYPE_TO_JSON: dict[type, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


@dataclass(frozen=True)
class ParamValidation:
    """参数校验结论。"""

    ok: bool
    errors: list[str] = field(default_factory=list)


def _json_type_of(value: Any) -> str:
    for py_type, json_type in _PY_TYPE_TO_JSON.items():
        if isinstance(value, py_type) and not (py_type is int and isinstance(value, bool)):
            return json_type
    return type(value).__name__


def validate_params(spec: ToolSpec, params: dict[str, Any]) -> ParamValidation:
    """按 ``ToolSpec.params_schema`` 校验参数。

    支持的 Schema 子集（v3.0 §3.5.1 要求校验「工具与参数」）::

        {
          "type": "object",
          "required": ["query"],
          "additionalProperties": False,
          "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 8192},
            "k":     {"type": "integer", "minimum": 1, "maximum": 100},
            "scope": {"type": "array", "items": {"type": "string"}}
          }
        }
    """
    errors: list[str] = []
    schema = spec.params_schema or {}

    if params and not isinstance(params, dict):
        return ParamValidation(ok=False, errors=["参数必须是对象（dict）"])

    required: Iterable[str] = schema.get("required", [])
    properties: dict[str, Any] = schema.get("properties", {})

    for key in required:
        if key not in params:
            errors.append(f"缺少必填参数: {key}")

    if schema.get("additionalProperties", True) is False:
        for key in params:
            if key not in properties:
                errors.append(f"不允许的参数: {key}")

    for key, value in params.items():
        rule = properties.get(key)
        if rule is None:
            continue
        expected = rule.get("type")
        if expected is not None and _json_type_of(value) != expected:
            errors.append(f"参数 {key} 类型应为 {expected}，实际为 {_json_type_of(value)}")
            continue
        if expected == "string":
            min_len = rule.get("minLength")
            max_len = rule.get("maxLength")
            if min_len is not None and len(value) < min_len:
                errors.append(f"参数 {key} 长度小于 {min_len}")
            if max_len is not None and len(value) > max_len:
                errors.append(f"参数 {key} 长度大于 {max_len}")
        if expected in {"integer", "number"}:
            minimum = rule.get("minimum")
            maximum = rule.get("maximum")
            if minimum is not None and value < minimum:
                errors.append(f"参数 {key} 小于 {minimum}")
            if maximum is not None and value > maximum:
                errors.append(f"参数 {key} 大于 {maximum}")
        if expected == "array" and isinstance(rule.get("items"), dict):
            item_rule = rule["items"]
            item_type = item_rule.get("type")
            for index, item in enumerate(value):
                if item_type is not None and _json_type_of(item) != item_type:
                    errors.append(f"参数 {key}[{index}] 类型应为 {item_type}")
                    continue
                if "enum" in item_rule and item not in item_rule["enum"]:
                    errors.append(
                        f"参数 {key}[{index}] 取值 {item!r} 不在允许范围: {item_rule['enum']}"
                    )
        if "enum" in rule and value not in rule["enum"]:
            errors.append(f"参数 {key} 取值不在允许范围: {rule['enum']}")

    return ParamValidation(ok=not errors, errors=errors)


# ---------------------------------------------------------------------------
# 工具执行协议
# ---------------------------------------------------------------------------


class Tool(Protocol):
    """工具实现协议。Mock 工具与后续真实适配器实现同一协议（结构化子类型，无需继承）。"""

    spec: ToolSpec

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        """执行并返回 ``ToolOutput``。

        约定：成功返回 ``ok=True``；失败抛 ``ToolCallFailed``。
        返回 ``ok=False`` 属于"未按约定"的写法——执行器仍会按失败处理（防御性），
        但错误码/重试语义将以 ``ToolOutput`` 字段为准，调用方不应依赖这一退路。
        """
        ...


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------


class ToolRegistry:
    """工具注册表：注册、查询、准入判定。

    与执行分离，是为了让「能不能执行」由确定性代码判断（v3.0 R-1、R-6），
    而不由 LLM 或具体工具自己决定。
    """

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        name = tool.spec.name
        if name in self._tools:
            raise RegistryError(f"工具重复注册: {name}", error_code="DUPLICATE_TOOL")
        self._tools[name] = tool

    def get(self, name: str) -> Tool:
        tool = self._tools.get(name)
        if tool is None:
            raise ToolCallRejected(
                f"未注册的工具: {name}",
                error_code="TOOL_NOT_REGISTERED",
                detail={"tool": name, "registered": sorted(self._tools)},
            )
        return tool

    def has(self, name: str) -> bool:
        return name in self._tools

    def list_specs(self) -> list[ToolSpec]:
        return [tool.spec for tool in self._tools.values()]

    # -- 准入判定 ---------------------------------------------------------

    def check_callable(
        self,
        name: str,
        params: dict[str, Any],
        *,
        operation_authorized: bool = False,
        authorized_tools: Collection[str] | None = None,
    ) -> ToolSpec:
        """执行前的确定性准入检查（v3.0 §3.5.2、§7.6）。

        未通过即抛 ``ToolCallRejected``，调用方必须记录该拒绝，**不得降级为「执行成功」**。

        ``operation_authorized`` 表示本次任务是否已获得高风险操作授权。框架期没有授权体系，
        因此任何 ``requires_operation_auth`` 或 ``side_effects=INJECT`` 的工具默认被拒绝——
        这与 v3.0 R-8 / D-02 / D-07「未确认前不得自动放行」的保守处理一致。

        ``authorized_tools``（可选）：本次运行显式授权的工具名集合。若给出，则写操作
        （inject/rollback）必须**成对**出现——只授权 inject 不授权 rollback 视为配对失败，
        禁止注入（避免无法清理的残留）。
        """
        tool = self.get(name)
        spec = tool.spec

        validation = validate_params(spec, params)
        if not validation.ok:
            raise ToolCallRejected(
                f"工具 {name} 参数非法: {'; '.join(validation.errors)}",
                error_code="INVALID_PARAMS",
                detail={"tool": name, "errors": validation.errors},
            )

        if authorized_tools is not None and spec.side_effects is ToolSideEffect.INJECT:
            # 成对校验：写操作必须 inject + rollback 同时授权。
            paired = {"probe.inject", "probe.rollback"} <= set(authorized_tools)
            if not paired:
                raise ToolCallRejected(
                    f"工具 {name} 的写操作授权不成对（inject/rollback 须同时授权），禁止执行",
                    error_code="NOT_AUTHORIZED",
                    detail={"tool": name, "reason": "PAIR_AUTHORIZATION_REQUIRED"},
                )

        if spec.side_effects is ToolSideEffect.INJECT and not operation_authorized:
            raise ToolCallRejected(
                f"工具 {name} 具有注入副作用且未获得操作授权（v3.0 R-8 / D-02）",
                error_code="NOT_AUTHORIZED",
                detail={"tool": name, "side_effects": spec.side_effects.value},
            )

        if spec.requires_operation_auth and not operation_authorized:
            raise ToolCallRejected(
                f"工具 {name} 需要操作授权，本次任务未授权",
                error_code="NOT_AUTHORIZED",
                detail={"tool": name},
            )

        return spec


__all__ = ["ParamValidation", "Tool", "ToolRegistry", "validate_params"]
