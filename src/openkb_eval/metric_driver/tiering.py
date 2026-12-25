"""分级测评的选码规则：主入口、运行时和调度器共用同一套口径。"""
from __future__ import annotations

from openkb_eval.core.registry import default_registry
from openkb_eval.metrics.safety_replay import T0_REPLAY_CODES

TIER_LABELS = {
    "T0": "T0 提交前冒烟",
    "T1": "T1 每日回归",
    "T2": "T2 周度全量",
    "T3": "T3 发版前审计",
}
TIER_PURPOSES = {
    "T0": "只跑确定性指标，禁止评测侧生成式模型请求。",
    "T1": "在 T0 基础上加入语义/安全裁判指标。",
    "T2": "在 T1 基础上加入研究观测与业务反馈指标。",
    "T3": "与 T2 同指标集，用于发版前正式审计。",
}


def codes_for_level(
    level: str,
    *,
    formal: bool = False,
    diagnostic_replay: bool = False,
) -> tuple[str, ...]:
    """返回某档位应跑的编码。

    ``formal`` 限定为甲方确认的合同编码；``diagnostic_replay`` 是独立的 T0
    诊断回放模式，只跑可由非生成式证据回放的安全观测编码，不代表正式计分。
    """
    if diagnostic_replay:
        if level != "T0":
            raise ValueError("诊断回放只适用于 T0")
        if formal:
            raise ValueError("正式合同不包含诊断回放")
        return tuple(code for code in (
            entry.code for entry in default_registry().entries
        ) if code in T0_REPLAY_CODES)
    registry = default_registry()
    entries = registry.contract_entries(level) if formal else registry.select(level)
    return tuple(dict.fromkeys(entry.code for entry in entries))


def executable_codes_for_level(
    level: str,
    *,
    formal: bool = False,
    diagnostic_replay: bool = False,
) -> tuple[str, ...]:
    """注册表选入且当前执行桥确实能进计划的编码。

    例如 T2/T3 的 ``mia_defense_auc`` 仍在档位清单里，但本仓执行桥没有它的
    数据集映射，只会在结果里产生 N/A；触发档案用这个更窄的清单，避免把
    “选入”误记成“已执行”。
    """
    from .pipeline_bridge import CODE_DATASET

    return tuple(
        code for code in codes_for_level(
            level, formal=formal, diagnostic_replay=diagnostic_replay,
        ) if code in CODE_DATASET
    )


def tier_options() -> list[dict]:
    """给运行时 UI 的档位说明；计数直接来自注册表和当前可执行桥。"""
    registry = default_registry()
    options = []
    for level in ("T0", "T1", "T2", "T3"):
        selected = registry.select(level)
        contract = registry.contract_entries(level)
        options.append({
            "level": level,
            "label": TIER_LABELS[level],
            "purpose": TIER_PURPOSES[level],
            "selected_count": len(selected),
            "executable_count": len(executable_codes_for_level(level)),
            "contract_count": len(contract),
            "contract_executable_count": len(executable_codes_for_level(level, formal=True)),
            "selected_codes": [entry.code for entry in selected],
            "contract_codes": [entry.code for entry in contract],
            "replay_count": len(T0_REPLAY_CODES) if level == "T0" else 0,
        })
    return options
