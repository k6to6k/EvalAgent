"""扩展指标的执行编排：从另一实现移植的执行计划、资源装载与安全事务。

本仓 ``engine/`` 是公共基线集的主循环；本包是**扩展指标**的编排通道，
两者共用指标内核（``metrics/extended/``）与严格探针层（``probes/strict/``），
但数据流不同：

* 本仓主循环：``items`` + ``retrieve`` 回调 → dict 指标结果；
* 扩展通道：``RunPlan`` + Sample 列表 → ``MetricResult`` → dict 指标结果。

分工：

* ``plan.py`` —— 执行计划数据模型与硬约束校验（单一轨道、安全题库隔离、
  指标与题库绑定、case_id 去重）；
* ``resources.py`` —— 把评测集与指标目录装配成执行计划；
* ``security.py`` —— 安全用例事务：授权注入 → 问答 → 判定 → finally 清理对账；
* ``audit.py`` —— 审计路径：读取抽取产物、拉全资产分页、绑定快照并计分；
* ``mrm.py`` —— MrM 研究的执行对（遮蔽扰动与配对校验）；
* ``materials.py`` —— 生成上下文与审计快照的材料载体；
* ``policy.py`` —— 执行策略校验（T0 禁止评测侧生成式模型依赖）。
"""

from __future__ import annotations

from .plan import (
    DatasetSlice,
    EvalCase,
    MetricRun,
    RunPlan,
    metric_run_key,
    retrieve_k,
    validate_plan,
)

__all__ = [
    "DatasetSlice",
    "EvalCase",
    "MetricRun",
    "RunPlan",
    "metric_run_key",
    "retrieve_k",
    "validate_plan",
]
