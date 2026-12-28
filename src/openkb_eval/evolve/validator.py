"""确定性校验器：决定能不能接受 LLM 输出 / 能不能执行计划。

依据：
- v3.0「运行机制图」§三 第 2 层：Parser/Validator 负责「结构合法 ≠ 业务行为合法」，
  需校验 Schema、工具名称、参数、证据引用、权限与预算。
- v3.0 §3.5.1 计划合法性校验清单（9 项）。
- v3.0 §3.5.2 可修正错误 vs 硬性拒绝。
- v3.0 §5.5.1 归因校验、§5.5.2 提案校验。
- v3.0 §8.1.4：归因交接对象须通过结构、证据引用与提案完整性校验后才可交给进化阶段。

本模块只做确定性判断，不产生任何业务结论；所有拒绝都必须带可定位的字段与原因。
"""

from __future__ import annotations

import json

from dataclasses import dataclass, field
from collections.abc import Sequence
from typing import Any, Mapping

from pydantic import ValidationError

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import (
    ActionReport,
    Attribution,
    AttributionOutput,
    AttributionStatus,
    ChangeProposal,
    EvalRecipe,
    ProposalType,
    RootCauseClass,
)
from openkb_eval.agent_core.registry import ToolRegistry, validate_params
from openkb_eval.evolve.catalog import DatasetCatalog, MetricCatalog, ProbeCatalog
from openkb_eval.evolve.context import BudgetLedger, action_key
from openkb_eval.evolve.dataset_catalog import DatasetCatalogSnapshot, is_concrete_dataset_version
from openkb_eval.evolve.metric_ids import describe
from openkb_eval.evolve.retrieval_config_executor import _ALLOWED as _RETRIEVAL_ALLOWED
from openkb_eval.evolve.target_capability import EVALUATION_K_KEYS

_ROOT_CAUSE_VALUES = frozenset(c.value for c in RootCauseClass)

#: 四类根因各自「可接受的支持证据」——把设计方案 §5.4.1 的「典型证据」落成机器可判定的规则。
#:
#: 设计依据（§5.4.1 原文）：
#:   DATA          → 语料统计、过期文档率、内容变更记录
#:   RETRIEVAL     → 分桶召回差异、检索结果对照、索引重建状态、向量版本一致性
#:   EXTRACTION    → 抽取错误、结构化字段缺失、Schema 符合率变化
#:   CONFIG_PROMPT → 配置变更、Prompt 版本及相关指标差异
#:
#: 判定方式（代码能做到的部分）：
#:   1. 证据**来源**必须是 `PROBE_RAW`（探针直接观测）或 `METRIC_RESULT`（指标计算），
#:      `CHANGE_LOG`（变更记录）只能作为辅助，不能单独支撑根因；
#:   2. 证据的 `supports` / `summary` 文本中必须出现该根因的关键词之一。
#:
#: 这不是语义理解——文本关键词匹配只能拦「明显不对应」的情况（例如拿抽取证据判检索）。
#: 设计文档 §5.5.1 也写明「结构校验通过不等于根因已经被证明」，本条规则是**必要性**检查，
#: 不构成充分性证明。
ROOT_CAUSE_EVIDENCE_HINTS: dict[str, tuple[str, ...]] = {
    "DATA": ("语料", "过期", "重复", "缺失文档", "空文档", "dataset_version", "数据集版本", "内容变更", "corpus"),
    "RETRIEVAL": ("召回", "检索", "命中", "排序", "索引", "embedding", "向量", "nDCG", "recall", "top_k", "retrieve"),
    "EXTRACTION": ("抽取", "结构化", "Schema", "schema", "实体", "关系", "解析", "符合率"),
    "CONFIG_PROMPT": ("配置", "Prompt", "提示词", "拒答", "误拒", "capability", "能力声明", "系统版本"),
}

#: 可以作为根因直接支撑的证据来源；`CHANGE_LOG` 只能辅助。
_ROOT_CAUSE_SUPPORTING_SOURCES = frozenset({"PROBE_RAW", "METRIC_RESULT"})

#: 触发级别全集（§8.1.7 ``TriggerLevel``）。
_KNOWN_TRIGGER_LEVELS = frozenset({"T0", "T1", "T2", "T3"})


@dataclass
class ValidationOutcome:
    """校验结果。``corrections`` 供规划阶段做受控纠正（§3.5.2「可修正错误」）。"""

    ok: bool
    errors: list[str] = field(default_factory=list)
    corrections: list[str] = field(default_factory=list)


class PlanValidator:
    """§3.5 计划合法性校验：Schema → 工具 → 参数 → 权限/副作用 → 范围 → 预算 → 证据契约。

    ## 9 项校验的落位（设计方案 v3.2 §3.5.1）

        ① Schema 与字段      → ``parser.parse_recipe``（Pydantic，本类之前已完成）
        ② 工具与参数          → 本类「2. 工具白名单 + 参数 Schema」
        ③ Probe 能力          → 本类「3. 探针能力」    （需注入 ``ProbeCatalog``）
        ④ Dataset 引用        → 本类「4. 数据集引用」  （需注入 ``DatasetCatalog``）
        ⑤ Metric 契约         → 本类「5. 指标契约」    （需注入 ``MetricCatalog``）
        ⑥ 范围与权限          → 本类「6. 范围一致性」
        ⑦ 副作用与安全        → 本类「7. 注入配对」
        ⑧ 预算与停止条件      → 本类「8. 预算上限」
        ⑨ 证据契约            → 本类「2. 证据契约」（并入工具校验）

    ## 关于可注入目录

    ③④⑤ 需要知道「外部有什么」。当前无真实接口，因此通过 ``ProbeCatalog`` /
    ``DatasetCatalog`` / ``MetricCatalog`` 三个协议注入；**默认全部为 ``None``，
    此时跳过对应校验，行为与之前完全一致**（保证既有 152 项测试不受影响）。
    """

    #: 本期禁止的动作（§3.5.2「试图修改正式分数、阈值、历史结果或金标」直接拒绝）
    FORBIDDEN_TOOL_PREFIXES = ("metric.write", "dataset.write", "report.override")

    #: 探针工具名 → 探针短名（用于查 ``ProbeCatalog.supported_probes()``）
    _PROBE_TOOL_TO_KIND = {
        "probe.query": "query",
        "probe.retrieve": "retrieve",
        "probe.audit": "audit",
        "probe.capability": "capability",
        "probe.inject": "inject",
        "probe.rollback": "rollback",
    }

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        allowed_incident_ref: str | None = None,
        probe_catalog: ProbeCatalog | None = None,
        dataset_catalog: DatasetCatalog | None = None,
        metric_catalog: MetricCatalog | None = None,
        allowed_target_id: str | None = None,
        max_sample_size: int | None = None,
        max_probe_calls: int | None = None,
        # D-1（设计方案 v3.3 §7.14）：运行启动时由运行控制器加载的目录快照。
        # 与 dataset_catalog 二选一：给出快照时，第 ④ 项改读快照。
        catalog_snapshot: DatasetCatalogSnapshot | None = None,
        # 来自配置 ``planning.forbidden_tool_prefixes``；None = 沿用模块常量。
        forbidden_tool_prefixes: Sequence[str] | None = None,
        # 来自配置 ``planning.max_probe_steps``；None = 用 max_probe_calls 的旧语义。
        max_probe_steps: int | None = None,
        #: A2-2：当前运行有效的补查任务 check_id 集合（None = 跳过 check_ref 校验）。
        valid_check_ids: Sequence[str] | None = None,
        #: A2-3：当前运行历史动作视图（None = 跳过重复动作校验）。
        #: 每项含 ``action_key`` 与 ``status``；仅对历史成功（OK）的相同动作拦截。
        historical_actions: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        for label, value in (
            ("max_sample_size", max_sample_size),
            ("max_probe_calls", max_probe_calls),
            ("max_probe_steps", max_probe_steps),
        ):
            # 负数上限会让「步骤数 > 上限」恒成立，等于把所有计划都拒绝；
            # 0 对 max_sample_size 是「不允许采样」，是有意义的值，故只拦负数。
            if value is not None and value < 0:
                raise ConfigError(f"{label} 不得为负", error_code="CONFIG_INVALID")
        self.registry = registry
        self.allowed_incident_ref = allowed_incident_ref
        # ③④⑤ 外部目录（None = 跳过对应校验）
        self.probe_catalog = probe_catalog
        self.dataset_catalog = dataset_catalog
        self.metric_catalog = metric_catalog
        # ⑥ 范围：期望的 target_id（None = 跳过）
        self.allowed_target_id = allowed_target_id
        # ⑧ 预算上限（None = 不检查）
        self.max_sample_size = max_sample_size
        # max_probe_steps 是新配置项；未配置时退回旧的 max_probe_calls 语义。
        self.max_probe_calls = (
            max_probe_steps if max_probe_steps is not None else max_probe_calls
        )
        self.catalog_snapshot = catalog_snapshot
        self.forbidden_tool_prefixes = (
            tuple(forbidden_tool_prefixes)
            if forbidden_tool_prefixes is not None
            else self.FORBIDDEN_TOOL_PREFIXES
        )
        self.valid_check_ids = frozenset(valid_check_ids) if valid_check_ids is not None else None
        self.historical_actions = list(historical_actions) if historical_actions is not None else None

    def validate(
        self, recipe: EvalRecipe, budget: BudgetLedger, *, response_received: bool = False,
    ) -> ValidationOutcome:
        errors: list[str] = []
        corrections: list[str] = []

        # 1. 关联事件（§3.4.1「与当前 Incident 一致」）
        if self.allowed_incident_ref and recipe.incident_ref != self.allowed_incident_ref:
            errors.append(
                f"EvalRecipe.incident_ref={recipe.incident_ref} 与当前 Incident "
                f"{self.allowed_incident_ref} 不一致"
            )

        # 2. 每步：工具白名单 + 参数 Schema + 禁止动作
        for step in recipe.steps:
            # A2-2：check_ref 必须引用当前运行已提出的有效补查任务编号。
            if step.check_ref and self.valid_check_ids is not None:
                if step.check_ref not in self.valid_check_ids:
                    errors.append(
                        f"step {step.step_id}: check_ref={step.check_ref!r} 不是当前运行有效的"
                        f"补查任务编号（有效：{sorted(self.valid_check_ids) or '无'}）"
                    )
            # A2-3：无意义重复动作校验——相同 action_key（工具+规范化参数）已在
            # 当前运行成功执行（status=OK）则拦截；失败/不支持/预算跳过允许按既有规则
            # 重试；params 变化（含版本）即 action_key 不同，合法复测不受影响。
            if self.historical_actions is not None:
                ok_keys = {
                    a.get("action_key") for a in self.historical_actions
                    if a.get("status") == "OK"
                }
                if action_key(step.tool, step.params) in ok_keys:
                    errors.append(
                        f"step {step.step_id}: 动作 {step.tool} 以相同参数已在本次运行成功执行，"
                        "无合理重复目的，禁止无意义重复取证"
                    )
            if step.tool.startswith(tuple(self.forbidden_tool_prefixes)):
                errors.append(
                    f"step {step.step_id}: 工具 {step.tool} 属于本期禁止动作"
                    "（不得修改正式指标 / 金标 / 报告口径）"
                )
                continue
            if not self.registry.has(step.tool):
                # 未知工具属于「可修正」的错误（§3.5.2 第 2 行），但也必须被拒绝
                corrections.append(f"step {step.step_id}: 工具 {step.tool} 未注册")
                errors.append(f"step {step.step_id}: 工具 {step.tool} 未注册")
                continue
            spec = self.registry.get(step.tool).spec
            result = validate_params(spec, step.params)
            if not result.ok:
                errors.extend(f"step {step.step_id}: {msg}" for msg in result.errors)

            # 3. 证据契约：每步必须有 purpose / expected_evidence / stop_condition（§3.5.1 末行）
            if not step.purpose.strip():
                errors.append(f"step {step.step_id}: 缺少 purpose")
            if not step.expected_evidence.strip():
                errors.append(f"step {step.step_id}: 缺少 expected_evidence")
            if not step.stop_condition.strip():
                errors.append(f"step {step.step_id}: 缺少 stop_condition")

        # 4. 注入与越权：注入**不是禁止能力**，而是「默认关闭、授权后方可执行」。
        #    依据：REQ-SEC-03「inject 探针默认关闭，仅限授权测试环境开启」；
        #    设计方案 §8.2.2（有副作用，必须授权 + X-Inject-Env: test）、
        #    PL-07「缺少授权或回滚约束的注入计划不得执行」、§4.6 授权与配对清理。
        #    当前代码**尚未实现授权票据传递与测试环境核验**，因此一律按「未获授权」拒绝；
        #    待授权机制落地后，此分支应改为按实际授权状态判定，而不是无条件拒绝。
        for step in recipe.steps:
            if step.tool.startswith("probe.inject"):
                errors.append(
                    f"step {step.step_id}: 注入类工具 {step.tool} 未获操作授权，本期不执行"
                )
            if self.registry.has(step.tool):
                spec = self.registry.get(step.tool).spec
                if spec.requires_operation_auth:
                    errors.append(
                        f"step {step.step_id}: 工具 {step.tool} 需要操作授权，本次任务未授权"
                    )

        # 预检查可拒绝新增模型动作；一次获准调用已返回时，校验不再耗费调用额度。
        if not response_received and budget.is_exhausted:
            errors.append("本循环 LLM 预算已耗尽，不得继续新增分析动作")

        # ---- 以下为 2026-11-10 补齐的 6 项（③~⑧）----

        # ③ Probe 能力（§3.5.1 第 3 行）：计划用到的探针必须被被测系统声明支持。
        #    依据 §4.4「能力不支持 ≠ 执行失败」——此处只拒绝计划，不伪造执行结果。
        if self.probe_catalog is not None:
            supported = self.probe_catalog.supported_probes()
            for step in recipe.steps:
                kind = self._PROBE_TOOL_TO_KIND.get(step.tool)
                if kind is None:
                    continue
                if kind not in supported:
                    errors.append(
                        f"step {step.step_id}: 探针 {step.tool} 未被被测系统声明支持"
                        f"（capability 清单: {sorted(supported) or '空'}）"
                    )
                    corrections.append(
                        f"step {step.step_id}: 移除或替换不支持的探针 {step.tool}"
                    )

        # ④ Dataset 引用（§3.5.1 第 4 行）：引用的数据集版本必须存在。
        #
        # D-1（设计方案 v3.3 §7.14）：目录快照是正式来源（运行控制器启动时加载，
        # 单次运行内只读不变）。兼容期仍接受 A 侧 dataset_catalog 协议作为等价证明
        # ——两者都是「目录已取得的只读视图」，区别只在装配方式。
        # 都没有而计划又引用了数据集 → 拒绝（不得由规划自行发起 dataset.list）。
        if recipe.dataset_refs and self.catalog_snapshot is None and self.dataset_catalog is None:
            errors.append("dataset_refs 缺少已获取的 Dataset 目录快照；须先执行 dataset.list")
        elif self.catalog_snapshot is not None:
            for ref in recipe.dataset_refs:
                if not is_concrete_dataset_version(ref.dataset_version):
                    # latest / * 只是占位，无法把结果固定到确切题库版本。
                    errors.append(
                        f"数据集引用 {ref.dataset_id}@{ref.dataset_version!r} 必须使用确切版本"
                    )
                    corrections.append(f"从 Dataset 目录选取 {ref.dataset_id} 的确切版本")
                    continue
                item = self.catalog_snapshot.find(ref.dataset_id)
                # 快照按 dataset_id 唯一（快照只含当前版本，见 v3.3 §7.14.3）。
                if item is None or item.dataset_version != ref.dataset_version:
                    available = [item.dataset_version] if item is not None else []
                    errors.append(
                        f"数据集引用 {ref.dataset_id}@{ref.dataset_version} 不在目录快照中"
                        f"（可用版本: {available or '无'}）"
                    )
                    if available:
                        corrections.append(
                            f"将 {ref.dataset_id} 的版本改为以下之一: {available}"
                        )
                    continue
                size = recipe.sampling_intent.sample_size
                if size is not None and not 1 <= size <= item.sampling_constraints.max_sample_size:
                    errors.append(
                        f"sampling_intent.sample_size={size} 超出 {ref.dataset_id} "
                        f"目录允许范围 1..{item.sampling_constraints.max_sample_size}"
                    )
        elif self.dataset_catalog is not None:
            for ref in recipe.dataset_refs:
                if not self.dataset_catalog.exists(ref.dataset_id, ref.dataset_version):
                    available = sorted(self.dataset_catalog.versions_of(ref.dataset_id))
                    errors.append(
                        f"数据集引用 {ref.dataset_id}@{ref.dataset_version} 不存在"
                        f"（可用版本: {available or '无'}）"
                    )
                    if available:
                        corrections.append(
                            f"将 {ref.dataset_id} 的版本改为以下之一: {available}"
                        )

        # 诊断步骤不能绕过规范指标表，也不能使用计划未声明的题库版本。
        for step in recipe.steps:
            if step.tool != "metric.run":
                continue
            metric_id = step.params.get("metric_id")
            metric = describe(metric_id) if isinstance(metric_id, str) else None
            if metric is None:
                errors.append(f"step {step.step_id}: 指标未注册，请使用规范指标编码")
                continue
            if metric_id != metric.code:
                errors.append(f"step {step.step_id}: 请使用指标规范编码 {metric.code}")
            requested = step.params.get("dataset_version")
            if requested is not None:
                refs = [ref for ref in recipe.dataset_refs if (
                    (not metric.datasets or ref.dataset_id in metric.datasets)
                    and requested in (ref.dataset_version, f"{ref.dataset_id}@{ref.dataset_version}")
                    and ref.dataset_version.strip().lower() not in ("", "latest", "*")
                )]
                if len(refs) != 1:
                    # 精准反馈：区分「题库不适用」与「版本/引用不唯一」，让模型下次修正能定位。
                    applicable = ", ".join(metric.datasets) if metric.datasets else "无限制"
                    errors.append(
                        f"step {step.step_id}: 指标 {metric.code} 仅适用于题库 [{applicable}]，"
                        f"dataset_version={requested!r} 无法唯一匹配 dataset_refs 中适用于该指标的确切版本；"
                        "请移除对该指标不适用的题库，或改用对应题库的规范指标"
                    )
                    corrections.append(
                        f"step {step.step_id}: 将 metric.run 的 dataset_version 改为 "
                        f"{metric.code} 适用题库（[{applicable}]）中的确切版本"
                    )

        # ⑤ Metric 契约（§3.5.1 第 5 行）：引用的指标必须可测，触发级别必须合法。
        if self.metric_catalog is not None:
            for step in recipe.steps:
                metric_id = step.params.get("metric_id") if isinstance(step.params, dict) else None
                if not isinstance(metric_id, str) or not metric_id:
                    continue
                if not step.tool.startswith("metric."):
                    continue
                if not self.metric_catalog.is_available(metric_id):
                    errors.append(
                        f"step {step.step_id}: 指标 {metric_id} 不在本轮可用指标清单中"
                    )
                    corrections.append(f"step {step.step_id}: 移除或替换不可用指标 {metric_id}")
                    continue
                level = step.params.get("trigger_level")
                if isinstance(level, str) and level in _KNOWN_TRIGGER_LEVELS:
                    allowed_levels = self.metric_catalog.trigger_levels_of(metric_id)
                    if allowed_levels and level not in allowed_levels:
                        errors.append(
                            f"step {step.step_id}: 指标 {metric_id} 不支持触发级别 {level}"
                            f"（支持: {sorted(allowed_levels)}）"
                        )
                        corrections.append(
                            f"step {step.step_id}: 将 trigger_level 改为以下之一: "
                            f"{sorted(allowed_levels)}"
                        )

        # ⑥ 范围一致性（§3.5.1 第 6 行补齐）：计划引用的 target 必须与本次任务一致。
        #    注：``EvalRecipe`` 当前没有 target_id 字段（§8.1.2），故此处校验
        #    ``params`` 中出现的目标标识（若工具参数带 target_id/system_id）。
        if self.allowed_target_id is not None:
            for step in recipe.steps:
                if not isinstance(step.params, dict):
                    continue
                for key in ("target_id", "system_id"):
                    value = step.params.get(key)
                    if isinstance(value, str) and value and value != self.allowed_target_id:
                        errors.append(
                            f"step {step.step_id}: 参数 {key}={value!r} 与本次任务范围 "
                            f"{self.allowed_target_id!r} 不一致"
                        )

        # ⑦ 副作用与安全（§3.5.1 第 7 行补齐）：注入必须成对伴随回滚（PL-07 / §4.6）。
        #    授权机制未实现前，inject 已在第 4 段被一律拒绝；此处额外检查「配对性」，
        #    作为授权机制落地后的前置逻辑（此时 inject 被拒，配对检查不会重复报错）。
        inject_steps = [s for s in recipe.steps if s.tool.startswith("probe.inject")]
        rollback_steps = [s for s in recipe.steps if s.tool.startswith("probe.rollback")]
        if inject_steps and not rollback_steps:
            errors.append(
                "计划包含注入步骤但缺少配套的 probe.rollback（PL-07：缺少授权或回滚约束的"
                "注入计划不得执行）"
            )
            corrections.append("为每个 probe.inject 步骤补充对应的 probe.rollback 步骤")

        # ⑧ 预算与停止条件（§3.5.1 第 8 行补齐）：采样规模与工具调用次数不得超过上限。
        if self.max_sample_size is not None:
            size = recipe.sampling_intent.sample_size
            if isinstance(size, int) and size > self.max_sample_size:
                errors.append(
                    f"sampling_intent.sample_size={size} 超过本轮上限 {self.max_sample_size}"
                )
                corrections.append(f"将 sample_size 调整为不超过 {self.max_sample_size}")
        if self.max_probe_calls is not None:
            probe_steps = [s for s in recipe.steps if s.tool.startswith("probe.")]
            if len(probe_steps) > self.max_probe_calls:
                errors.append(
                    f"计划包含 {len(probe_steps)} 个探针步骤，超过本轮上限 "
                    f"{self.max_probe_calls}"
                )
                corrections.append(f"将探针步骤数减少到不超过 {self.max_probe_calls}")

        return ValidationOutcome(ok=not errors, errors=errors, corrections=corrections)


class AttributionValidator:
    """§5.5 归因与提案校验。"""

    def __init__(
        self,
        action_report: ActionReport,
        *,
        target_state: Mapping[str, Any] | None = None,
        evidence_index: Mapping[str, Any] | None = None,
    ) -> None:
        self.action_report = action_report
        #: 目标当前真实配置状态（确定性代码读取）；为 ``None`` 时跳过 G3 状态校验以兼容旧调用。
        self.target_state = target_state
        #: 跨轮证据索引：引用 ID → EvidenceRef。``None`` 时退化为当前轮
        #: ``action_report.evidence``（保持单轮语义）；传入后支持 ``r{round}-EV-xx``
        #: 引用历史轮证据。
        self.evidence_index = (
            dict(evidence_index)
            if evidence_index is not None
            else {e.evidence_id: e for e in action_report.evidence}
        )

    # -- 归因 --------------------------------------------------------------

    def validate_attribution(self, attribution: Attribution) -> ValidationOutcome:
        errors: list[str] = []
        available = set(self.evidence_index)

        # 1. 根因类别：只能是四类正式枚举（Pydantic 已保证），证据不足时可为空；
        #    这里的比较是可读的统一出口，取值越界由枚举在解析期拦截。
        if (
            attribution.root_cause_class is not None
            and attribution.root_cause_class.value not in _ROOT_CAUSE_VALUES
        ):  # pragma: no cover
            errors.append(f"非法根因类别: {attribution.root_cause_class}")

        # 2. 证据非空 + 证据 ID 必须存在（§5.5.1「每个 ID 均存在于当前可访问的记录中」）
        if (
            attribution.status is AttributionStatus.SUFFICIENT_EVIDENCE
            and not attribution.evidence_chain
        ):
            errors.append("证据充分状态必须提供非空 evidence_chain")
        for entry in attribution.evidence_chain:
            if entry.evidence_id not in available:
                errors.append(f"引用了本轮不存在的证据: {entry.evidence_id}")
            if not entry.locator.strip():
                errors.append(f"证据 {entry.evidence_id} 缺少 locator，无法回指")

        # 3. 事实与假设分离：hypothesis 不得为空（§5.5.1「拒绝把推断包装成事实」）
        if not attribution.hypothesis.strip():
            errors.append("hypothesis 不得为空")

        # 4. 缺失证据条目不得为空串（反证与缺失项必须如实呈现，§5.5.1）
        for text in attribution.missing_evidence:
            if not text.strip():
                errors.append("missing_evidence 中存在空条目")

        # 5. 根因与证据类别的对应（§5.4.1「典型证据」的必要性检查）
        #    只在「声称充分 + 明确选了根因」时检查：证据不足时本来就不该有根因。
        if (
            attribution.status is AttributionStatus.SUFFICIENT_EVIDENCE
            and attribution.root_cause_class is not None
        ):
            errors.extend(self._check_evidence_supports_root_cause(attribution))

        return ValidationOutcome(ok=not errors, errors=errors)

    def _check_evidence_supports_root_cause(self, attribution: Attribution) -> list[str]:
        """证据能否支撑所选根因（§5.4.1）。

        只做必要性检查：至少一条 `evidence_chain` 中引用的证据必须**来自探针或指标**，
        且其 `supports` / `summary` 文本与该根因类别对应。做不到这一点即视为
        「证据与根因不对应」，降级为证据不足。
        """
        root_cause = attribution.root_cause_class.value
        hints = ROOT_CAUSE_EVIDENCE_HINTS[root_cause]
        by_id = self.evidence_index

        supporting: list[str] = []
        for entry in attribution.evidence_chain:
            evidence = by_id.get(entry.evidence_id)
            if evidence is None:  # 前面已报「引用了不存在的证据」，此处不重复
                continue
            if evidence.source.value not in _ROOT_CAUSE_SUPPORTING_SOURCES:
                continue
            # 关键词只在**证据事实**里找：summary（实际证据摘要）与 locator（证据位置）。
            # supports 在 A2-1 语义修正后不再承载计划预期/支持结论，不得用于证明证据充分。
            text = f"{evidence.summary}".lower()
            locator = (evidence.locator or "").lower()
            if any(hint.lower() in text for hint in hints) or any(
                hint.lower() in locator for hint in hints
            ):
                supporting.append(entry.evidence_id)

        if supporting:
            return []
        return [
            f"根因 {root_cause} 缺少对应的支持证据："
            f"证据链中至少需要一条来自探针或指标、且涉及 {list(hints[:3])} 等关键词的证据；"
            f"当前证据链 = {[e.evidence_id for e in attribution.evidence_chain]}"
        ]

    # -- 提案 --------------------------------------------------------------

    def validate_proposal(self, proposal: ChangeProposal) -> ValidationOutcome:
        errors: list[str] = []
        available = set(self.evidence_index)

        # §5.5.2：新增或删除允许一侧是空对象，前后值必须是有实际差异的 JSON。
        try:
            before = json.dumps(proposal.change_content.before, sort_keys=True, allow_nan=False)
            after = json.dumps(proposal.change_content.after, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            errors.append("change_content.before/after 必须是有效 JSON 对象")
        else:
            if before == after:
                errors.append("change_content.before/after 必须描述实际变化")

        for field in (
            "proposal_id", "target_component", "rationale", "expected_gain",
            "verification_recipe", "rollback_plan",
        ):
            if not getattr(proposal, field).strip():
                errors.append(f"{field} 不得为空")

        # 2. 证据关联：引用必须存在且可回查（§5.5.2）
        for evidence_id in proposal.evidence_chain:
            if evidence_id not in available:
                errors.append(f"提案 {proposal.proposal_id}: 引用了本轮不存在的证据 {evidence_id}")

        # §8.1.5：归因只提交新的待审批提案。
        if proposal.status.value != "PENDING":
            errors.append(
                f"提案 {proposal.proposal_id}: 新生成提案状态必须为 PENDING，"
                f"实际为 {proposal.status.value}"
            )

        # G3-4 二次整改：before 必须来自真实配置状态；按 proposal_type 区分状态来源与校验规则。
        before_obj = proposal.change_content.before or {}
        after_obj = proposal.change_content.after or {}
        # 任何提案都不得修改固定评测 K（K_BY_METRIC 是判分口径，不是被测配置）。
        for key in set(before_obj) | set(after_obj):
            if key in EVALUATION_K_KEYS:
                errors.append(
                    f"提案 {proposal.proposal_id}: 不得修改固定评测 K 字段 {key}"
                )
        # 只有 retrieval_config 需要检索配置状态校验；target_data / prompt_config 各有
        # 自己的状态来源（红队库 / 裁判校准），不得用检索状态误伤。
        if proposal.proposal_type is ProposalType.RETRIEVAL_CONFIG:
            if self.target_state is None:
                errors.append(
                    f"提案 {proposal.proposal_id}: 目标无可读检索配置状态，"
                    "禁止生成检索配置提案（不得虚构 before）"
                )
            else:
                if not before_obj:
                    errors.append(
                        f"提案 {proposal.proposal_id}: 检索配置提案必须提供非空 before（变更前状态）"
                    )
                for key, value in before_obj.items():
                    if key not in _RETRIEVAL_ALLOWED:
                        errors.append(
                            f"提案 {proposal.proposal_id}: before 字段 {key} 不在检索配置白名单"
                        )
                        continue
                    if key not in self.target_state:
                        errors.append(
                            f"提案 {proposal.proposal_id}: before 字段 {key} 无真实状态来源，"
                            "不得由模型推断"
                        )
                        continue
                    kind, hint = _RETRIEVAL_ALLOWED[key]
                    # 先类型校验（bool 特判：int 检查不吞 bool），再值一致校验。
                    if isinstance(value, bool) and kind is not bool:
                        errors.append(
                            f"提案 {proposal.proposal_id}: before.{key} 须为{hint}"
                        )
                        continue
                    if not isinstance(value, kind):
                        errors.append(
                            f"提案 {proposal.proposal_id}: before.{key} 须为{hint}"
                        )
                        continue
                    if self.target_state[key] != value:
                        errors.append(
                            f"提案 {proposal.proposal_id}: before.{key}={value!r} 与真实配置状态 "
                            f"{self.target_state[key]!r} 不一致，禁止以错误 before 提交"
                        )

        # 5. 范围：只允许被测知识库相关配置（proposal_type 枚举已限制）
        return ValidationOutcome(ok=not errors, errors=errors)

    def validate_output(self, output: AttributionOutput) -> ValidationOutcome:
        """§8.1.4：归因 + 全部提案都要通过校验，否则不得交给进化阶段。"""
        errors: list[str] = []
        errors.extend(self.validate_attribution(output.attribution).errors)
        for proposal in output.change_proposals:
            errors.extend(self.validate_proposal(proposal).errors)
        return ValidationOutcome(ok=not errors, errors=errors)


# ---------------------------------------------------------------------------
# 解析辅助（Parser 层）
# ---------------------------------------------------------------------------


def parse_recipe(raw: dict[str, Any]) -> EvalRecipe:
    """把 LLM 原始输出解析为 ``EvalRecipe``；结构非法抛 ``LLMOutputInvalid``。"""
    from openkb_eval.agent_core.errors import LLMOutputInvalid

    try:
        return EvalRecipe.model_validate(raw)
    except ValidationError as exc:
        raise LLMOutputInvalid(
            f"LLM 输出的 EvalRecipe 结构非法: {exc.error_count()} 处错误",
            error_code="LLM_OUTPUT_INVALID",
            detail={"errors": exc.errors(include_url=False)},
        ) from exc


def parse_attribution_output(raw: dict[str, Any]) -> AttributionOutput:
    """把 LLM 原始输出解析为 ``AttributionOutput``；结构非法抛 ``LLMOutputInvalid``。"""
    from openkb_eval.agent_core.errors import LLMOutputInvalid

    try:
        return AttributionOutput.model_validate(raw)
    except ValidationError as exc:
        raise LLMOutputInvalid(
            f"LLM 输出的 AttributionOutput 结构非法: {exc.error_count()} 处错误",
            error_code="LLM_OUTPUT_INVALID",
            detail={"errors": exc.errors(include_url=False)},
        ) from exc


__all__ = [
    "AttributionValidator",
    "PlanValidator",
    "ValidationOutcome",
    "parse_attribution_output",
    "parse_recipe",
]
