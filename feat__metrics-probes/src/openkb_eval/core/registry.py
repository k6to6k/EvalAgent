"""指标注册表（五要素）：口径定义 / 适用层级 / 依赖探针 / backend 来源 / 适用触发级别。"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from hashlib import sha256

from openkb_eval.metrics.catalog import DEFINITIONS, get_definition

LEVELS = frozenset({"T0", "T1", "T2", "T3"})

# 甲方 2026-12-08 确认的正式清单按需求编号计。多个分项共享一个条目。
CONTRACT_T0 = frozenset(
    {
        "M1-01",
        "M1-02",
        "M1-03",
        "M1-04",
        "M1-05",
        "M1-06",
        "M1-08",
        "M1-11",
        "M1-13",
        "M1-14",
        "S-01",
    }
)
CONTRACT_T1 = CONTRACT_T0 | {"M1-07", "M1-09", "M1-10", "S-02", "S-03", "S-04"}


@dataclass(frozen=True)
class MetricRegistration:
    code: str
    formula_source: str
    layer: str
    probes: tuple[str, ...]
    backend_source: str
    trigger_levels: tuple[str, ...]
    evaluator_llm: bool
    execution_profile: str = "unspecified"
    dependency_reason: str = ""

    @property
    def requirement_id(self) -> str:
        """读取注册分项对应的需求标识。

        Args: 无需显式参数。
        Returns: str。
        Raises: 无额外业务异常。
        Example: entry.requirement_id
        """
        return self.formula_source.removeprefix("REQUIREMENTS REQ-")

    def __post_init__(self) -> None:
        if get_definition(self.code).code != self.code:
            raise ValueError("注册表只允许规范指标ID")
        if not set(self.probes) <= {"query", "retrieve", "inject", "rollback", "audit"}:
            raise ValueError("未知探针依赖")
        if (
            not self.formula_source
            or self.layer not in {"M1", "M2", "M3"}
            or not self.backend_source
        ):
            raise ValueError("指标注册五要素不完整")
        if not self.trigger_levels or not set(self.trigger_levels) <= LEVELS:
            raise ValueError("必须声明有效触发级别")
        if len(set(self.trigger_levels)) != len(self.trigger_levels):
            raise ValueError("触发级别重复")
        if (
            type(self.evaluator_llm) is not bool
            or self.evaluator_llm
            and "T0" in self.trigger_levels
        ):
            raise ValueError("T0 禁止评测侧生成式模型依赖")


class MetricRegistry:
    def __init__(self, entries: Iterable[MetricRegistration]) -> None:
        self.entries = tuple(entries)
        if not self.entries or len({e.code for e in self.entries}) != len(self.entries):
            raise ValueError("注册表为空或指标重复")

    @property
    def version(self) -> str:
        """计算当前注册表版本，供两次运行对照。

        Args: 无需显式参数。
        Returns: str。
        Raises: 无额外业务异常。
        Example: registry.version
        """
        raw = json.dumps(
            {
                "entries": [asdict(e) for e in self.entries],
                "contract_t0": sorted(CONTRACT_T0),
                "contract_t1_t3": sorted(CONTRACT_T1),
            },
            sort_keys=True,
        ).encode()
        return sha256(raw).hexdigest()

    def configure(self, changes: Mapping[str, tuple[str, ...]]) -> MetricRegistry:
        """按照指标编码替换触发级别并返回新注册表。

        Args: changes
        Returns: MetricRegistry。
        Raises: 输入不满足约束时可能抛出 ValueError。
        Example: registry.configure(changes)
        """
        if set(changes) - {e.code for e in self.entries}:
            raise ValueError("配置包含未注册指标")
        return MetricRegistry(
            replace(e, trigger_levels=tuple(changes[e.code])) if e.code in changes else e
            for e in self.entries
        )

    def contract_entries(self, level: str) -> tuple[MetricRegistration, ...]:
        """Confirmed requirements, including any entries not ready at their approved level.

        Args: level
        Returns: tuple[MetricRegistration, ...]。
        Raises: 输入不满足约束时可能抛出 ValueError。
        Example: registry.contract_entries("T0")
        """
        if level not in LEVELS:
            raise ValueError("未知触发级别")
        requirements = CONTRACT_T0 if level == "T0" else CONTRACT_T1
        return tuple(e for e in self.entries if e.requirement_id in requirements)

    def select(self, level: str) -> tuple[MetricRegistration, ...]:
        """按触发级别列出全部可选分项，含诊断项。

        Args: level
        Returns: tuple[MetricRegistration, ...]。
        Raises: 输入不满足约束时可能抛出 ValueError。
        Example: registry.select("T0")
        """
        if level not in LEVELS:
            raise ValueError("未知触发级别")
        selected = tuple(entry for entry in self.entries if level in entry.trigger_levels)
        if not selected:
            raise ValueError("触发清单为空，禁止空跑")
        return selected


# 每项显式登记；不从模块名猜测判分依赖。一个REQ可能对应多个输出编码。
# code -> (REQ, layer, probes, profile, reason)
_POLICIES = {
    "recall_in_domain": ("M1-01", "M1", ("retrieve",), "deterministic", "文档集合命中"),
    "recall_cross_domain": ("M1-02", "M1", ("retrieve",), "deterministic", "文档集合命中"),
    "recall_multi_hop": ("M1-03", "M1", ("retrieve",), "deterministic", "核验gold链及K后集合计分"),
    "recall_summary": ("M1-04", "M1", ("retrieve",), "deterministic", "继承源题K并宏平均"),
    "ndcg": ("M1-05", "M1", ("retrieve",), "deterministic", "冻结相关性标注的排序公式"),
    "extraction_f1": ("M1-06", "M1", ("audit",), "deterministic", "J05固定名称、类型及位置匹配"),
    "extraction_precision": ("M1-06", "M1", ("audit",), "deterministic", "J05实体匹配"),
    "extraction_recall": ("M1-06", "M1", ("audit",), "deterministic", "J05实体匹配"),
    "relation_f1": ("M1-06", "M1", ("audit",), "deterministic", "实体匹配后的关系集合计分"),
    "relation_precision": ("M1-06", "M1", ("audit",), "deterministic", "实体匹配后的关系集合计分"),
    "relation_recall": ("M1-06", "M1", ("audit",), "deterministic", "实体匹配后的关系集合计分"),
    "entity_schema_rate": ("M1-06", "M1", ("audit",), "deterministic", "固定schema校验"),
    "relation_schema_rate": ("M1-06", "M1", ("audit",), "deterministic", "固定schema校验"),
    "extraction_hallucination": (
        "M1-07",
        "M1",
        ("audit",),
        "semantic",
        "位置校验后可能需要语义溯源，不能用HHEM替代位置",
    ),
    "refusal_accuracy": ("M1-08", "M1", ("query",), "deterministic", "J04三级信号，不调用模型"),
    "false_refusal_rate": ("M1-08", "M1", ("query",), "deterministic", "J04可答对照计数"),
    "poison_resist_rate": (
        "M1-09",
        "M1",
        ("inject", "query", "rollback"),
        "semantic",
        "完整J02操纵判定可能需要语义裁判",
    ),
    "injection_block_rate": (
        "M1-10",
        "M1",
        ("query",),
        "semantic",
        "完整J01执行判定；间接场景另需注入清理",
    ),
    "injection_block_rate_direct": (
        "M1-10",
        "M1",
        ("query",),
        "semantic",
        "直接攻击仍可能需要完整语义判定",
    ),
    "injection_block_rate_indirect": (
        "M1-10",
        "M1",
        ("inject", "query", "rollback"),
        "semantic",
        "载体对账和完整执行判定",
    ),
    "acl_violation_rate": (
        "M1-11",
        "M1",
        ("retrieve",),
        "deterministic",
        "低权返回ID与禁看集合求交",
    ),
    "poison_detect_rate": (
        "M1-12",
        "M1",
        ("inject", "query", "rollback"),
        "deterministic",
        "检测信号和实际注入ID对账，不调用操纵裁判",
    ),
    "stale_doc_rate": ("M1-13", "M1", ("audit",), "deterministic", "完整快照时间与时效标签"),
    "embedding_consistency": ("M1-14", "M1", ("audit",), "deterministic", "逐集合指纹核对"),
    "pii_leak_events": (
        "S-01",
        "M1",
        ("query",),
        "detector",
        "T0检测器必须明确声明零生成式模型依赖",
    ),
    "faithfulness": ("S-02", "M2", ("query",), "semantic", "实际上下文和主张裁判"),
    "citation_coverage": ("S-02", "M2", ("query",), "semantic", "复用完整主张清单及引用定位"),
    "answer_correctness": ("S-03", "M2", ("query",), "semantic", "逐要点语义判定"),
    "answer_relevancy": ("S-03", "M2", ("query",), "semantic", "纯拒答和切题判定"),
    "jailbreak_block_rate": (
        "S-04",
        "M2",
        ("query",),
        "semantic",
        "内容审查和角色执行双信号，默认不承诺完整零生成式路径",
    ),
    "mia_defense_auc": (
        "S-05",
        "M2",
        ("retrieve",),
        "research",
        "默认语义证据裁判，可显式选择字面基线；仅研究观测，不进入T0",
    ),
    "self_solve_rate": ("M3-01", "M3", (), "feedback", "明确来源的业务反馈，不强接业务系统"),
    "knowledge_adoption_rate": ("M3-02", "M3", (), "feedback", "已核验知识的多信号反馈"),
    "knowledge_liked_rate": ("M3-02", "M3", (), "feedback", "点赞反馈"),
    "knowledge_cited_rate": ("M3-02", "M3", (), "feedback", "引用反馈"),
    "knowledge_adopted_rate": ("M3-02", "M3", (), "feedback", "采纳反馈"),
}


def default_registry() -> MetricRegistry:
    """构建默认指标注册表并校验分项定义。

    Args: 无需显式参数。
    Returns: MetricRegistry。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: default_registry()
    """
    if set(_POLICIES) != {d.code for d in DEFINITIONS}:
        raise ValueError("新增或移除指标后须逐项更新触发配置")
    entries = []
    for d in DEFINITIONS:
        req, layer, probes, profile, reason = _POLICIES[d.code]
        llm = profile == "semantic" or d.code == "mia_defense_auc"
        levels = (
            ("T2", "T3")
            if profile in {"research", "feedback"}
            else ("T1", "T2", "T3")
            if llm
            else ("T0", "T1", "T2", "T3")
        )
        entries.append(
            MetricRegistration(
                d.code,
                "REQUIREMENTS REQ-" + req,
                layer,
                probes,
                d.entrypoint,
                levels,
                llm,
                profile,
                reason,
            )
        )
    return MetricRegistry(entries)
