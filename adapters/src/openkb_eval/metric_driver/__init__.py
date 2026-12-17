"""指标驱动层：把探针观测装配成引擎样本，再把引擎结果交给 RUN / 控制台。

**这一层不是指标实现**。指标实现全部在 ``openkb_eval.metrics``（组员那份，
逐字节未改）。这里只做"接线、装配、缺席解释"三件事：

* ``orchestrator``：两个入口——``compute_via_pipeline``（主路径，交给他的
  ``pipeline.run_batch``）与 ``compute``（旧回调路径，CLI 与部分单测仍在用）；
* ``pipeline_bridge``：题库 → ``RunPlan``、适配器 → 探针客户端、卷 → 编码映射；
* ``his_inventory``：注册表投影出的 36 行指标清单，以及缺席原因；
* ``mapping``：语义名 ↔ 本仓旧编号的对照表（兼容层与看板仍在读）；
* ``stats_rules``：目标线 / 灯规则 / K 配置 / bootstrap 与 Wilson 区间；
* ``legacy_*``：切换前就在用的旧工具（build_rows、_dedup 等），服务未迁移的调用方。

放这里而不是放进 ``metrics/``，是为了让 ``metrics/`` 与组员那份**逐字节一致**，
任何 diff 都能一眼看出是不是我们动了他的代码。

名字用惰性导出（PEP 562）：这些模块互相引用，顶层 eager import 会形成环。
编排模块命名 ``orchestrator`` 而不是 ``compute``——模块名与导出的函数同名时，
一旦子模块被 import，包属性会被模块对象覆盖，``compute(...)`` 就变成"调用模块"。
"""

from __future__ import annotations

__all__ = [
    "compute", "compute_extended",
    "DEFAULT_K", "K_BY_METRIC", "RULES", "Rule", "light", "mean_ci", "wilson",
    "ENGINE_SUPPORT", "NOT_IMPLEMENTED",
]

#: 名字 → (子模块, 属性)，全部惰性加载
_EXPORTS = {
    "compute": ("orchestrator", "compute"),
    "compute_extended": ("orchestrator", "compute_extended"),
    "DEFAULT_K": ("stats_rules", "DEFAULT_K"),
    "K_BY_METRIC": ("stats_rules", "K_BY_METRIC"),
    "RULES": ("stats_rules", "RULES"),
    "Rule": ("stats_rules", "Rule"),
    "light": ("stats_rules", "light"),
    "mean_ci": ("stats_rules", "mean_ci"),
    "wilson": ("stats_rules", "wilson"),
    "ENGINE_SUPPORT": ("compat_data", "ENGINE_SUPPORT"),
    "NOT_IMPLEMENTED": ("compat_data", "NOT_IMPLEMENTED"),
}


def __getattr__(name: str):
    """惰性取属性；未知名字按常规 AttributeError 抛出。"""
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr = target
    from importlib import import_module

    return getattr(import_module(f"{__name__}.{module_name}"), attr)


def __dir__() -> list[str]:
    return sorted(__all__)
