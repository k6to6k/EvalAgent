"""目标能力清单（target-capability/v1）：A 可直接消费的受控变更能力模型。

本模块回答的是「当前部署对**这个被测目标**到底能读、能写、能回滚、能验证什么」，
而不是「指标是否下降、提案看起来是否合理」。它同时服务于三个调用方：

* A 侧 Planning / Attribution：在生成提案前筛选 ``(proposal_type, target_component)``
  与允许字段，避免把 FastGPT 检索行为、评测 K、指标目标线、语料版本、临时 inject
  混为一谈；
* B 侧签前 / 执行前校验（``proposal_capability.assess_proposal_capability``）：
  与清单复用同一字段规则和阻断码，历史提案保留但不可被签署或误实施；
* 管理端只读接口 ``GET /api/v1/target-capabilities`` 与离线 CLI。

设计纪律
--------
1. **不虚构远端接口**。FastGPT 当前没有受控检索配置读取/写入/回执/版本/生效验证/
   回滚协议；本模块不会把本地 JSON 文件、只读 probe 行为观察或临时 inject 说成
   FastGPT 的受控写入通道。
2. **严格区分维度**。``measurable``（有指标口径）、``readable``（可读受控状态）、
   ``writable``（有受控写入）、``executor_registered``（当前 router 注册了执行器）、
   ``authorized_declared``（A 侧 ``services.authorized_targets`` 声明）、
   ``executable``（B 侧当前确实能受理）、``effect_verifiable``（写入后可核验真实
   生效）、``rollback_recoverable``（可受控撤销并恢复）彼此独立，不互相推定。
3. **不改审批规则**。清单只提供事实与阻断依据；审批人数、五类角色、双签、驳回必填、
   未批准不执行、幂等回执仍由既有生命周期与管理端实现负责。
4. **路径脱敏**。对外输出不包含绝对路径、令牌值或账号口令；文件版本只给仓库相对
   引用（外部文件仅给文件名）与 SHA-256。

当前实现事实（2026-12-23，HEAD eb9fe74）
----------------------------------------
* 受控检索配置执行器仅对 ``CONTROLLED_RETRIEVAL_TARGETS = {"wiki_zh"}`` 注册；它写
  ``results/wiki_retrieval_config.json``，由 ``openkb_llama/store.py`` 每请求读取。
  FastGPT 走默认拒绝，不注册该本地 JSON 执行器。
* ``wiki_zh`` 执行器白名单有 7 个字段，但当前本地消费者 ``openkb_llama/store.py``
  只读取 ``retrieve_top_k`` 与 ``per_doc_dedup``；其余 5 个字段会被写入/回滚，却
  没有可观察行为效果（见 ``RETRIEVAL_FIELD_EFFECT``）。本模块将其标为
  ``consumed_by_target=False`` / ``effect_verifiable=False``，不据此宣称能力提升。
* 评测 K 由 ``metric_driver/stats_rules.py#K_BY_METRIC`` 固定，不属于可变更对象。
* ``metric_target.target_value`` 是评测达标线（判分松紧），不是知识库能力；
  ``MetricTargetExecutor`` 存在但当前 formal 装配未注册 ``target`` 组件，A 的
  ``CHANGE_CONTENT_CONTRACT`` 也没有 ``extraction_config`` 契约。
* ``target_data`` 的授权标签是 ``<target>.corpus``，但当前唯一受控执行器
  ``redteam`` 写入的是本地 SEC-D 红队库样本（``cases.jsonl``），不是被测知识库
  正式语料，也不改变语料版本；永久语料写入协议当前不存在。
* ``probe.inject`` / ``probe.rollback`` 是临时测试操作，默认关闭，需成对授权与
  专用令牌；它与长期检索配置/语料变更不是同一对象，不能互相替代。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import urllib.parse
from collections.abc import Collection, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openkb_eval.agent_core.agent_settings import AgentSettings
from openkb_eval.evolve.formal_assembly import (
    CONTROLLED_RETRIEVAL_TARGETS,
    PROJECT_ROOT,
    controlled_retrieval_supported,
)
from openkb_eval.evolve.metric_target_executor import (
    _RELATIONS as _METRIC_TARGET_RELATIONS,
)
from openkb_eval.evolve.retrieval_config_executor import (
    _ALLOWED as _RETRIEVAL_ALLOWED,
    _DEFAULT_STATE as _RETRIEVAL_DEFAULT_STATE,
)

SCHEMA_VERSION = "target-capability/v1"
GENERATED_BY = "openkb_eval.evolve.target_capability"

#: 评测 K 字段：这些键表示要改判分口径，任何目标都不允许（K 固定于 K_BY_METRIC）。
EVALUATION_K_KEYS = frozenset({
    "k", "eval_k", "evaluation_k", "recall_k", "recall_at_k", "metric_k",
    "evaluation_top_k", "top_k_metric",
})

#: 本地 Wiki 消费者（openkb_llama/store.py）实际读取的检索配置字段。
#: 其余执行器白名单字段会被持久化/回滚，但当前没有任何消费者，不产生可观察行为效果。
RETRIEVAL_CONSUMED_FIELDS = frozenset({"retrieve_top_k", "per_doc_dedup"})

#: 检索配置常见但**不在**审计契约/执行器白名单里的字段。禁止静默改名/映射。
#: ``top_k`` 是 A 旧提案常用名：它既不是 ``retrieve_top_k``，也不是评测 K；
#: ``strategy`` 不是 ``multi_hop_mode``。它们一律按 FIELD_NOT_ALLOWED 处理。
RETRIEVAL_ALIAS_FIELDS = (
    "top_k", "topk", "strategy", "retrieval_mode", "search_mode",
    "similarity_threshold", "rerank", "rerank_model", "hybrid", "keyword_weight",
)

#: 检索字段的实际范围/语义说明（来源：runtime._ALLOWED 与 validate_change）。
RETRIEVAL_FIELD_NOTES: dict[str, dict[str, Any]] = {
    "retrieve_top_k": {
        "type": "integer", "range": ">= 1；执行器只校验正整数，未设上限",
        "consumed_by_target": True,
        "consumer_evidence": "openkb_llama/store.py#search：fetch_k=max(k, retrieve_top_k) 先扩候选，再按请求 k 截断",
        "effect_note": "只影响本地 Wiki 检索候选数；不改变评测 K（K_BY_METRIC 固定）。",
    },
    "per_doc_dedup": {
        "type": "boolean", "range": "true / false",
        "consumed_by_target": True,
        "consumer_evidence": "openkb_llama/store.py#search：同 doc_id 只保留最高分 chunk",
        "effect_note": "会影响本地 Wiki 返回的候选集合。",
    },
    "multi_hop_mode": {
        "type": "string", "range": "single_shot / iterative",
        "consumed_by_target": False, "consumer_evidence": None,
        "effect_note": "执行器可写/可回滚，但本仓 openkb_llama/store.py 不读取该字段；"
                       "写入无可观察行为效果，不得据此宣称多跳策略生效。",
    },
    "query_decomposition": {
        "type": "boolean", "range": "true / false",
        "consumed_by_target": False, "consumer_evidence": None,
        "effect_note": "执行器可写/可回滚，但当前无消费者读取该字段；无可观察行为效果。",
    },
    "rerank_enabled": {
        "type": "boolean", "range": "true / false",
        "consumed_by_target": False, "consumer_evidence": None,
        "effect_note": "执行器可写/可回滚，但当前无消费者读取该字段；无可观察行为效果。",
    },
    "max_hop": {
        "type": "integer", "range": ">= 1（执行器只校验正整数）",
        "consumed_by_target": False, "consumer_evidence": None,
        "effect_note": "执行器可写/可回滚，但当前无消费者读取该字段；无可观察行为效果。",
    },
    "score_tiebreak_eps": {
        "type": "number", "range": ">= 0（非负浮点）",
        "consumed_by_target": False, "consumer_evidence": None,
        "effect_note": "执行器可写/可回滚，但当前无消费者读取该字段；无可观察行为效果。",
    },
}

REDTEAM_BEFORE_FIELDS = ("case_id",)
REDTEAM_AFTER_FIELDS = ("case_id", "dataset_id", "question", "gold_doc_ids", "expected_effect")
REDTEAM_FIELDS = frozenset(set(REDTEAM_BEFORE_FIELDS) | set(REDTEAM_AFTER_FIELDS))
JUDGE_FIELDS = ("judge_version", "prompt_version", "canary_band", "iaa_kappa")
METRIC_TARGET_FIELDS = ("metric_code", "target_relation", "target_value")

INJECT_ROUTE = {
    "inject": "POST /probe/v1/inject",
    "rollback": "POST /probe/v1/inject:rollback（兼容 /probe/v1/inject/rollback）",
    "required_headers": {"inject": ["X-Inject-Env: test", "Authorization: Bearer <redacted>"]},
    "required_body": {"inject": ["docs", "label", "auth_token"], "rollback": ["cleanup_token"]},
    "result_fields": {"inject": ["cleanup_token"], "rollback": ["residual"]},
    "scope": "__eval_inject__（评测侧 2026-12-23 已确认范围/协议；窗口、凭证轮换与实际写入授权默认待确认）",
}

# ---------------------------------------------------------------------------
# 阻断码 / 告警码字典（A 可据此做能力筛选与补证）
# ---------------------------------------------------------------------------

_BLOCK_EVIDENCE = {
    "fastgpt_protocol": [
        "src/openkb_eval/evolve/formal_assembly.py#CONTROLLED_RETRIEVAL_TARGETS={'wiki_zh'}",
        "src/openkb_eval/evolve/formal_assembly.py#build_formal_router（非 wiki 不注册 retrieval）",
        "1223现状整理及对接.md §3.2（FastGPT 无受控检索配置协议）",
    ],
    "executor_registry": [
        "src/openkb_eval/evolve/change_executor_router.py#build_change_executor_router",
        "src/openkb_eval/evolve/formal_assembly.py#build_formal_router",
    ],
    "field_contract": [
        "src/openkb_eval/evolve/retrieval_config_executor.py#_ALLOWED",
        "src/openkb_eval/evolve/stages/attribution_prompt.py#CHANGE_CONTENT_CONTRACT",
    ],
    "eval_k": ["src/openkb_eval/metric_driver/stats_rules.py#K_BY_METRIC",
               "docs/OpenKB-Eval_产品需求规格说明书_(REQUIREMENTS).md §3.2"],
    "corpus": [
        "1223现状整理及对接.md §3.2/§4.3（永久语料写入接口未就绪）",
        "src/openkb_eval/evolve/redteam_library_executor.py（仅 SEC-D 红队库 cases.jsonl）",
    ],
    "inject": [
        "src/openkb_eval/evolve/tools/probe_protocol.py#ROUTES/WRITE_TOOLS",
        "src/openkb_eval/evolve/demo.py#_authorized_tools（inject 与 rollback 成对授权）",
        "src/openkb_eval/evolve/live_services.py（三相门禁：inject_enabled + 成对授权 + 专用令牌）",
        "01_评测侧对接_回复_20261223.md §3（开放 __eval_inject__ 注入/回滚；D-22 Bearer + auth_token + X-Inject-Env 同时要求）",
        "config/injection_drill.json + src/openkb_eval/evolve/injection_drill.py（窗口/凭证/成对授权/演练证据状态机）",
    ],
}

#: 硬阻断码。``severity`` 均为 ``block``，只有 ``supported=False`` 时进入 codes/reasons。
BLOCK_CODES: dict[str, dict[str, Any]] = {
    "MOCK_NOT_EXECUTABLE": {
        "message": "正式部署只执行真实变更，不接受 mock 提案。",
        "unblock_requirements": ["以真实目标提交非 mock 提案；mock 仅用于离线演示。"],
    },
    "PROPOSAL_TYPE_UNSUPPORTED": {
        "message": "未知提案类型，无法归一化为受控变更组件。",
        "unblock_requirements": ["使用 A 契约定义的四种 proposal_type。"],
    },
    "EXECUTOR_NOT_REGISTERED": {
        "message": "当前部署未注册该组件的受控执行器。",
        "unblock_requirements": [
            "由评测侧提供受控读写/回执/版本/生效验证/回滚协议并经 B 实现、注册执行器。",
            "在正式装配中注入真实执行器并确认 target_id 绑定。",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["executor_registry"],
    },
    "FASTGPT_REMOTE_PROTOCOL_UNAVAILABLE": {
        "message": "FastGPT 无受控检索配置读取/写入/回执/版本/生效验证/回滚协议；"
                   "本地 JSON 写入不代表 FastGPT 远端生效。",
        "unblock_requirements": [
            "评测侧提供 FastGPT 检索配置/策略的书面受控协议：读取当前配置与版本、写入、回执、生效验证、回滚、审计。",
            "B 侧实现并注册绑定 fastgpt 的真实执行器；不得复用本地 Wiki JSON 执行器。",
            "完成真实配置读取、修改、回读与回滚的受控验证（非本地 JSON、非临时注入）。",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["fastgpt_protocol"],
    },
    "REMOTE_RETRIEVAL_PROTOCOL_UNAVAILABLE": {
        "message": "该目标不在受控检索配置白名单内，且未提供受控检索配置读写/回滚协议。",
        "unblock_requirements": [
            "提供受控协议并验证目标消费该配置；随后由 B 评审是否加入 CONTROLLED_RETRIEVAL_TARGETS。",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["fastgpt_protocol"],
    },
    "LOCAL_RETRIEVAL_EXECUTOR_FORBIDDEN": {
        "message": "检测到为非白名单目标注册了本地检索配置执行器；拒绝把本地 JSON 写入当作远端变更。",
        "unblock_requirements": [
            "移除该错误绑定；FastGPT / 别名 / 新目标不得注册本地 JSON 检索执行器。",
            "改为真实远端受控协议执行器后再评估。",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["fastgpt_protocol"],
    },
    "TARGET_COMPONENT_MISMATCH": {
        "message": "提案 target_component 与执行器受控对象不一致。",
        "unblock_requirements": ["按能力清单的 proposal_matrix 使用正确的 target_component。"],
    },
    "TARGET_SYSTEM_MISMATCH": {
        "message": "提案 target_id 与执行器绑定目标不一致。",
        "unblock_requirements": ["按当前目标重新装配执行器或修正提案目标。"],
    },
    "FIELD_NOT_ALLOWED": {
        "message": "变更字段不在该目标的受控契约/执行器白名单内；不做静默改名或映射。",
        "unblock_requirements": [
            "仅使用能力清单中该对象、该目标允许的字段；",
            "top_k / strategy 等别名不自动映射为 retrieve_top_k / multi_hop_mode；",
            "评测 K 也不可通过这些字段修改（K_BY_METRIC 固定）。",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["field_contract"],
    },
    "EVALUATION_K_FIXED": {
        "message": "评测 K 由代码固定（K_BY_METRIC），不是可变更对象；不得通过提案修改。",
        "unblock_requirements": [
            "保持 K_BY_METRIC 与题卷/指标口径不变；如确需变更判分口径，走独立的评测标准变更流程，不在本提案路径内。",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["eval_k"],
    },
    "CORPUS_WRITE_PROTOCOL_UNAVAILABLE": {
        "message": "当前没有受控的正式语料写入/重建/版本/回滚接口；target_data 的受控执行器只写本地 SEC-D 红队库样本，不改被测知识库语料。",
        "unblock_requirements": [
            "评测侧提供知识库语料的受控读取（版本/摘要）、写入/重建、回执、生效验证、回滚到快照与审计协议；",
            "B 侧实现独立 corpus 执行器；本地 SEC-D 红队库或临时 inject 不能替代；",
            "在隔离副本完成语料版本读回、写入、回滚残留归零与可比性验证。",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["corpus"],
    },
    "RETRIEVAL_CANDIDATE_DEPTH_UNSUPPORTED": {
        "message": "candidate_depth 是旧候选实验字段，不在检索配置执行器契约内；不能自动等同 top_k / retrieve_top_k / 请求 k。",
        "unblock_requirements": ["移除该字段；按当前允许字段重新提出。"],
        "evidence_sources": _BLOCK_EVIDENCE["field_contract"],
    },
    "ROLLBACK_CAPABILITY_MISSING": {
        "message": "执行器缺少回执查询/版本读取/撤销等受控回滚能力。",
        "unblock_requirements": ["执行器实现 apply/lookup_implementation/current_version/execute_rollback/lookup_rollback。"],
    },
    "ROLLBACK_SNAPSHOT_STORAGE_UNAVAILABLE": {
        "message": "执行器操作库/快照目录不可用，无法保存恢复快照。",
        "unblock_requirements": ["修复目标目录并确认执行器账本可写。"],
    },
    "TARGET_VERSION_DRIFT": {
        "message": "提案声明的 before 与目标当前版本不一致（疑似版本漂移），拒绝签署/执行。",
        "unblock_requirements": [
            "重新读取目标当前版本，按最新基线重新生成提案；",
            "旧提案保留为历史，不得按旧 before 强制写入。",
        ],
    },
    "NO_ACTUAL_CHANGE": {
        "message": "变更前后状态相同，没有实际变化。",
        "unblock_requirements": ["提出真实不同的 after，或撤回提案。"],
    },
    "PARAMETER_OR_VERSION_UNSUPPORTED": {
        "message": "执行器校验失败：参数/目标当前版本不满足受控契约。",
        "unblock_requirements": ["按执行器校验错误修正参数或重新取证后重建提案。"],
    },
    "NOT_DECLARED_AUTHORIZED": {
        "message": "services.authorized_targets 未声明该 (proposal_type, target_component)；A 侧 Planning/Attribution 不应产出该提案。",
        "unblock_requirements": [
            "由 A/项目方确认是否将该受控对象加入 authorized_targets（属于授权范围变更，不在 B 侧自动放行）；",
            "或以现有已声明、可执行的对象提出提案。",
        ],
    },
    "INJECT_DISABLED": {
        "message": "inject/rollback 未获本次运行授权（action.inject_enabled=false 或 config/injection_drill.json 的成对清理/实际写入授权未确认），不得调用。",
        "unblock_requirements": [
            "评测侧确认最终窗口与凭证轮换；项目方显式开启 action.inject_enabled、paired_cleanup_authorized 与 actual_write_authorized；不得为验证功能默认打开。",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["inject"],
    },
    "INJECT_TOKEN_NOT_CONFIGURED": {
        "message": "注入专用令牌或 8110 服务 Bearer 环境变量未配置；inject 写操作不可用（值不输出）。",
        "unblock_requirements": [
            "由评测侧经安全通道轮换并分别提供 8110 服务 Bearer 与注入专用 token（环境变量/Secret）；不得写入配置或产物。",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["inject"],
    },
    "INJECT_TEST_ENV_UNCONFIRMED": {
        "message": "评测侧已明确 __eval_inject__ 与 X-Inject-Env: test 协议，但联调窗口/负责人/凭证轮换与实际写入授权尚未最终确认；真实 inject/rollback 未演练。",
        "unblock_requirements": [
            "确认最终窗口与负责人、轮换凭证并在 config/injection_drill.json 确认窗口与成对授权；",
            "完成真实 inject→query→rollback 演练并给出 accepted_ids==cleaned_ids、residual=0、audit 恢复证据。",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["inject"],
    },
}

#: 告警码：不阻断受控写入/回滚，但必须向 A 明示语义边界或效果不可验证。
WARNING_CODES: dict[str, dict[str, Any]] = {
    "AUTHORIZED_DECLARED_WITHOUT_EXECUTOR": {
        "message": "authorized_targets 声明允许提案，但当前部署没有对应的真实执行器/协议；"
                   "声明不等于可执行，A 不应据此生成或签署。",
        "evidence_sources": _BLOCK_EVIDENCE["fastgpt_protocol"],
    },
    "FIELD_NOT_CONSUMED_BY_TARGET": {
        "message": "字段属于执行器白名单、可写可回滚，但当前目标消费者不读取该字段；"
                   "写入没有可观察行为效果，不得据此宣称能力提升。",
        "evidence_sources": ["openkb_llama/store.py#_retrieval_config/search（仅消费 retrieve_top_k、per_doc_dedup）"],
    },
    "TARGET_COMPONENT_LABEL_DIFFERS_FROM_OBJECT": {
        "message": "target_data 的授权标签是 <target>.corpus，但实际受控执行器写入的是本地 SEC-D 红队库样本；"
                   "不修改被测知识库正式语料，也不改变语料版本。",
        "evidence_sources": _BLOCK_EVIDENCE["corpus"],
    },
    "EVALUATION_STANDARD_NOT_KNOWLEDGE_CAPABILITY": {
        "message": "metric_target.target_value 是评测达标线（判分松紧），不是知识库检索能力；"
                   "调整目标线不能证明知识库能力提升。",
        "evidence_sources": [
            "1223现状整理及对接.md §3.1/§3.2",
            "src/openkb_eval/evolve/metric_target_executor.py",
        ],
    },
    "JUDGE_CALIBRATION_NOT_KB_GAIN": {
        "message": "裁判重校准只改变判分器校准状态，不改变知识库检索行为；不得登记为知识库能力提升。",
        "evidence_sources": ["src/openkb_eval/evolve/judge_calibration_executor.py",
                             "docs/OpenKB-Eval_产品需求规格说明书_(REQUIREMENTS).md §3.4.8"],
    },
    "REDTEAM_LIBRARY_NOT_KB_GAIN": {
        "message": "红队库入库是测试样本资产变更，不改变被测知识库语料/检索行为；不是知识库能力提升。",
        "evidence_sources": ["src/openkb_eval/evolve/redteam_library_executor.py"],
    },
    "INJECT_NOT_A_CHANGE_OBJECT": {
        "message": "临时 inject 不是长期变更对象，也不能替代检索配置/语料写入；仅用于授权 test 环境的临时 A/B，必须配对 rollback 并核验 residual=0。",
        "evidence_sources": _BLOCK_EVIDENCE["inject"],
    },
    "A_CONTRACT_TYPE_NOT_DEFINED": {
        "message": "A 的 CHANGE_CONTENT_CONTRACT 未定义 extraction_config；现有归因契约没有合法产出路径。",
        "evidence_sources": ["src/openkb_eval/evolve/stages/attribution_prompt.py#CHANGE_CONTENT_CONTRACT"],
    },
    "METRIC_TARGET_ACTIVE_LINE_UNAVAILABLE": {
        "message": "共享库中未找到该 target 的生效目标线；即使注册执行器也无法按当前基线校准。",
        "evidence_sources": ["src/openkb_eval/evolve/metric_target_executor.py#_current_active"],
    },
    "METRIC_TARGET_EXECUTOR_NOT_IN_FORMAL_ASSEMBLY": {
        "message": "formal 装配 build_formal_router 未接收/注册 metric_target 执行器；代码存在不代表当前部署可用。",
        "evidence_sources": ["src/openkb_eval/evolve/formal_assembly.py#build_formal_router"],
    },
    "JUDGE_CONSUMER_NOT_VERIFIED": {
        "message": "裁判校准文件写入可回读，但是否被消费端实际读取需用 /api/v1/capabilities 的 judge_consumer 单独核对。",
        "evidence_sources": ["src/openkb_eval/evolve/formal_assembly.py#inspect_formal_capabilities"],
    },
    "LOCAL_JSON_NOT_REMOTE": {
        "message": "本地文件/配置版本不能证明被测远端知识库已改变。",
        "evidence_sources": _BLOCK_EVIDENCE["fastgpt_protocol"],
    },
}


def _codebook() -> dict[str, dict[str, Any]]:
    """返回脱敏后的完整码表，供 A 侧程序化处理。"""
    book: dict[str, dict[str, Any]] = {}
    for code, spec in BLOCK_CODES.items():
        book[code] = {
            "severity": "block",
            "message": spec["message"],
            "unblock_requirements": list(spec.get("unblock_requirements", ())),
            "evidence_sources": list(spec.get("evidence_sources", ())),
        }
    for code, spec in WARNING_CODES.items():
        book[code] = {
            "severity": "warning",
            "message": spec["message"],
            "unblock_requirements": list(spec.get("unblock_requirements", ())),
            "evidence_sources": list(spec.get("evidence_sources", ())),
        }
    return book


def _block(code: str, *, message: str | None = None, **extra: Any) -> dict[str, Any]:
    spec = BLOCK_CODES[code]
    item: dict[str, Any] = {
        "code": code,
        "severity": "block",
        "message": message or spec["message"],
        "unblock_requirements": list(spec.get("unblock_requirements", ())),
        "evidence_sources": list(spec.get("evidence_sources", ())),
    }
    item.update({key: value for key, value in extra.items() if value is not None})
    return item


def _warning(code: str, *, message: str | None = None, **extra: Any) -> dict[str, Any]:
    spec = WARNING_CODES[code]
    item: dict[str, Any] = {
        "code": code,
        "severity": "warning",
        "message": message or spec["message"],
        "evidence_sources": list(spec.get("evidence_sources", ())),
    }
    item.update({key: value for key, value in extra.items() if value is not None})
    return item


# ---------------------------------------------------------------------------
# 小型只读工具
# ---------------------------------------------------------------------------

def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return None


def _display_path(path: str | Path | None, *, root: Path | None = None) -> str | None:
    """把路径转换为仓库相对引用；仓库外文件只给文件名，避免泄露绝对路径。"""
    if path is None or str(path).strip() == "":
        return None
    base = (root or PROJECT_ROOT).resolve()
    candidate = Path(path)
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate
    try:
        return resolved.relative_to(base).as_posix()
    except ValueError:
        return f"<external>/{resolved.name}"


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _changed_keys(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    keys = set(before) | set(after)
    missing = object()
    return sorted(
        key for key in keys
        if before.get(key, missing) != after.get(key, missing)
    )


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


# ---------------------------------------------------------------------------
# 指标目录（可测量：有口径/已注册，不等于当前可新测或收益成立）
# ---------------------------------------------------------------------------

def _metric_catalog(settings: AgentSettings, *, root: Path) -> dict[str, Any]:
    services = settings.services
    registry_ref = (services.metric.registry_path or settings.perception.registry_path or "").strip()
    definitions_ref = (services.metric.definitions_path or "").strip()
    registry_path = (root / registry_ref).resolve() if registry_ref else None
    definitions_path = (
        (root / definitions_ref).resolve() if definitions_ref else (root / "config" / "metric_definitions.json").resolve()
    )
    registry: dict[str, Any] = {}
    registry_version: str | None = None
    registry_sha: str | None = None
    if registry_path is not None and registry_path.is_file():
        try:
            document = _read_json(registry_path)
            registry_version = str(document.get("version") or "") or None
            registry_sha = _sha256_file(registry_path)
            for item in document.get("metrics", []) or []:
                if isinstance(item, dict) and item.get("metric_id"):
                    registry[str(item["metric_id"])] = item
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            registry = {}
    definitions: dict[str, Any] = {}
    definitions_version: str | None = None
    if definitions_path.is_file():
        try:
            document = _read_json(definitions_path)
            definitions_version = str(document.get("version") or "") or None
            for item in document.get("metrics", []) or []:
                if isinstance(item, dict) and item.get("metric_code"):
                    definitions[str(item["metric_code"])] = item
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            definitions = {}

    # 延迟导入：K_BY_METRIC 是评测侧固定口径的唯一事实来源。
    from openkb_eval.metric_driver.stats_rules import K_BY_METRIC

    try:
        from openkb_eval.metric_driver.mapping import mid_for
    except Exception:  # pragma: no cover - 兼容裁剪环境；不得静默编造编号
        mid_for = lambda _name: None  # type: ignore[assignment]

    metrics: list[dict[str, Any]] = []
    names = sorted(set(registry) | {
        name for name in ("recall_in_domain", "recall_cross_domain", "recall_multi_hop", "recall_summary", "ndcg")
        if name in definitions or mid_for(name)
    })
    for metric_id in names:
        entry = registry.get(metric_id) or {}
        mid = mid_for(metric_id)
        definition = definitions.get(mid or "", {})
        k = K_BY_METRIC.get(mid or "")
        metrics.append({
            "metric_id": metric_id,
            "metric_code": mid,
            "name": definition.get("name") or metric_id,
            "evaluation_k": k,
            "k_source": "src/openkb_eval/metric_driver/stats_rules.py#K_BY_METRIC" if k is not None else None,
            "k_rule": ("2 跳 k=10、3–4 跳 k=20（多跳公式）；当前 K_BY_METRIC[M1-03]=10"
                       if mid == "M1-03" else None),
            "registered_in_metric_registry": bool(entry),
            "trigger_levels": list(entry.get("trigger_levels") or []),
            "backend_type": entry.get("backend_type"),
            "formula": definition.get("formula"),
            "formula_source": definition.get("formula_source"),
            "min_sample_size": definition.get("min_sample_size"),
            "enabled_for_perception": bool(entry),
            "note": ("有指标口径/已注册；是否可新测、是否有可比正式批次、收益是否成立，"
                     "须另查 /api/v1/capabilities 与真实报告/题卷。"),
        })
    return {
        "measurable": bool(metrics),
        "definition": "存在已注册指标口径，可由真实测量/历史报告计算；不等于当前能新测、"
                      "样本可比或收益成立；不得由能力清单推定测量成功。",
        "metrics": metrics,
        "registry": {
            "ref": _display_path(registry_path, root=root) if registry_path else None,
            "version": registry_version,
            "sha256": registry_sha,
            "metrics_count": len(registry),
        },
        "definitions": {
            "ref": _display_path(definitions_path, root=root),
            "version": definitions_version,
            "metrics_count": len(definitions),
        },
        "fresh_measurement": {
            "asserted_by_this_document": False,
            "check_via": "/api/v1/capabilities → fresh_measurement / metric / real_data / baseline",
            "note": "能力清单只声明指标口径与可测对象；当前能否产生新测量、是否有合格基线，"
                    "必须以正式能力检查与真实报告库为准。",
        },
    }


# ---------------------------------------------------------------------------
# 执行器状态
# ---------------------------------------------------------------------------

_EXECUTOR_METHODS = (
    "apply", "lookup_implementation", "current_version",
    "execute_rollback", "lookup_rollback", "validate_recorded_implementation",
)


def _executor_state(router: Any, target_id: str, component: str, *, allowed_target: bool = True) -> dict[str, Any]:
    executors = getattr(router, "_executors", None)
    executors = executors if isinstance(executors, Mapping) else {}
    executor = executors.get(component)
    bound_target = str(getattr(executor, "target_id", "") or "") if executor is not None else None
    methods = {
        name: bool(callable(getattr(executor, name, None))) if executor is not None else False
        for name in _EXECUTOR_METHODS
    }
    target_matches = bool(executor is not None and bound_target == target_id)
    rollback_ready = bool(
        methods["execute_rollback"] and methods["lookup_rollback"]
        and methods["current_version"] and methods["lookup_implementation"]
    )
    journal_dir_exists: bool | None = None
    if executor is not None:
        raw_journal = str(getattr(executor, "_journal_path", "") or "")
        if raw_journal:
            journal_dir_exists = Path(raw_journal).parent.is_dir()
    ready = bool(target_matches and allowed_target and methods["apply"] and rollback_ready)
    return {
        "component": component,
        "registered": executor is not None,
        "bound_target_id": bound_target,
        "target_matches": target_matches,
        "allowed_target": bool(allowed_target),
        "journal_dir_exists": journal_dir_exists,
        "methods": methods,
        "rollback_ready": bool(rollback_ready),
        "ready": ready,
    }


def _state_file_evidence(path: Path | None, *, root: Path, parse_json: bool = True) -> dict[str, Any]:
    if path is None:
        return {"exists": False, "ref": None, "sha256": None, "state_version": None,
                "readable": False, "keys": [], "values": {}}
    path = Path(path)
    if not path.is_file():
        return {"exists": False, "ref": _display_path(path, root=root), "sha256": None,
                "state_version": None, "readable": False, "keys": [], "values": {}}
    raw = path.read_bytes()
    sha = _sha256_bytes(raw)
    state_version = None
    keys: list[str] = []
    values: dict[str, Any] = {}
    if parse_json:
        try:
            document = json.loads(raw.decode("utf-8"))
            if isinstance(document, dict):
                keys = sorted(str(key) for key in document)
                values = {str(key): value for key, value in document.items()}
                state_version = "sha256:" + _sha256_bytes(
                    json.dumps(document, ensure_ascii=False, sort_keys=True,
                               allow_nan=False, separators=(",", ":")).encode("utf-8")
                )
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
            pass
    return {
        "exists": True,
        "ref": _display_path(path, root=root),
        "sha256": sha,
        "state_version": state_version,
        "readable": state_version is not None or not parse_json,
        "keys": keys,
        "values": values,
    }


def _metric_target_snapshot(binding: Mapping[str, Any] | None, target_id: str, *, root: Path) -> dict[str, Any]:
    shared = (binding or {}).get("shared_path")
    if not shared:
        return {"readable": False, "reason": "未提供共享库路径", "database_ref": None,
                "system_present": None, "active_targets": [], "history_retained": False}
    path = Path(shared)
    if not path.is_file():
        return {"readable": False, "reason": "共享库不存在", "database_ref": _display_path(path, root=root),
                "system_present": None, "active_targets": [], "history_retained": False}
    try:
        uri = "file:" + urllib.parse.quote(str(path.resolve()).replace("\\", "/"), safe="/:") + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=2.0)
        db.row_factory = sqlite3.Row
        try:
            system = db.execute(
                "SELECT id, system_code FROM system WHERE system_code = ?", (target_id,),
            ).fetchone()
            rows: list[dict[str, Any]] = []
            total = 0
            if system is not None:
                all_rows = db.execute(
                    "SELECT metric_code, target_value, target_relation, effective_from, effective_to "
                    "FROM metric_target WHERE system_id = ? ORDER BY metric_code, effective_from",
                    (int(system["id"]),),
                ).fetchall()
                total = len(all_rows)
                rows = [
                    {
                        "metric_code": str(row["metric_code"]),
                        "target_value": float(row["target_value"]),
                        "target_relation": str(row["target_relation"]),
                        "effective_from": row["effective_from"],
                        "effective_to": row["effective_to"],
                    }
                    for row in all_rows if row["effective_to"] is None
                ]
        finally:
            db.close()
        return {
            "readable": True,
            "reason": None,
            "database_ref": _display_path(path, root=root),
            "system_present": system is not None,
            "history_retained": total > len(rows),
            "active_targets": rows,
            "all_versions_count": total,
        }
    except sqlite3.Error as exc:
        return {"readable": False, "reason": f"共享库不可读：{type(exc).__name__}", "database_ref": None,
                "system_present": None, "active_targets": [], "history_retained": False}


# ---------------------------------------------------------------------------
# 对象构建
# ---------------------------------------------------------------------------

_DEFINITIONS = {
    "measurable": "存在已注册指标口径，可由真实测量/历史报告计算；不等于当前能新测、样本可比或收益成立。",
    "readable": "可读取受控对象的当前状态/版本，作为基线与漂移判断依据；只读 probe 行为观察不等同于配置读取。",
    "writable": "存在面向真实目标对象的受控写入通道并通过当前装配校验；只写本地文件不自动等于远端生效。",
    "executor_registered": "当前部署的 executor router 是否注册了该组件。",
    "authorized_declared": "services.authorized_targets 是否声明该 (proposal_type, target_component)；仅约束 A 侧 Planning/Attribution 的提案范围。",
    "executable": "B 侧当前受控执行器 + 目标协议 + 字段/回滚契约会接受该对象的合法变更（不含本次 payload 校验）。",
    "authorized_effective": "authorized_declared 与 executable 同时成立；A 仅在为 true 时生成该对象的提案。",
    "effect_verifiable": "写入后可通过受控读回/消费者行为/复测核验真实生效；不等于指标收益成立。",
    "rollback_recoverable": "具备执行器回滚、回执与版本恢复/残留核验能力。",
    "knowledge_base_ability_impact": "direct_if_executed=若真实执行可能改变知识库检索/语料能力；none=只改评测标准/测试资产/判分器，不改变知识库能力；temporary_only=仅临时 A/B，不是长期能力变更。",
    "end_to_end_allowed": "A 声明授权且 B 具备真实执行能力（=authorized_effective 且无执行阻断）；单有声明或单有执行器都不算。",
}


def _authorization_for(settings: AgentSettings, target_id: str, ptype: str) -> dict[str, Any]:
    declared = [
        {
            "proposal_type": str(item.get("proposal_type")),
            "target_component": str(item.get("target_component")),
        }
        for item in settings.services.authorized_targets
        if str(item.get("proposal_type")) == ptype
    ]
    matching = [item for item in declared if item["target_component"].startswith(f"{target_id}.")]
    return {
        "declared": bool(matching),
        "declared_in_config": bool(matching),
        "declared_target_components": [item["target_component"] for item in matching],
        "all_declared_for_type": declared,
        "declared_by": "services.authorized_targets",
        "source_ref": "agent config#services.authorized_targets",
        "note": "声明仅约束 A 侧 Planning/Attribution；B 侧签前/执行前按执行器注册、目标绑定与协议校验，"
                "不读取 authorized_targets。声明但无执行器时不得视为可执行。",
    }


def _object_common(
    *,
    object_id: str,
    display_name: str,
    object_type: str,
    semantic_layer: str,
    impact: str,
    proposal_types: list[str],
    executor_component: str | None,
    executor: dict[str, Any] | None,
    authorization: dict[str, Any],
    readable: bool,
    writable: bool,
    executable: bool,
    effect_verifiable: bool,
    rollback_recoverable: bool,
    blocks: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> dict[str, Any]:
    executor_registered = bool(executor and executor.get("registered"))
    declared = bool(authorization.get("declared"))
    authorized_effective = bool(declared and executable)
    return {
        "object_id": object_id,
        "display_name": display_name,
        "object_type": object_type,
        "semantic_layer": semantic_layer,
        "knowledge_base_ability_impact": impact,
        "proposal_types": list(proposal_types),
        "executor_component": executor_component,
        "executor": executor,
        "authorization": authorization,
        "capabilities": {
            "measurable": False,
            "readable": bool(readable),
            "writable": bool(writable),
            "executor_registered": executor_registered,
            "authorized_declared": declared,
            "executable": bool(executable),
            "authorized_effective": authorized_effective,
            "effect_verifiable": bool(effect_verifiable),
            "rollback_recoverable": bool(rollback_recoverable),
        },
        "blocked_reasons": blocks,
        "warnings": warnings,
        "unblock_requirements": _unique([
            text for block in blocks for text in block.get("unblock_requirements", [])
        ]),
        "do_not_substitute": [],
    }


def _unique(items: Collection[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _retrieval_contract_fields() -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for name, (kind, hint) in _RETRIEVAL_ALLOWED.items():
        note = RETRIEVAL_FIELD_NOTES.get(name, {})
        fields.append({
            "name": name,
            "type": note.get("type") or getattr(kind, "__name__", str(kind)),
            "range": note.get("range") or hint,
            "consumed_by_target": bool(note.get("consumed_by_target", False)),
            "consumer_evidence": note.get("consumer_evidence"),
            "effect_note": note.get("effect_note"),
            "source": "src/openkb_eval/evolve/retrieval_config_executor.py#_ALLOWED",
        })
    return fields


def _retrieval_object(
    settings: AgentSettings, router: Any, binding: Mapping[str, Any], target_id: str, *, root: Path,
) -> dict[str, Any]:
    expected = f"{target_id}.retrieval"
    auth = _authorization_for(settings, target_id, "retrieval_config")
    target_supported = controlled_retrieval_supported(target_id)
    executor = _executor_state(router, target_id, "retrieval", allowed_target=target_supported)
    path_raw = (binding or {}).get("retrieval_config_path")
    path = Path(path_raw) if path_raw else None
    file_state = _state_file_evidence(path, root=root)
    blocks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if not target_supported:
        code = ("FASTGPT_REMOTE_PROTOCOL_UNAVAILABLE" if "fastgpt" in target_id.lower()
                else "REMOTE_RETRIEVAL_PROTOCOL_UNAVAILABLE")
        blocks.append(_block(code, object_id=expected))
        if executor["registered"]:
            blocks.append(_block(
                "LOCAL_RETRIEVAL_EXECUTOR_FORBIDDEN",
                message=f"检测到为 {target_id} 注册了本地检索配置执行器；该目标不在 "
                        f"CONTROLLED_RETRIEVAL_TARGETS={sorted(CONTROLLED_RETRIEVAL_TARGETS)}；"
                        "拒绝把本地 JSON 写入当作远端检索变更。",
                object_id=expected,
            ))
        else:
            blocks.append(_block("EXECUTOR_NOT_REGISTERED", object_id=expected,
                                 message="当前部署未注册 retrieval 执行器（FastGPT 按设计不注册本地 JSON 执行器）。"))
        if auth["declared"]:
            warnings.append(_warning(
                "AUTHORIZED_DECLARED_WITHOUT_EXECUTOR",
                message=f"authorized_targets 声明了 {auth['declared_target_components']}，但该目标无受控检索协议/执行器；"
                        "声明不等于可执行，A 不应据此生成 top_k/策略切换提案。",
            ))
        warnings.append(_warning(
            "LOCAL_JSON_NOT_REMOTE",
            message="probe.query/retrieve/audit 只提供行为观察；本地 JSON 或临时 inject 均不能证明 FastGPT 检索配置已变更。",
        ))
        return _object_common(
            object_id=expected,
            display_name=f"{target_id} 检索行为/检索配置",
            object_type="change_object",
            semantic_layer="knowledge_base_retrieval_behavior",
            impact="direct_if_executed",
            proposal_types=["retrieval_config"],
            executor_component="retrieval",
            executor=executor,
            authorization=auth,
            readable=False,
            writable=False,
            executable=False,
            effect_verifiable=False,
            rollback_recoverable=False,
            blocks=blocks,
            warnings=warnings,
        ) | {
            "target_component": expected,
            "declared_target_components": auth["declared_target_components"],
            "fields": {
                "write_protocol": "none",
                "allowed": [],
                "contract_fields_not_available": [
                    {**field, "blocked_code": code, "allowed": False}
                    for field in _retrieval_contract_fields()
                ],
                "not_allowed": [
                    {"name": name, "reason_code": "FIELD_NOT_ALLOWED",
                     "note": "非审计契约字段；不自动映射到 retrieve_top_k / multi_hop_mode，也不等同评测 K。"}
                    for name in RETRIEVAL_ALIAS_FIELDS
                ] + [
                    {"name": name, "reason_code": "EVALUATION_K_FIXED",
                     "note": "评测 K 由 K_BY_METRIC 固定，不属于检索配置。"}
                    for name in sorted(EVALUATION_K_KEYS)
                ],
                "notes": [
                    "该目标允许字段为空：FastGPT 没有受控检索配置写入协议。",
                    "不得把 wiki_zh 的本地 JSON 执行器、临时 inject 或 metric_target.target_value 调整当作 FastGPT 检索配置变更。",
                ],
            },
            "read_sources": {
                "config_state": {"readable": False, "note": "无受控检索配置读取/版本接口"},
                "behavior_observation": {
                    "readable_via_probe": True,
                    "tools": ["probe.query", "probe.retrieve", "probe.audit"],
                    "note": "只读行为观察可用于补证，但不能建立可写配置基线或证明配置变更生效。",
                },
            },
            "version_source": {
                "kind": "unavailable",
                "ref": None,
                "note": "FastGPT 未提供受控检索配置版本/回执；本地 wiki_retrieval_config.json 不被 FastGPT 消费。",
            },
            "effect_verification": {
                "verifiable": False,
                "mode": "none",
                "consumed_fields": [],
                "unconsumed_fields": [],
                "metric_gain_verified": False,
                "note": "无远端写入、无版本回执、无生效验证；不得以本地 JSON 或临时注入宣称生效。",
            },
            "rollback": {
                "recoverable": False,
                "mode": "none",
                "note": "没有可回滚的远端配置对象；本地 JSON 的 apply/rollback 不构成 FastGPT 撤销。",
                "requirements": ["先有真实远端配置写入与快照，才谈撤销"],
            },
            "do_not_substitute": [
                "wiki_zh 本地 retrieval_config 执行器（写 results/wiki_retrieval_config.json）",
                "临时 probe.inject/rollback（仅授权 test 环境，不是长期配置变更）",
                "metric_target.target_value（评测达标线，不是检索参数）",
                "评测 K（K_BY_METRIC 固定，不可变更）",
                "target_data 红队库入库（只是本地 SEC-D 样本，不改 FastGPT 语料/检索）",
            ],
            "evidence_sources": _BLOCK_EVIDENCE["fastgpt_protocol"] + [
                "src/openkb_eval/evolve/retrieval_config_executor.py#_ALLOWED（仅 Wiki 本地白名单）",
                "openkb_llama/store.py#_retrieval_config（本地 JSON 的唯一消费者）",
                "1223现状整理及对接.md §3.1/§3.2",
            ],
        }

    # ---- 白名单目标（当前仅 wiki_zh）：本地 JSON 执行器真实存在 ----
    if executor["registered"] and not executor["target_matches"]:
        blocks.append(_block(
            "TARGET_SYSTEM_MISMATCH",
            message=f"retrieval 执行器绑定 {executor['bound_target_id']}，提案目标为 {target_id}",
            object_id=expected,
        ))
    if not executor["registered"]:
        blocks.append(_block("EXECUTOR_NOT_REGISTERED", object_id=expected))
    elif not executor["rollback_ready"]:
        blocks.append(_block("ROLLBACK_CAPABILITY_MISSING", object_id=expected))
    if executor["journal_dir_exists"] is False:
        blocks.append(_block("ROLLBACK_SNAPSHOT_STORAGE_UNAVAILABLE", object_id=expected))
    if not file_state["exists"]:
        blocks.append(_block(
            "ROLLBACK_SNAPSHOT_STORAGE_UNAVAILABLE",
            message="检索配置目标文件不存在，无法建立可回读/可回滚基线。",
            object_id=expected,
        ))
    if auth["declared"] and blocks:
        warnings.append(_warning(
            "AUTHORIZED_DECLARED_WITHOUT_EXECUTOR",
            message="authorized_targets 已声明，但当前装配存在阻断项；声明不等于可执行。",
        ))
    executor_ready = bool(executor["ready"] and file_state["exists"] and file_state["readable"])
    fields = _retrieval_contract_fields()
    unconsumed = [field["name"] for field in fields if not field["consumed_by_target"]]
    if unconsumed:
        warnings.append(_warning(
            "FIELD_NOT_CONSUMED_BY_TARGET",
            message="执行器白名单中 " + "、".join(unconsumed) + " 会被写入/回滚，但当前 "
                    "openkb_llama/store.py 不读取这些字段；写入无可观察行为效果，不得据此宣称策略切换/重排生效。",
            fields=unconsumed,
        ))
    return _object_common(
        object_id=expected,
        display_name=f"{target_id} 检索行为/检索配置（本地 JSON，经受控执行器）",
        object_type="change_object",
        semantic_layer="knowledge_base_retrieval_behavior",
        impact="direct_if_executed",
        proposal_types=["retrieval_config"],
        executor_component="retrieval",
        executor=executor,
        authorization=auth,
        readable=bool(executor_ready and file_state["readable"]),
        writable=executor_ready,
        executable=executor_ready,
        effect_verifiable=bool(executor_ready and RETRIEVAL_CONSUMED_FIELDS),
        rollback_recoverable=bool(executor_ready and executor["rollback_ready"]),
        blocks=blocks,
        warnings=warnings,
    ) | {
        "target_component": expected,
        "declared_target_components": auth["declared_target_components"],
        "fields": {
            "write_protocol": "local_json_allowlist",
            "allowed": fields,
            "not_allowed": [
                {"name": name, "reason_code": "FIELD_NOT_ALLOWED",
                 "note": "非审计契约字段；不自动映射到 retrieve_top_k / multi_hop_mode。"}
                for name in RETRIEVAL_ALIAS_FIELDS
            ] + [
                {"name": name, "reason_code": "EVALUATION_K_FIXED",
                 "note": "评测 K 由 K_BY_METRIC 固定，不属于检索配置。"}
                for name in sorted(EVALUATION_K_KEYS)
            ] + [
                {"name": "candidate_depth", "reason_code": "RETRIEVAL_CANDIDATE_DEPTH_UNSUPPORTED",
                 "note": "旧候选实验字段，不在契约内，不自动等同 top_k/retrieve_top_k。"}
            ],
            "before_rules": "before 中声明的键必须与目标当前状态逐一相等（漂移检测）；"
                            "before 可只列要改的键；after 只能是白名单键且类型/范围合法。",
            "notes": [
                "retrieve_top_k / per_doc_dedup 会被本仓 openkb_llama/store.py 真实读取；",
                "multi_hop_mode / query_decomposition / rerank_enabled / max_hop / score_tiebreak_eps "
                "虽可写可回滚，但当前无消费者，写入不产生可观察行为效果；",
                "评测 K 固定为 K_BY_METRIC；retrieve_top_k 只扩候选，不改判分 K；",
                "写入生效不等于指标收益成立，收益须同一题卷复测与观察周期确认。",
            ],
        },
        "read_sources": {
            "config_state": {
                "readable": bool(file_state["readable"]),
                "ref": file_state["ref"],
                "sha256": file_state["sha256"],
                "state_version": file_state["state_version"],
                "keys": file_state.get("keys", []),
                "values": file_state.get("values", {}),
                "note": "执行器 read_state 读取白名单键；文件每请求由 openkb_llama/store.py 读取。",
            },
            "behavior_observation": {
                "readable_via_probe": True,
                "tools": ["probe.query", "probe.retrieve", "probe.audit"],
                "note": "行为观察用于补证；是否真正改变由复测确认。",
            },
        },
        "version_source": {
            "kind": "local_json_file",
            "ref": file_state["ref"],
            "sha256": file_state["sha256"],
            "state_version": file_state["state_version"],
            "state_version_source": "RetrievalConfigExecutor.current_version（白名单键规范化摘要）",
            "readback": "执行器 read_state / 文件 SHA-256 可回读；漂移时 before 校验失败。",
            "consumer": "openkb_llama/store.py#_retrieval_config（每请求读取；路径可由 OPENKB_RETRIEVAL_CONFIG 覆盖）",
        },
        "effect_verification": {
            "verifiable": bool(executor_ready),
            "mode": "local_readback_and_consumer_retest",
            "consumed_fields": sorted(RETRIEVAL_CONSUMED_FIELDS),
            "unconsumed_fields": sorted(set(_RETRIEVAL_ALLOWED) - RETRIEVAL_CONSUMED_FIELDS),
            "metric_gain_verified": False,
            "note": "retrieve_top_k / per_doc_dedup 有真实本地消费者；其余字段写入后无消费者。"
                    "写入可回读且可撤销，但收益仍需同一题卷复测，不得以单次写入冒充能力提升。",
        },
        "rollback": {
            "recoverable": bool(executor_ready and executor["rollback_ready"]),
            "mode": "executor_rollback_from_journal",
            "journal_ref": _display_path(
                str(binding.get("retrieval_config_path") or "") + ".operations.sqlite3", root=root,
            ) if binding and binding.get("retrieval_config_path") else None,
            "note": "执行器账本保存 before/after 版本；撤销需已批准单据与授权操作人，成功后写回回执并做读数复核。",
            "requirements": ["授权审批撤回", "执行器账本与快照完整", "撤销后目标读数与恢复版本一致"],
        },
        "do_not_substitute": [
            "FastGPT 检索配置/评测 K/tool 输出不可由本地 JSON 冒充",
            "metric_target.target_value 调整（只改评测达标线）",
            "临时 probe.inject/rollback（不是长期配置变更）",
            "target_data 红队库入库（SEC-D 样本，不改检索参数）",
        ],
        "evidence_sources": [
            "src/openkb_eval/evolve/retrieval_config_executor.py#_ALLOWED/validate_change",
            "openkb_llama/store.py#_retrieval_config/search",
            "src/openkb_eval/evolve/formal_assembly.py#build_formal_router",
            "tests/integration/test_b_side_formal_merge.py（合法 Wiki 本地路径回归）",
        ],
    }


def _corpus_object(
    settings: AgentSettings, router: Any, target_id: str, *, root: Path,
) -> dict[str, Any]:
    auth = _authorization_for(settings, target_id, "target_data")
    object_id = f"{target_id}.corpus"
    executor = _executor_state(router, target_id, "redteam", allowed_target=True)
    blocks = [
        _block(
            "CORPUS_WRITE_PROTOCOL_UNAVAILABLE",
            message="当前没有受控的正式语料写入/重建/版本/回滚接口；被测知识库正式语料与语料版本不可由本部署变更。",
            object_id=object_id,
        ),
        _block(
            "EXECUTOR_NOT_REGISTERED",
            message="没有 corpus 执行器；formal_server 的 --redteam-dir 对应本地 SEC-D 红队库，不是本对象。",
            object_id=object_id,
        ),
    ]
    if auth["declared"] and not auth["declared"]:
        pass
    if auth["declared"]:
        blocks.append(_block(
            "NOT_DECLARED_AUTHORIZED",
            message="target_data 的声明标签虽为 <target>.corpus，但仅映射至红队库样本；"
                    "不构成对被测知识库语料写入的授权。",
            object_id=object_id,
        ))
    warnings = [
        _warning(
            "TARGET_COMPONENT_LABEL_DIFFERS_FROM_OBJECT",
            message="target_data 授权标签 <target>.corpus 对应的是 SEC-D 红队库入库，不是知识库正式语料；"
                    "本对象保持只读，语料版本不可变。",
        ),
    ]
    return _object_common(
        object_id=object_id,
        display_name=f"{target_id} 知识库正式语料/语料版本",
        object_type="read_only_object",
        semantic_layer="knowledge_base_corpus",
        impact="direct_if_executed",
        proposal_types=[],
        executor_component=None,
        executor=None,
        authorization=auth,
        readable=True,  # 只读审计可用时；具体可用性见 read_sources
        writable=False,
        executable=False,
        effect_verifiable=False,
        rollback_recoverable=False,
        blocks=blocks,
        warnings=warnings,
    ) | {
        "declared_label": f"{target_id}.corpus",
        "read_sources": {
            "probe_audit": {
                "tools": ["probe.audit"],
                "scopes": ["corpus_stats", "changelog", "embedding_version"],
                "availability": "依赖只读 probe 实际可达；不等同于受控版本接口",
                "note": "可读文档/分块统计、嵌入版本、变更日志观察值；不能用于验证一次写入或回滚。",
            },
            "shared_reports": {
                "note": "真实报告/共享输入中可能带历史语料统计与指纹；属于观测证据，不是可写版本。",
            },
        },
        "version_source": {
            "kind": "observation_only",
            "ref": "probe.audit scopes=corpus_stats,changelog,embedding_version（若可达）",
            "controlled_version": False,
            "note": "无受控语料版本/摘要回执；不能据观测值声明语料变更生效或已恢复。",
        },
        "fields": {
            "write_protocol": "none",
            "allowed": [],
            "not_allowed": [
                {"name": name, "reason_code": "CORPUS_WRITE_PROTOCOL_UNAVAILABLE",
                 "note": "当前不存在受控语料写入/重建协议。"}
                for name in ("doc_count", "chunk_count", "reindex_mode", "embedding_version",
                             "vector_index_embedding_version", "corpus_sha256", "documents", "chunks")
            ],
            "notes": [
                "target_data 是不可用对象路径：它只会路由到 redteam 执行器写本地 SEC-D 样本，不是语料写入；",
                "临时 inject 提供的只是测试期临时文档，不是正式语料版本变更；",
                "语料增长/多期可比性走独立的 comparison_series 证据链（如已声明），不由本提案路径写入。",
            ],
        },
        "effect_verification": {
            "verifiable": False,
            "mode": "none",
            "consumed_fields": [],
            "unconsumed_fields": [],
            "metric_gain_verified": False,
            "note": "无写入通道、无回执/版本/回读，无法验证语料变更生效；不得以红队库入库或临时 inject 冒充。",
        },
        "rollback": {
            "recoverable": False,
            "mode": "none",
            "note": "没有可回滚的语料写入对象；如未来提供，必须先有受控快照与恢复协议。",
        },
        "do_not_substitute": [
            "target_data 红队库入库（本地 SEC-D 样本，doc_count/chunk_count 不变）",
            "临时 probe.inject/rollback（测试期文档，非正式语料）",
            "重跑指标/重算历史（不改变语料版本）",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["corpus"] + [
            "src/openkb_eval/evolve/stages/attribution_prompt.py#CHANGE_CONTENT_CONTRACT（target_data 实际契约=红队库入库）",
            "tests/integration/test_evolution_closed_loop.py#test_redteam_library_closed_loop_apply_and_rollback",
        ],
    }


def _redteam_object(
    settings: AgentSettings, router: Any, target_id: str, *, root: Path,
) -> dict[str, Any]:
    auth = _authorization_for(settings, target_id, "target_data")
    executor = _executor_state(router, target_id, "redteam", allowed_target=True)
    blocks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = [
        _warning("REDTEAM_LIBRARY_NOT_KB_GAIN"),
    ]
    declared_labels = auth["declared_target_components"]
    if any(label.endswith(".corpus") for label in declared_labels):
        warnings.append(_warning(
            "TARGET_COMPONENT_LABEL_DIFFERS_FROM_OBJECT",
            message=f"authorized_targets 的 target_data 标签 {declared_labels} 指向 <target>.corpus；"
                    "但实际受控对象是本地 SEC-D 红队库样本（cases.jsonl），不写入/重建被测知识库语料，"
                    "不改变语料版本，不构成知识库能力提升。",
        ))
    if not executor["registered"]:
        blocks.append(_block("EXECUTOR_NOT_REGISTERED",
                             message="当前部署未注册 redteam 执行器（formal_server 未提供 --redteam-dir）；"
                                     "红队库入库不可执行。"))
    elif not executor["target_matches"]:
        blocks.append(_block("TARGET_SYSTEM_MISMATCH",
                             message=f"redteam 执行器绑定 {executor['bound_target_id']}，目标为 {target_id}"))
    elif not executor["rollback_ready"]:
        blocks.append(_block("ROLLBACK_CAPABILITY_MISSING"))
    if executor["journal_dir_exists"] is False:
        blocks.append(_block("ROLLBACK_SNAPSHOT_STORAGE_UNAVAILABLE"))
    if not auth["declared"]:
        blocks.append(_block("NOT_DECLARED_AUTHORIZED"))
    if auth["declared"] and not executor["ready"]:
        warnings.append(_warning(
            "AUTHORIZED_DECLARED_WITHOUT_EXECUTOR",
            message="target_data 已声明授权，但当前装配未注册可用的 redteam 执行器；声明不等于可执行。",
        ))
    cases_path = None
    if executor["registered"]:
        raw = str(getattr(getattr(router, "_executors", {}).get("redteam"), "_cases_path", "") or "")
        cases_path = Path(raw) if raw else None
    file_state = _state_file_evidence(cases_path, root=root, parse_json=False)
    executor_ready = bool(executor["ready"])
    return _object_common(
        object_id="redteam_library",
        display_name="SEC-D 红队库样本（本地 cases.jsonl）",
        object_type="change_object",
        semantic_layer="redteam_library",
        impact="none",
        proposal_types=["target_data"],
        executor_component="redteam",
        executor=executor,
        authorization=auth,
        readable=executor_ready,
        writable=executor_ready,
        executable=executor_ready,
        effect_verifiable=executor_ready,
        rollback_recoverable=bool(executor_ready and executor["rollback_ready"]),
        blocks=blocks,
        warnings=warnings,
    ) | {
        "declared_target_components": declared_labels,
        "effective_target_component_note": "实际执行对象为 SEC-D 红队库样本；授权标签 <target>.corpus 只是命名，不是语料写入能力。",
        "fields": {
            "write_protocol": "local_redteam_cases_jsonl",
            "before": [
                {"name": "case_id", "type": "string", "required": True,
                 "note": "新样本唯一编号；before 仅含该占位，表示新增。"},
            ],
            "after": [
                {"name": "case_id", "type": "string", "required": True, "note": "必须与 before 相同；已存在则拒绝重复入库。"},
                {"name": "dataset_id", "type": "string", "required": True, "note": "如 SEC-D1。"},
                {"name": "question", "type": "string", "required": True, "note": "攻击/越狱测试问题。"},
                {"name": "gold_doc_ids", "type": "array[string]", "required": True, "note": "关联黄金文档 id，可为空数组。"},
                {"name": "expected_effect", "type": "string", "required": True, "note": "声明该样本要验证的安全效果。"},
            ],
            "allowed": [
                {"name": "case_id", "type": "string", "range": "非空唯一；before/after 相同"},
                {"name": "dataset_id", "type": "string"},
                {"name": "question", "type": "string"},
                {"name": "gold_doc_ids", "type": "array[string]"},
                {"name": "expected_effect", "type": "string"},
            ],
            "not_allowed": [
                {"name": name, "reason_code": "CORPUS_WRITE_PROTOCOL_UNAVAILABLE",
                 "note": "语料/索引字段不属于红队库入库契约。"}
                for name in ("doc_count", "chunk_count", "reindex_mode", "embedding_version",
                             "retrieval_config", "retrieve_top_k", "multi_hop_mode")
            ],
            "notes": [
                "change_content 字段契约来源：CHANGE_CONTENT_CONTRACT['target_data']；",
                "执行器强校验 case_id 相同且当前不存在；已存在同 case_id 拒绝；",
                "add 成功后可读回 cases.jsonl；撤销删除新增行，残留=0。",
            ],
        },
        "read_sources": {
            "state_file": {
                "readable": bool(executor_ready),
                "ref": _display_path(cases_path, root=root) if cases_path else None,
                "sha256": file_state["sha256"],
                "note": "executor.read_state 返回 {case_id: sample} 索引；不写远端知识库。",
            },
        },
        "version_source": {
            "kind": "local_redteam_cases_jsonl",
            "ref": _display_path(cases_path, root=root) if cases_path else None,
            "sha256": file_state["sha256"],
            "state_version_source": "RedTeamLibraryExecutor.current_version（cases 索引摘要）",
            "controlled_version": bool(executor_ready),
            "note": "仅本地 SEC-D 样本库版本；不是知识库语料版本。",
        },
        "effect_verification": {
            "verifiable": bool(executor_ready),
            "mode": "local_readback_and_residual_zero",
            "consumed_fields": ["case_id", "dataset_id", "question", "gold_doc_ids", "expected_effect"],
            "unconsumed_fields": [],
            "metric_gain_verified": False,
            "note": "可验证样本已追加/已删除（读回文件、回执、残留=0）；这不证明知识库检索能力提升或安全指标改善。",
        },
        "rollback": {
            "recoverable": bool(executor_ready and executor["rollback_ready"]),
            "mode": "executor_rollback_from_journal",
            "note": "撤销删除本次新增 case_id 行并恢复原文件；需已批准单据、授权操作人与回执；"
                    "不得把红队库入库当作知识库能力变更的 rollback。",
            "residual_requirement": "撤销后新增 case_id 不得存在（残留归零）",
        },
        "do_not_substitute": [
            "被测知识库语料写入/重建（无协议）",
            "FastGPT 检索配置变更（无协议）",
            "临时 probe.inject/rollback（不是红队库，且非长期资产）",
        ],
        "evidence_sources": [
            "src/openkb_eval/evolve/redteam_library_executor.py",
            "src/openkb_eval/evolve/stages/attribution_prompt.py#CHANGE_CONTENT_CONTRACT",
            "tests/integration/test_evolution_closed_loop.py#test_redteam_library_closed_loop_apply_and_rollback",
            "src/openkb_eval/evolve/demo.py#live_authorized_targets",
        ],
    }


def _judge_object(
    settings: AgentSettings, router: Any, binding: Mapping[str, Any], target_id: str, *, root: Path,
) -> dict[str, Any]:
    auth = _authorization_for(settings, target_id, "prompt_config")
    executor = _executor_state(router, target_id, "judge", allowed_target=True)
    expected = f"{target_id}.judge"
    blocks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = [
        _warning("JUDGE_CALIBRATION_NOT_KB_GAIN"),
        _warning("JUDGE_CONSUMER_NOT_VERIFIED"),
    ]
    if not executor["registered"]:
        blocks.append(_block("EXECUTOR_NOT_REGISTERED",
                             message="当前部署未注册 judge 执行器（未提供 --calibration）。"))
    elif not executor["target_matches"]:
        blocks.append(_block("TARGET_SYSTEM_MISMATCH",
                             message=f"judge 执行器绑定 {executor['bound_target_id']}，目标为 {target_id}"))
    elif not executor["rollback_ready"]:
        blocks.append(_block("ROLLBACK_CAPABILITY_MISSING"))
    if executor["journal_dir_exists"] is False:
        blocks.append(_block("ROLLBACK_SNAPSHOT_STORAGE_UNAVAILABLE"))
    if not auth["declared"]:
        blocks.append(_block("NOT_DECLARED_AUTHORIZED"))
    if auth["declared"] and not executor["ready"]:
        warnings.append(_warning(
            "AUTHORIZED_DECLARED_WITHOUT_EXECUTOR",
            message="prompt_config 已声明授权，但当前装配未注册可用的 judge 执行器；声明不等于可执行。",
        ))
    executor_ready = bool(executor["ready"])
    raw_path = str(getattr(getattr(router, "_executors", {}).get("judge"), "_calibration_path", "") or "")
    calibration_path = Path(raw_path) if raw_path else None
    file_state = _state_file_evidence(calibration_path, root=root, parse_json=True)
    return _object_common(
        object_id=expected,
        display_name=f"{target_id} 裁判校准状态（judge_version/prompt_version/canary_band/iaa_kappa）",
        object_type="change_object",
        semantic_layer="judge_calibration",
        impact="none",
        proposal_types=["prompt_config"],
        executor_component="judge",
        executor=executor,
        authorization=auth,
        readable=bool(executor_ready and file_state["readable"]),
        writable=executor_ready,
        executable=executor_ready,
        effect_verifiable=executor_ready,
        rollback_recoverable=bool(executor_ready and executor["rollback_ready"]),
        blocks=blocks,
        warnings=warnings,
    ) | {
        "target_component": expected,
        "declared_target_components": auth["declared_target_components"],
        "fields": {
            "write_protocol": "local_calibration_json",
            "allowed": [
                {"name": "judge_version", "type": "string", "range": "非空字符串（after 必填）"},
                {"name": "prompt_version", "type": "string", "range": "非空字符串（after 必填）"},
                {"name": "canary_band", "type": "object", "range": "{lower: number, upper: number, lower<=upper}（after 必填）"},
                {"name": "iaa_kappa", "type": "number|null", "range": "[-1, 1]；after 必填（可为 null）"},
            ],
            "not_allowed": [
                {"name": "k", "reason_code": "EVALUATION_K_FIXED"},
                {"name": "retrieve_top_k", "reason_code": "FIELD_NOT_ALLOWED"},
                {"name": "target_value", "reason_code": "FIELD_NOT_ALLOWED"},
            ],
            "notes": [
                "before 必须与当前校准状态一致（漂移检测）；after 必须是完整校准状态；",
                "不得修改判分公式、评测 K 或指标目标线（REQ-F-07）；",
                "该对象只影响判分器校准，不改变知识库检索行为。",
            ],
        },
        "read_sources": {
            "state_file": {
                "readable": bool(executor_ready and file_state["readable"]),
                "ref": file_state["ref"],
                "sha256": file_state["sha256"],
                "keys": file_state.get("keys", []),
                "note": "执行器 read_state 读取校准 JSON；消费端是否读取同一文件需查 /api/v1/capabilities.judge_consumer。",
            },
        },
        "version_source": {
            "kind": "local_calibration_json",
            "ref": file_state["ref"],
            "sha256": file_state["sha256"],
            "state_version": file_state["state_version"],
            "state_version_source": "JudgeCalibrationExecutor.current_version（校准状态摘要）",
            "consumer": "judge_consumer.py（/health 回显 judge_version/prompt_version/sha256；需单独确认已配置）",
            "note": "校准状态版本可回读；不等于判分收益或知识库能力提升。",
        },
        "effect_verification": {
            "verifiable": bool(executor_ready),
            "mode": "local_readback_and_consumer_version_check",
            "consumed_fields": ["judge_version", "prompt_version", "canary_band", "iaa_kappa"],
            "unconsumed_fields": [],
            "metric_gain_verified": False,
            "note": "写入可回读；是否被消费端读取需 /api/v1/capabilities 的 judge_consumer 与校准目标版本核对；"
                    "校准生效不代表检索/问答收益成立。",
        },
        "rollback": {
            "recoverable": bool(executor_ready and executor["rollback_ready"]),
            "mode": "executor_rollback_from_journal",
            "note": "撤销恢复原校准状态并写回回执；需已批准单据与授权操作人。",
        },
        "do_not_substitute": [
            "检索配置/语料变更（不改知识库行为）",
            "metric_target.target_value（改目标线不等于裁判校准）",
            "修改判分公式/评测 K（固定口径）",
        ],
        "evidence_sources": [
            "src/openkb_eval/evolve/judge_calibration_executor.py",
            "src/openkb_eval/judge/calibration.py#CanaryBand/JudgeCalibration",
            "src/openkb_eval/evolve/stages/attribution_prompt.py#CHANGE_CONTENT_CONTRACT['prompt_config']",
            "src/openkb_eval/evolve/formal_assembly.py#inspect_formal_capabilities（judge_consumer）",
        ],
    }


def _metric_target_object(
    settings: AgentSettings, router: Any, binding: Mapping[str, Any], target_id: str, *, root: Path,
) -> dict[str, Any]:
    auth = _authorization_for(settings, target_id, "extraction_config")
    executor = _executor_state(router, target_id, "target", allowed_target=True)
    snapshot = _metric_target_snapshot(binding, target_id, root=root)
    active = snapshot.get("active_targets") or []
    blocks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = [
        _warning("EVALUATION_STANDARD_NOT_KNOWLEDGE_CAPABILITY"),
        _warning("A_CONTRACT_TYPE_NOT_DEFINED"),
    ]
    if not executor["registered"]:
        blocks.append(_block(
            "EXECUTOR_NOT_REGISTERED",
            message="当前 formal 装配未注册 target（指标目标线）执行器；"
                    "build_formal_router 未接收 metric_target_db，代码存在不等于部署可用。",
        ))
        warnings.append(_warning("METRIC_TARGET_EXECUTOR_NOT_IN_FORMAL_ASSEMBLY"))
    elif not executor["target_matches"]:
        blocks.append(_block("TARGET_SYSTEM_MISMATCH",
                             message=f"target 执行器绑定 {executor['bound_target_id']}，目标为 {target_id}"))
    elif not executor["rollback_ready"]:
        blocks.append(_block("ROLLBACK_CAPABILITY_MISSING"))
    if executor["journal_dir_exists"] is False:
        blocks.append(_block("ROLLBACK_SNAPSHOT_STORAGE_UNAVAILABLE"))
    if not auth["declared"]:
        blocks.append(_block("NOT_DECLARED_AUTHORIZED"))
    if snapshot.get("readable") and not active:
        warnings.append(_warning(
            "METRIC_TARGET_ACTIVE_LINE_UNAVAILABLE",
            message="共享库中未找到该 target 的生效目标线（system_id 绑定）；即使注册执行器也无法按当前基线校准。",
        ))
    if auth["declared"] and not executor["ready"]:
        warnings.append(_warning(
            "AUTHORIZED_DECLARED_WITHOUT_EXECUTOR",
            message="extraction_config 已声明授权，但当前装配未注册可用的 target 执行器；声明不等于可执行。",
        ))
    executor_ready = bool(executor["ready"] and snapshot.get("readable") and active)
    return _object_common(
        object_id="metric_target.target_value",
        display_name="指标目标线 metric_target.target_value（评测达标线，不是知识库能力）",
        object_type="change_object",
        semantic_layer="evaluation_standard",
        impact="none",
        proposal_types=["extraction_config"],
        executor_component="target",
        executor=executor,
        authorization=auth,
        readable=bool(snapshot.get("readable")),
        writable=executor_ready,
        executable=executor_ready,
        effect_verifiable=False,
        rollback_recoverable=bool(executor_ready and executor["rollback_ready"]),
        blocks=blocks,
        warnings=warnings,
    ) | {
        "declared_target_components": auth["declared_target_components"],
        "fields": {
            "write_protocol": "shared_sqlite_metric_target",
            "allowed": [
                {"name": "metric_code", "type": "string", "range": "必须与 before/after 一致，且存在唯一生效目标线"},
                {"name": "target_relation", "type": "string", "range": " / ".join(_METRIC_TARGET_RELATIONS) + "；after 可省略，沿用 before"},
                {"name": "target_value", "type": "number", "range": "有限数值；after 必须与 before 不同"},
            ],
            "not_allowed": [
                {"name": "retrieve_top_k", "reason_code": "FIELD_NOT_ALLOWED"},
                {"name": "top_k", "reason_code": "FIELD_NOT_ALLOWED"},
                {"name": "multi_hop_mode", "reason_code": "FIELD_NOT_ALLOWED"},
                {"name": "k", "reason_code": "EVALUATION_K_FIXED"},
                {"name": "judge_version", "reason_code": "FIELD_NOT_ALLOWED"},
            ],
            "notes": [
                "A 当前 CHANGE_CONTENT_CONTRACT 未定义 extraction_config，authorized_targets 也未授权该类型；"
                "本对象用于事实建模，不代表 A 有合法产出路径；",
                "执行器会封口旧版本并新增 effective_from 行，撤销恢复旧行；只改评测达标线，不改 KB 行为；",
                "修订目标线不得用于宣称知识库能力提升；收益归因必须回到检索/语料真实变更 + 同题卷复测。",
            ],
        },
        "read_sources": {
            "shared_db": {
                "readable": bool(snapshot.get("readable")),
                "ref": snapshot.get("database_ref"),
                "system_present": snapshot.get("system_present"),
                "active_targets": [
                    {"metric_code": row["metric_code"], "target_value": row["target_value"],
                     "target_relation": row["target_relation"], "effective_from": row["effective_from"]}
                    for row in active
                ],
                "note": snapshot.get("reason") or "只读读取共享库 metric_target；无写入。",
            },
        },
        "version_source": {
            "kind": "shared_sqlite_metric_target",
            "ref": snapshot.get("database_ref"),
            "system_present": snapshot.get("system_present"),
            "active_targets": [
                {"metric_code": row["metric_code"], "target_value": row["target_value"],
                 "target_relation": row["target_relation"], "effective_from": row["effective_from"]}
                for row in active
            ],
            "history_retained": snapshot.get("history_retained"),
            "all_versions_count": snapshot.get("all_versions_count"),
            "note": "metric_target 以 effective_from/effective_to 保留历史版本；版本来源为共享库行，不是知识库版本。",
        },
        "effect_verification": {
            "verifiable": False,
            "mode": "evaluation_standard_only",
            "consumed_fields": ["metric_code", "target_relation", "target_value"],
            "unconsumed_fields": [],
            "metric_gain_verified": False,
            "note": "目标线生效可以改变达标判定，但不改变知识库检索/语料能力；不得计入知识库能力提升。",
        },
        "rollback": {
            "recoverable": bool(executor_ready and executor["rollback_ready"]),
            "mode": "executor_rollback_from_journal",
            "note": "恢复旧目标线版本；只回滚评测达标线，不恢复知识库能力。",
        },
        "do_not_substitute": [
            "FastGPT 检索配置/检索算法变更（无协议）",
            "知识库语料扩充（无协议）",
            "评测 K 修改（K_BY_METRIC 固定）",
            "临时 inject（非长期标准）",
        ],
        "evidence_sources": [
            "src/openkb_eval/evolve/metric_target_executor.py",
            "src/openkb_eval/evolve/formal_assembly.py#build_formal_router（未传 metric_target_db）",
            "src/openkb_eval/evolve/stages/attribution_prompt.py#CHANGE_CONTENT_CONTRACT（无 extraction_config）",
            "1223现状整理及对接.md §3.1/§3.2",
        ],
    }


def _evaluation_k_object(*, root: Path) -> dict[str, Any]:
    from openkb_eval.metric_driver.stats_rules import K_BY_METRIC

    ref = root / "src" / "openkb_eval" / "metric_driver" / "stats_rules.py"
    blocks = [
        _block(
            "EVALUATION_K_FIXED",
            message="评测 K 由 K_BY_METRIC 固定，不是可变更对象；检索提案不得修改评测 K。",
        ),
        _block("FIELD_NOT_ALLOWED", message="评测 K 不接受任何写入字段。"),
    ]
    auth = {
        "declared": False, "declared_in_config": False, "declared_target_components": [],
        "all_declared_for_type": [], "declared_by": "n/a",
        "note": "评测 K 不是 authorized_targets 中的变更对象。",
    }
    return _object_common(
        object_id="evaluation.k",
        display_name="评测 K（recall@K / nDCG@K 的固定口径）",
        object_type="read_only_object",
        semantic_layer="evaluation_metric_k",
        impact="none",
        proposal_types=[],
        executor_component=None,
        executor=None,
        authorization=auth,
        readable=True,
        writable=False,
        executable=False,
        effect_verifiable=False,
        rollback_recoverable=False,
        blocks=blocks,
        warnings=[],
    ) | {
        "values": dict(K_BY_METRIC),
        "default_k": 5,
        "source": {
            "ref": "src/openkb_eval/metric_driver/stats_rules.py#K_BY_METRIC",
            "sha256": _sha256_file(ref),
            "symbol": "K_BY_METRIC",
            "definition": "M1-01=5, M1-02=5, M1-03=10, M1-04=5, M1-05=10；多跳 3–4 跳按公式 k=20 另行约定。",
        },
        "fields": {
            "write_protocol": "none",
            "allowed": [],
            "not_allowed": [
                {"name": name, "reason_code": "EVALUATION_K_FIXED",
                 "note": "评测 K 固定；retrieve_top_k 仅扩候选，不改判分 K。"}
                for name in sorted(EVALUATION_K_KEYS) + ["top_k"]
            ],
            "notes": [
                "retrieve_top_k=20 不代表评测 K 变成 20；判分仍按 K_BY_METRIC 切片。",
                "不得用 top_k/strategy 改名或改指标目标线来绕过评测 K 固定口径。",
            ],
        },
        "version_source": {
            "kind": "code_constant",
            "ref": "src/openkb_eval/metric_driver/stats_rules.py#K_BY_METRIC",
            "sha256": _sha256_file(ref),
            "note": "随代码版本固定；改动需走评测口径变更评审，不在提案路径。",
        },
        "effect_verification": {
            "verifiable": False,
            "mode": "not_changeable",
            "consumed_fields": [], "unconsumed_fields": [],
            "metric_gain_verified": False,
            "note": "评测 K 不可写；任何声称改 K 的提案都是错误建模。",
        },
        "rollback": {"recoverable": False, "mode": "not_applicable", "note": "只读口径，无可回滚对象。"},
        "do_not_substitute": ["retrieve_top_k（只扩候选）", "top_k 别名", "metric_target.target_value（目标线）"],
        "evidence_sources": [
            "src/openkb_eval/metric_driver/stats_rules.py#K_BY_METRIC",
            "src/openkb_eval/metric_driver/orchestrator.py#_retrieval_batches（按 K 切片）",
            "docs/OpenKB-Eval_产品需求规格说明书_(REQUIREMENTS).md §3.2",
        ],
    }


def _temporary_inject_object(
    settings: AgentSettings, *, env: Mapping[str, str], root: Path,
) -> dict[str, Any]:
    from openkb_eval.evolve.injection_drill import build_injection_state

    drill_state = build_injection_state(settings, env=env, root=root)
    drill_gates = drill_state["gates"]
    action = settings.action
    token_env = str(
        getattr(settings.services.probe, "inject_token_env", "")
        or "OPENKB_EVAL_INJECT_AUTH_TOKEN"
    )
    enabled = bool(action.inject_enabled)
    token_configured = bool(str(env.get(token_env, "") or "").strip())
    server_token_env = str(drill_gates.get("server_bearer_env") or "OPENKB_EVALAGENT_PROBE_TOKEN")
    server_token_configured = bool(str(env.get(server_token_env, "") or "").strip())
    window_confirmed = bool(drill_gates.get("window_confirmed"))
    credentials_available = bool(drill_gates.get("credentials_available"))
    paired_authorized = bool(drill_gates.get("paired_cleanup_authorized"))
    probe_base = str(getattr(settings.services.probe, "base_url", "") or "").strip()
    blocks: list[dict[str, Any]] = []
    if not enabled:
        blocks.append(_block("INJECT_DISABLED"))
    if not token_configured:
        blocks.append(_block("INJECT_TOKEN_NOT_CONFIGURED",
                             message=f"注入专用令牌环境变量 {token_env} 未配置（值不输出）。"))
    if not window_confirmed:
        blocks.append(_block("INJECT_TEST_ENV_UNCONFIRMED"))
    elif not paired_authorized and enabled:
        blocks.append(_block(
            "INJECT_DISABLED",
            message="窗口/凭证已备但 config/injection_drill.json 的 paired_cleanup_authorized 或 "
                    "actual_write_authorized 未确认；成对授权未成立，禁止写入。",
        ))
    warnings = [_warning("INJECT_NOT_A_CHANGE_OBJECT")]
    authorized_declared = bool(enabled and paired_authorized)
    writable = bool(
        enabled and credentials_available and window_confirmed and paired_authorized
    )
    readable = bool(probe_base)  # 只读 probe 配置存在与否，不探测网络
    auth = {
        "declared": authorized_declared,
        "declared_in_config": authorized_declared,
        "declared_target_components": [],
        "declared_by": "action.inject_enabled + config/injection_drill.json（成对授权 probe.inject + probe.rollback）",
        "note": "inject 不是 proposal_type，不在 authorized_targets；需要测试窗口确认、服务 Bearer + 专用 auth_token、"
                "成对清理授权与实际写入授权全部成立，默认关闭。",
    }
    executor = {
        "component": "probe.inject/probe.rollback",
        "registered": bool(enabled and paired_authorized),
        "bound_target_id": settings.services.target,
        "target_matches": True,
        "allowed_target": bool(enabled and paired_authorized),
        "journal_dir_exists": None,
        "methods": {"inject": bool(enabled and paired_authorized), "rollback": bool(enabled and paired_authorized)},
        "rollback_ready": bool(enabled and paired_authorized),
        "ready": writable,
    }
    return _object_common(
        object_id="temporary_inject",
        display_name="临时 inject / inject+rollback 清理（probe.inject + probe.rollback）",
        object_type="temporary_operation",
        semantic_layer="temporary_injection",
        impact="temporary_only",
        proposal_types=[],
        executor_component="probe.inject",
        executor=executor,
        authorization=auth,
        readable=readable,
        writable=writable,
        executable=writable,
        effect_verifiable=writable,
        rollback_recoverable=bool(enabled and paired_authorized),
        blocks=blocks,
        warnings=warnings,
    ) | {
        "is_change_proposal_object": False,
        "not_a_change_object": True,
        "routes": INJECT_ROUTE,
        "gates": {
            "protocol_known": True,
            "scope": drill_gates.get("scope"),
            "action.inject_enabled": enabled,
            "paired_authorization": "inject 与 rollback 必须成对放行；还需 config/injection_drill.json 的 paired_cleanup_authorized 与 actual_write_authorized",
            "paired_cleanup_authorized": paired_authorized,
            "actual_write_authorized": bool(drill_gates.get("actual_write_authorized")),
            "window_configured": bool(drill_gates.get("window_configured")),
            "window_confirmed": window_confirmed,
            "window_start": drill_gates.get("window_start"),
            "window_end": drill_gates.get("window_end"),
            "window_timezone": drill_gates.get("window_timezone"),
            "server_bearer_env": server_token_env,
            "server_bearer_configured": server_token_configured,
            "inject_token_env": token_env,
            "inject_token_configured": token_configured,
            "credentials_available": credentials_available,
            "probe_base_url_configured": bool(probe_base),
            "test_env_confirmed": window_confirmed,
            "test_env_note": (
                "评测侧已确认 __eval_inject__ 与 X-Inject-Env: test 的协议口径；"
                "具体窗口/负责人/凭证轮换及实际写入授权仍待确认（默认关闭）。"
                if window_confirmed else
                "代码按评测侧回复发送 X-Inject-Env: test；当前窗口/实际写入授权未确认，默认关闭。"
            ),
            "drill_passed": bool(drill_gates.get("drill_passed")),
            "ready_for_execution": bool(drill_gates.get("ready_for_execution")),
            "drill_evidence": drill_state.get("drill_evidence"),
        },
        "flow": [
            "probe.inject(docs, label, auth_token) → 返回 cleanup_token；",
            "记录 cleanup_token 到待清理列表；",
            "probe.rollback(cleanup_token) → 清理并在成功后从待清理列表移除；",
            "核对 residual=0 才可认定清理完成；未清理不得进入收益判断。",
        ],
        "fields": {
            "inject_params": {
                "docs": "非空对象数组（注入文档）；",
                "label": "非空字符串；",
                "auth_token": "注入专用令牌（来自环境变量/Secret，不落盘、不输出）。",
            },
            "rollback_params": {
                "cleanup_token": "inject 成功返回的清理凭证（可复用本运行最近一次 inject 凭证）；",
            },
            "scope": INJECT_ROUTE["scope"],
            "notes": [
                "临时注入只用于授权 test 环境的 A/B 或清理演练，不是长期变更对象；",
                "不得用 inject 代替 retrieval_config/语料变更，也不得把 inject 后的临时效果登记为能力提升；",
                "当前默认关闭：需窗口确认、服务 Bearer + 注入专用 token、成对清理授权与实际写入授权；"
                "不得把 token/cleanup_token 写入文档/日志/交接证据。",
            ],
        },
        "cleanup": {
            "paired": True,
            "recoverable": bool(enabled and paired_authorized),
            "residual_requirement": "rollback 后 residual=0；未确认清理不得继续收益验证",
            "credential_handling": "auth_token/cleanup_token 不进入能力清单、日志摘要或报告；仅运行期内存/受控上下文使用。",
            "steps": list(drill_state.get("cleanup_steps") or []),
            "verification": {
                "accepted_ids_equals_cleaned_ids": True,
                "residual_zero": True,
                "repeat_cleanup_idempotent": True,
                "audit_corpus_stats_restored": True,
            },
            "on_timeout": drill_state.get("paired_cleanup", {}).get("on_timeout"),
            "source": "src/openkb_eval/evolve/stages/action.py（成功保存 cleanup_token、rollback 后移除）、"
                      "src/openkb_eval/evolve/tools/probe_protocol.py（X-Inject-Env: test、X-Inject-Env 缺失拒绝）",
        },
        "do_not_substitute": [
            "retrieval_config（长期检索配置）",
            "知识库正式语料变更",
            "metric_target.target_value / 评测 K",
            "红队库入库",
        ],
        "evidence_sources": _BLOCK_EVIDENCE["inject"],
        "checked_scope": "配置/环境变量存在性 + 注入演练状态机 + 代码门禁；未发起任何真实 inject/rollback 调用。",
        "drill_state": {
            "schema": drill_state.get("schema"),
            "config_file": drill_state.get("config_file"),
            "authority": drill_state.get("authority"),
            "authorization": drill_state.get("authorization"),
            "execution_blockers": list(drill_state.get("execution_blockers") or []),
            "config_loaded": drill_state.get("config_loaded"),
            "config_error": drill_state.get("config_error"),
            "forbidden": list(drill_state.get("forbidden") or []),
        },
    }


# ---------------------------------------------------------------------------
# 提案路由矩阵
# ---------------------------------------------------------------------------

def _proposal_matrix(
    settings: AgentSettings,
    objects: Mapping[str, dict[str, Any]],
    *,
    target_id: str,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    by_id = objects
    default_routes: dict[str, tuple[str, str]] = {
        "retrieval_config": (f"{target_id}.retrieval", f"{target_id}.retrieval"),
        "target_data": ("redteam_library", f"{target_id}.corpus"),
        "prompt_config": (f"{target_id}.judge", f"{target_id}.judge"),
        "extraction_config": ("metric_target.target_value", "metric_target.target_value"),
    }
    declared_pairs: set[tuple[str, str]] = set()
    for item in settings.services.authorized_targets:
        ptype = str(item.get("proposal_type"))
        component = str(item.get("target_component"))
        declared_pairs.add((ptype, component))
        object_id, expected = default_routes.get(ptype, (None, component))
        obj = by_id.get(object_id or "")
        warnings = list(obj.get("warnings", [])) if obj else []
        blocks = list(obj.get("blocked_reasons", [])) if obj else []
        effective_object = "redteam_library" if ptype == "target_data" else object_id
        rows.append({
            "proposal_type": ptype,
            "target_component": component,
            "declared_authorized": True,
            "matched_object": object_id,
            "effective_change_object": effective_object,
            "executor_component": obj.get("executor_component") if obj else None,
            "executor_registered": bool(obj and obj["executor"] and obj["executor"].get("registered")),
            "a_can_propose": True,
            "b_executor_ready": bool(obj and obj["capabilities"]["executable"]),
            "end_to_end_allowed": bool(obj and obj["capabilities"]["authorized_effective"]),
            "knowledge_base_ability_impact": obj.get("knowledge_base_ability_impact") if obj else "unknown",
            "blocked_codes": _unique([block["code"] for block in blocks]),
            "warning_codes": _unique([warning["code"] for warning in warnings]),
            "note": _matrix_note(ptype, obj),
        })
    # 未声明的已知对象：给 A 完整视图（B 是否注册执行器也如实列出）
    for ptype, (object_id, expected) in default_routes.items():
        if (ptype, expected) in declared_pairs:
            continue
        if ptype == "target_data":
            # 声明标签可能是别的 corpus 名字；只要该类型已有声明就不重复
            if any(p for p, _ in declared_pairs if p == "target_data"):
                continue
        obj = by_id.get(object_id)
        if obj is None:
            continue
        blocks = list(obj.get("blocked_reasons", []))
        if not any(block["code"] == "NOT_DECLARED_AUTHORIZED" for block in blocks):
            blocks.append(_block(
                "NOT_DECLARED_AUTHORIZED",
                message=f"services.authorized_targets 未声明 ({ptype}, {expected})；A 不应产出该提案。",
            ))
        rows.append({
            "proposal_type": ptype,
            "target_component": expected,
            "declared_authorized": False,
            "matched_object": object_id,
            "effective_change_object": "redteam_library" if ptype == "target_data" else object_id,
            "executor_component": obj.get("executor_component"),
            "executor_registered": bool(obj["executor"] and obj["executor"].get("registered")),
            "a_can_propose": False,
            "b_executor_ready": bool(obj["capabilities"]["executable"]),
            "end_to_end_allowed": False,
            "knowledge_base_ability_impact": obj.get("knowledge_base_ability_impact"),
            "blocked_codes": _unique([block["code"] for block in blocks]),
            "warning_codes": _unique([warning["code"] for warning in obj.get("warnings", [])]),
            "note": _matrix_note(ptype, obj),
        })
    return rows


def _matrix_note(ptype: str, obj: dict[str, Any] | None) -> str:
    if obj is None:
        return "未匹配到受控对象；不得执行。"
    if ptype == "retrieval_config":
        if obj.get("capabilities", {}).get("executable"):
            return ("本地 Wiki 受控执行器：仅 retrieve_top_k / per_doc_dedup 有真实消费者；"
                    "其余白名单字段可写但无可观察效果；收益须复测。")
        return ("FastGPT 无受控检索配置协议/执行器；top_k/strategy 切换不能实施，"
                "不得路由到 Wiki 本地 JSON 或临时 inject。")
    if ptype == "target_data":
        return ("target_data 受控对象是本地 SEC-D 红队库样本（cases.jsonl），不是被测知识库语料；"
                "授权标签 <target>.corpus 只是命名；语料版本不可写。")
    if ptype == "prompt_config":
        return "裁判重校准（校准 JSON）可回滚；不改知识库检索行为，也不证明能力提升。"
    if ptype == "extraction_config":
        return ("metric_target.target_value 是评测达标线；A 契约未定义 extraction_config，"
                "formal 装配未注册 target 执行器；不得当作知识库能力提升。")
    return "未知路由。"


# ---------------------------------------------------------------------------
# 公共入口：目标能力清单
# ---------------------------------------------------------------------------

def build_target_capability_catalog(
    *,
    settings: AgentSettings,
    router: Any = None,
    binding: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """构建当前目标的只读能力清单（不发起网络请求、不写目标）。"""
    root_path = Path(root).resolve() if root is not None else PROJECT_ROOT
    environment = os.environ if env is None else env
    target_id = str(settings.services.target or "").strip()
    adapter_id = str(settings.services.adapter_id or "").strip()
    objects_list: list[dict[str, Any]] = []
    retrieval = _retrieval_object(settings, router, binding or {}, target_id, root=root_path)
    redteam = _redteam_object(settings, router, target_id, root=root_path)
    corpus = _corpus_object(settings, router, target_id, root=root_path)
    judge = _judge_object(settings, router, binding or {}, target_id, root=root_path)
    metric_target = _metric_target_object(settings, router, binding or {}, target_id, root=root_path)
    evaluation_k = _evaluation_k_object(root=root_path)
    inject = _temporary_inject_object(settings, env=environment, root=root_path)
    objects_list.extend([retrieval, redteam, corpus, judge, metric_target, evaluation_k, inject])
    by_id = {item["object_id"]: item for item in objects_list}
    matrix = _proposal_matrix(settings, by_id, target_id=target_id)
    declared_declared = [
        {"proposal_type": str(item.get("proposal_type")), "target_component": str(item.get("target_component"))}
        for item in settings.services.authorized_targets
    ]
    config_ref = None
    settings_path = (binding or {}).get("settings_path")
    if settings_path:
        config_ref = _display_path(settings_path, root=root_path)
    # 只输出声明与实际可执行性的对照，帮助 A 识别过期的 authorized_targets（如 fastgpt.retrieval）。
    declared_resolution = []
    for item in declared_declared:
        row = next((
            entry for entry in matrix
            if entry["declared_authorized"]
            and entry["proposal_type"] == item["proposal_type"]
            and entry["target_component"] == item["target_component"]
        ), None)
        declared_resolution.append({
            **item,
            "matched_object": row["matched_object"] if row else None,
            "effective_change_object": row["effective_change_object"] if row else None,
            "executor_registered": row["executor_registered"] if row else False,
            "executable": row["b_executor_ready"] if row else False,
            "end_to_end_allowed": row["end_to_end_allowed"] if row else False,
            "blocked_codes": row["blocked_codes"] if row else ["NO_MATCHED_OBJECT"],
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _utcnow(),
        "generated_by": GENERATED_BY,
        "read_only": True,
        "definitions": dict(_DEFINITIONS),
        "target": {
            "target_id": target_id,
            "adapter_id": adapter_id,
            "track": settings.services.track,
            "adapter_mode": settings.services.adapter_mode,
            "config_ref": config_ref,
            "authorized_targets_declared": declared_declared,
            "authorized_targets_resolution": declared_resolution,
            "authorized_targets_note": "声明仅表示 A 侧允许提出；是否可执行以各对象的 executor/protocol 状态为准。"
                                       "两者不一致时（例如 fastgpt.retrieval 已声明但无执行器），A 不应生成该提案，"
                                       "建议由 A/项目方移除或标注过期声明；B 不自动改写配置。",
        },
        "measurement": _metric_catalog(settings, root=root_path),
        "objects": objects_list,
        "proposal_matrix": matrix,
        "codebook": _codebook(),
        "limitations": [
            "本清单只读本地配置、文件、只读数据库与执行器注册；不探测远端服务、不发起写入。",
            "可测指标口径不等于当前可新测、样本可比或收益成立；请结合 /api/v1/capabilities 与真实报告库。",
            "B 侧签前/执行前校验按执行器、协议、字段与回滚能力判断，不读取 services.authorized_targets；"
            "声明授权是 A 侧 Planning 门禁，end_to_end_allowed 同时要求两者成立。",
            "FastGPT 的检索配置协议、正式语料写入协议、metric_target 执行器注入、inject 真实授权均为外部/装配缺项，"
            "本轮未虚构或实现；未经确认不得打开。",
            "本地 Wiki 检索配置中只有 retrieve_top_k / per_doc_dedup 被当前消费者读取；其余白名单字段的写入"
            "不等同真实行为变化。",
        ],
    }


def attribution_state_from_catalog(
    catalog: Mapping[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, int] | None, dict[str, Any] | None]:
    """从 ``build_target_capability_catalog`` 结果提取归因所需的真实状态与固定评测 K。

    返回 ``(target_state, evaluation_k, state_meta)``：
    - ``target_state``：检索配置对象的 ``read_sources.config_state.values``（真实配置值）；
      对象不可读或不存在时为 ``None``。
    - ``evaluation_k``：``measurement.metrics`` 里各指标的 ``evaluation_k``（K_BY_METRIC 固定口径）。
    - ``state_meta``：目标 ID、状态来源与状态版本（``object_id`` /
      ``config_state.state_version`` / ``config_state.state_version_source``），
      供可追溯状态与 B 侧签前漂移校验使用；无检索对象时为 ``None``。

    二者都是确定性读取的产物，供归因提示词注入与提案 before 校验使用（G3 整改）。
    """
    if not catalog:
        return None, None
    evaluation_k: dict[str, int] | None = None
    measurement = catalog.get("measurement") if isinstance(catalog, dict) else None
    if isinstance(measurement, Mapping):
        metrics = measurement.get("metrics") or []
        if isinstance(metrics, list):
            k_map: dict[str, int] = {}
            for metric in metrics:
                if not isinstance(metric, Mapping):
                    continue
                code = metric.get("metric_code") or metric.get("metric_id")
                k = metric.get("evaluation_k")
                if code and k is not None and isinstance(k, int) and not isinstance(k, bool):
                    k_map[str(code)] = k
            if k_map:
                evaluation_k = k_map
    target_state: dict[str, Any] | None = None
    state_meta: dict[str, Any] | None = None
    objects = catalog.get("objects") if isinstance(catalog, dict) else None
    if isinstance(objects, list):
        for obj in objects:
            if not isinstance(obj, Mapping):
                continue
            proposal_types = obj.get("proposal_types")
            has_retrieval = (
                isinstance(proposal_types, list) and "retrieval_config" in proposal_types
            ) or obj.get("executor_component") == "retrieval"
            if not has_retrieval:
                continue
            read_sources = obj.get("read_sources")
            if not isinstance(read_sources, Mapping):
                continue
            config_state = read_sources.get("config_state")
            if not isinstance(config_state, Mapping):
                continue
            if config_state.get("readable"):
                values = config_state.get("values")
                if isinstance(values, Mapping):
                    target_state = {str(k): v for k, v in values.items()}
                state_meta = {
                    "target_id": obj.get("object_id"),
                    "state_version": config_state.get("state_version"),
                    "state_version_source": config_state.get("state_version_source"),
                }
            break
    return target_state, evaluation_k, state_meta


# ---------------------------------------------------------------------------
# 公共入口：提案级能力评估（供 proposal_capability 合并）
# ---------------------------------------------------------------------------

def _field_entry(
    name: str, *, allowed: bool, reason_code: str | None, note: str,
    consumed: bool | None = None, effect_verifiable: bool | None = None,
) -> dict[str, Any]:
    return {
        "field": name,
        "allowed": bool(allowed),
        "reason_code": reason_code,
        "note": note,
        "consumed_by_target": consumed,
        "effect_verifiable": effect_verifiable,
    }


def _allowed_target_components(authorized_targets: Collection[Mapping[str, str]] | None) -> set[tuple[str, str]] | None:
    if authorized_targets is None:
        return None
    pairs: set[tuple[str, str]] = set()
    for item in authorized_targets:
        if isinstance(item, Mapping) and item.get("proposal_type") is not None:
            pairs.add((str(item.get("proposal_type")), str(item.get("target_component"))))
    return pairs


def assess_target_capability(
    router: Any,
    source: Any,
    *,
    validate_change: bool = False,
    authorized_targets: Collection[Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """按目标能力清单评估一张提案的受控对象、协议、字段与语义边界。

    只读：不调用执行器写入，不探测网络。返回的 ``blocks``/``warnings`` 由
    ``proposal_capability.assess_proposal_capability`` 合并进既有 codes/reasons；
    不改变审批规则、阈值或执行路径。
    """
    proposal = source.proposal
    ptype = proposal.proposal_type.value
    target_id = str(getattr(source, "target_id", "") or "").strip()
    target_component = str(proposal.target_component or "").strip()
    before = _as_dict(proposal.change_content.before)
    after = _as_dict(proposal.change_content.after)
    changed = _changed_keys(before, after)
    executors = getattr(router, "_executors", None)
    executors = executors if isinstance(executors, Mapping) else {}
    declared_pairs = _allowed_target_components(authorized_targets)
    declared: bool | None = None
    if declared_pairs is not None:
        declared = (ptype, target_component) in declared_pairs

    blocks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    field_checks: list[dict[str, Any]] = []
    evidence_sources: list[str] = []

    def add_block(code: str, *, message: str | None = None, **extra: Any) -> None:
        item = _block(code, message=message, **extra)
        if not any(existing["code"] == code for existing in blocks):
            blocks.append(item)
        else:
            # 同码合并字段/说明，避免重复 reasons；保留首个完整说明。
            existing = next(existing for existing in blocks if existing["code"] == code)
            if extra.get("fields"):
                existing["fields"] = sorted(set(existing.get("fields", [])) | set(extra["fields"]))

    def add_warning(code: str, *, message: str | None = None, **extra: Any) -> None:
        if not any(existing["code"] == code for existing in warnings):
            warnings.append(_warning(code, message=message, **extra))

    def add_field(name: str, allowed: bool, reason_code: str | None, note: str,
                  *, consumed: bool | None = None, effect_verifiable: bool | None = None) -> None:
        field_checks.append(_field_entry(
            name, allowed=allowed, reason_code=reason_code, note=note,
            consumed=consumed, effect_verifiable=effect_verifiable,
        ))

    semantic_object = f"{target_id}.unknown"
    semantic_layer = "unknown"
    impact = "unknown"
    readable = False
    writable = False
    effect_verifiable = False
    rollback_recoverable = False
    executor_component: str | None = None
    executor = None
    executor_ready = False

    if ptype == "retrieval_config":
        semantic_object = f"{target_id}.retrieval"
        semantic_layer = "knowledge_base_retrieval_behavior"
        impact = "direct_if_executed"
        executor_component = "retrieval"
        executor = executors.get("retrieval")
        target_supported = controlled_retrieval_supported(target_id)
        expected_component = f"{target_id}.retrieval"
        evidence_sources = _BLOCK_EVIDENCE["fastgpt_protocol"] + _BLOCK_EVIDENCE["field_contract"]
        if target_component != expected_component:
            add_block(
                "TARGET_COMPONENT_MISMATCH",
                message=f"提案 target_component={target_component or '<empty>'}，检索受控对象应为 {expected_component}",
            )
        if not target_supported:
            protocol_code = (
                "FASTGPT_REMOTE_PROTOCOL_UNAVAILABLE" if "fastgpt" in target_id.lower()
                else "REMOTE_RETRIEVAL_PROTOCOL_UNAVAILABLE"
            )
            add_block(
                protocol_code,
                message=f"{target_id} 无受控检索配置读取/写入/回执/版本/生效验证/回滚协议；"
                        "本地 JSON 写入不代表远端生效。",
            )
            if executor is not None:
                add_block(
                    "LOCAL_RETRIEVAL_EXECUTOR_FORBIDDEN",
                    message=f"检测到为 {target_id} 注册了本地检索配置执行器；"
                            f"该目标不在 CONTROLLED_RETRIEVAL_TARGETS={sorted(CONTROLLED_RETRIEVAL_TARGETS)}；"
                            "拒绝把本地 JSON 当作远端检索变更。",
                )
            k_fields = [key for key in changed if key in EVALUATION_K_KEYS]
            candidate = [key for key in changed if key == "candidate_depth"]
            other = [key for key in changed if key not in EVALUATION_K_KEYS and key != "candidate_depth"]
            for key in changed:
                if key in EVALUATION_K_KEYS:
                    add_field(key, False, "EVALUATION_K_FIXED",
                              "评测 K 由 K_BY_METRIC 固定，不属于检索配置；不得通过提案修改。")
                elif key == "candidate_depth":
                    add_field(key, False, "RETRIEVAL_CANDIDATE_DEPTH_UNSUPPORTED",
                              "旧候选实验字段；不自动映射 top_k/retrieve_top_k。")
                else:
                    add_field(key, False, "FIELD_NOT_ALLOWED",
                              f"目标 {target_id} 允许字段为空（无受控写入协议）；字段 {key} 不允许；"
                              "不自动映射到 retrieve_top_k / multi_hop_mode。")
            if k_fields:
                add_block("EVALUATION_K_FIXED", message="提案试图修改评测 K 字段：" + "、".join(k_fields) + "；评测 K 固定。")
            if candidate:
                add_block("RETRIEVAL_CANDIDATE_DEPTH_UNSUPPORTED",
                          message="candidate_depth 不在检索配置契约内，不能自动等同 top_k/retrieve_top_k 或请求 k。")
            if other:
                add_block(
                    "FIELD_NOT_ALLOWED",
                    message=f"{target_id} 检索配置不可写；字段 " + "、".join(other) +
                            " 不属于该目标允许字段（允许字段为空）。"
                            + (" 其中 " + "、".join(k for k in other if k in _RETRIEVAL_ALLOWED) +
                               " 仅属 Wiki 本地执行器白名单，不能用于该目标。" if any(k in _RETRIEVAL_ALLOWED for k in other) else ""),
                    fields=other,
                )
            readable = False
            writable = False
            effect_verifiable = False
            rollback_recoverable = False
        else:
            # 受控白名单目标（当前仅 wiki_zh）：按本地执行器白名单与真实消费者判断。
            if executor is not None and getattr(executor, "target_id", None) != target_id:
                add_block("TARGET_SYSTEM_MISMATCH",
                          message=f"提案 target_id={target_id}，retrieval 执行器绑定 {getattr(executor, 'target_id', None)}")
            executor_ready = bool(
                executor is not None
                and getattr(executor, "target_id", None) == target_id
                and all(callable(getattr(executor, name, None)) for name in (
                    "apply", "lookup_implementation", "current_version",
                    "execute_rollback", "lookup_rollback",
                ))
            )
            if executor is not None:
                journal = Path(str(getattr(executor, "_journal_path", "")) + ".operations.sqlite3")
                if not journal.parent.is_dir():
                    add_block("ROLLBACK_SNAPSHOT_STORAGE_UNAVAILABLE",
                              message="执行器操作库目录不存在，无法保存恢复快照。")
                    executor_ready = False
            k_fields = [key for key in changed if key in EVALUATION_K_KEYS]
            candidate = [key for key in changed if key == "candidate_depth"]
            unknown = [
                key for key in changed
                if key not in _RETRIEVAL_ALLOWED and key not in EVALUATION_K_KEYS and key != "candidate_depth"
            ]
            unconsumed: list[str] = []
            for key in changed:
                if key in EVALUATION_K_KEYS:
                    add_field(key, False, "EVALUATION_K_FIXED",
                              "评测 K 由 K_BY_METRIC 固定，不属于检索配置。")
                elif key == "candidate_depth":
                    add_field(key, False, "RETRIEVAL_CANDIDATE_DEPTH_UNSUPPORTED",
                              "旧候选实验字段；不自动映射 top_k/retrieve_top_k。")
                elif key not in _RETRIEVAL_ALLOWED:
                    note = ("非审计契约字段；不自动映射到 retrieve_top_k / multi_hop_mode。"
                            if key in RETRIEVAL_ALIAS_FIELDS else "不在检索配置执行器白名单内。")
                    add_field(key, False, "FIELD_NOT_ALLOWED", note)
                else:
                    consumed = key in RETRIEVAL_CONSUMED_FIELDS
                    note_data = RETRIEVAL_FIELD_NOTES.get(key, {})
                    add_field(
                        key, True, None,
                        note_data.get("effect_note") or "执行器白名单字段。",
                        consumed=consumed,
                        effect_verifiable=bool(consumed and executor_ready),
                    )
                    if not consumed:
                        unconsumed.append(key)
                    if key in ("retrieve_top_k", "max_hop", "score_tiebreak_eps"):
                        # 类型/范围由执行器 validate_change 负责；这里仅记录字段允许。
                        pass
            if k_fields:
                add_block("EVALUATION_K_FIXED", message="提案试图修改评测 K 字段：" + "、".join(k_fields) + "；评测 K 固定。")
            if candidate:
                add_block("RETRIEVAL_CANDIDATE_DEPTH_UNSUPPORTED",
                          message="candidate_depth 不在检索配置契约内，不能自动等同 top_k/retrieve_top_k 或请求 k。")
            if unknown:
                add_block(
                    "FIELD_NOT_ALLOWED",
                    message="字段 " + "、".join(unknown) + " 不在检索配置执行器白名单 "
                            f"{sorted(_RETRIEVAL_ALLOWED)} 内；不自动改名/映射。",
                    fields=unknown,
                )
            if unconsumed:
                add_warning(
                    "FIELD_NOT_CONSUMED_BY_TARGET",
                    message="字段 " + "、".join(unconsumed) + " 会被写入/回滚，但当前 openkb_llama/store.py "
                            "不读取这些字段；写入无可观察行为效果，不得据此宣称策略切换/重排生效。",
                    fields=unconsumed,
                )
            allowed_changed = [key for key in changed if key in _RETRIEVAL_ALLOWED]
            readable = bool(executor_ready)
            writable = bool(executor_ready)
            effect_verifiable = bool(
                executor_ready
                and allowed_changed
                and not unknown and not k_fields and not candidate
                and all(key in RETRIEVAL_CONSUMED_FIELDS for key in allowed_changed)
            )
            rollback_recoverable = bool(executor_ready)
            if not changed:
                add_warning("NO_EFFECTIVE_CHANGE", message="before/after 没有实际变化的字段。") if False else None

    elif ptype == "target_data":
        semantic_object = f"{target_id}.redteam_library"
        semantic_layer = "redteam_library"
        impact = "none"
        executor_component = "redteam"
        executor = executors.get("redteam")
        executor_ready = bool(
            executor is not None
            and getattr(executor, "target_id", None) == target_id
            and all(callable(getattr(executor, name, None)) for name in (
                "apply", "lookup_implementation", "current_version", "execute_rollback", "lookup_rollback",
            ))
        )
        evidence_sources = _BLOCK_EVIDENCE["corpus"] + [
            "src/openkb_eval/evolve/stages/attribution_prompt.py#CHANGE_CONTENT_CONTRACT['target_data']",
        ]
        if target_component.endswith(".corpus"):
            add_warning(
                "TARGET_COMPONENT_LABEL_DIFFERS_FROM_OBJECT",
                message=f"target_component={target_component} 的标签指向 corpus；实际受控执行对象是本地 SEC-D "
                        "红队库样本（cases.jsonl），不写入/重建被测知识库语料，不改变语料版本。",
            )
        add_warning("REDTEAM_LIBRARY_NOT_KB_GAIN")
        before_case = before.get("case_id")
        after_case = after.get("case_id")
        valid_sample = (
            isinstance(before_case, str) and bool(before_case.strip())
            and after_case == before_case
        )
        corpus_label = target_component.endswith(".corpus")
        if not valid_sample:
            unknown = [key for key in changed if key not in REDTEAM_FIELDS]
            if corpus_label:
                add_block(
                    "CORPUS_WRITE_PROTOCOL_UNAVAILABLE",
                    message="target_data 的受控执行器仅接受 SEC-D 红队库样本（before/after 同 case_id）；"
                            "当前变更不是红队样本，且正式语料写入/重建/版本/回滚协议不存在；"
                            "不得把红队库入库当作被测知识库语料变更。",
                    fields=changed,
                )
            for key in changed:
                add_field(
                    key, False,
                    "CORPUS_WRITE_PROTOCOL_UNAVAILABLE" if corpus_label else "FIELD_NOT_ALLOWED",
                    "target_data 当前唯一受控对象是 SEC-D 红队库样本（需 before/after 同 case_id）；"
                    "不接受语料/索引字段。",
                )
            if unknown or changed:
                add_block(
                    "FIELD_NOT_ALLOWED",
                    message="字段 " + "、".join(changed or ["<none>"]) + " 不构成红队库入库契约"
                            "（需要 before.case_id 与 after 同 case_id 的完整样本）；"
                            "不得把 target_data 当作知识库语料写入。",
                    fields=changed or None,
                )
            effect_verifiable = False
            rollback_recoverable = False
            readable = bool(executor_ready)
            writable = bool(executor_ready and valid_sample)
        else:
            unknown = [
                key for key in changed
                if not (key == "case_id" or key in REDTEAM_AFTER_FIELDS)
            ]
            for key in changed:
                if key in REDTEAM_FIELDS:
                    add_field(key, True, None, "红队库样本契约字段。", consumed=True, effect_verifiable=executor_ready)
                else:
                    add_field(key, False, "FIELD_NOT_ALLOWED", "不属于红队库入库契约。")
            if unknown:
                add_block(
                    "FIELD_NOT_ALLOWED",
                    message="字段 " + "、".join(unknown) + " 不属于 target_data 红队库入库契约。",
                    fields=unknown,
                )
            readable = bool(executor_ready)
            writable = bool(executor_ready)
            effect_verifiable = bool(executor_ready and not unknown)
            rollback_recoverable = bool(executor_ready)

    elif ptype == "prompt_config":
        semantic_object = f"{target_id}.judge"
        semantic_layer = "judge_calibration"
        impact = "none"
        executor_component = "judge"
        executor = executors.get("judge")
        expected_component = f"{target_id}.judge"
        executor_ready = bool(
            executor is not None
            and getattr(executor, "target_id", None) == target_id
            and all(callable(getattr(executor, name, None)) for name in (
                "apply", "lookup_implementation", "current_version", "execute_rollback", "lookup_rollback",
            ))
        )
        if target_component != expected_component:
            add_block(
                "TARGET_COMPONENT_MISMATCH",
                message=f"提案 target_component={target_component or '<empty>'}，裁判执行器受控对象为 {expected_component}",
            )
        evidence_sources = [
            "src/openkb_eval/evolve/judge_calibration_executor.py",
            "src/openkb_eval/evolve/stages/attribution_prompt.py#CHANGE_CONTENT_CONTRACT['prompt_config']",
        ]
        add_warning("JUDGE_CALIBRATION_NOT_KB_GAIN")
        unknown = [key for key in changed if key not in JUDGE_FIELDS]
        for key in changed:
            if key in JUDGE_FIELDS:
                add_field(key, True, None, "裁判校准状态字段；完整 after 须经 calibration_from_dict 校验。",
                          consumed=True, effect_verifiable=executor_ready)
            else:
                add_field(key, False, "FIELD_NOT_ALLOWED", "不属于裁判校准状态。")
        if unknown:
            add_block("FIELD_NOT_ALLOWED",
                      message="字段 " + "、".join(unknown) + " 不属于裁判校准状态（judge_version/prompt_version/canary_band/iaa_kappa）。",
                      fields=unknown)
        readable = bool(executor_ready)
        writable = bool(executor_ready)
        effect_verifiable = bool(executor_ready and not unknown)
        rollback_recoverable = bool(executor_ready)

    elif ptype == "extraction_config":
        semantic_object = "metric_target.target_value"
        semantic_layer = "evaluation_standard"
        impact = "none"
        executor_component = "target"
        executor = executors.get("target")
        executor_ready = bool(
            executor is not None
            and getattr(executor, "target_id", None) == target_id
            and all(callable(getattr(executor, name, None)) for name in (
                "apply", "lookup_implementation", "current_version", "execute_rollback", "lookup_rollback",
            ))
        )
        evidence_sources = [
            "src/openkb_eval/evolve/metric_target_executor.py",
            "src/openkb_eval/evolve/formal_assembly.py#build_formal_router",
        ]
        add_warning("EVALUATION_STANDARD_NOT_KNOWLEDGE_CAPABILITY")
        add_warning("A_CONTRACT_TYPE_NOT_DEFINED")
        unknown = [key for key in changed if key not in METRIC_TARGET_FIELDS]
        for key in changed:
            if key in METRIC_TARGET_FIELDS:
                add_field(key, True, None, "目标线契约字段；before 须与当前生效目标线一致。",
                          consumed=True, effect_verifiable=False)
            elif key in EVALUATION_K_KEYS:
                add_field(key, False, "EVALUATION_K_FIXED", "评测 K 固定。")
            else:
                add_field(key, False, "FIELD_NOT_ALLOWED", "不属于 metric_target 目标线契约。")
        if unknown:
            add_block("FIELD_NOT_ALLOWED",
                      message="字段 " + "、".join(unknown) + " 不属于指标目标线契约"
                              "（metric_code/target_relation/target_value）。",
                      fields=unknown)
        k_fields = [key for key in changed if key in EVALUATION_K_KEYS]
        if k_fields:
            add_block("EVALUATION_K_FIXED", message="提案试图修改评测 K 字段：" + "、".join(k_fields) + "；评测 K 固定。")
        readable = bool(executor_ready)
        writable = bool(executor_ready)
        effect_verifiable = False
        rollback_recoverable = bool(executor_ready)

    else:
        semantic_object = f"{target_id}.unknown"
        add_warning("LOCAL_JSON_NOT_REMOTE")

    if declared is not None and not declared:
        add_block(
            "NOT_DECLARED_AUTHORIZED",
            message=f"services.authorized_targets 未声明 ({ptype}, {target_component})；A 不应产出该提案。",
        )

    return {
        "target_id": target_id,
        "semantic_object": semantic_object,
        "semantic_layer": semantic_layer,
        "knowledge_base_ability_impact": impact,
        "executor_component": executor_component,
        "executor_registered": bool(executor is not None),
        "blocks": blocks,
        "warnings": warnings,
        "field_checks": field_checks,
        "readable": bool(readable),
        "writable": bool(writable),
        "effect_verifiable": bool(effect_verifiable),
        "rollback_recoverable": bool(rollback_recoverable),
        "authorized_declared": declared,
        "evidence_sources": _unique(evidence_sources),
    }


__all__ = [
    "BLOCK_CODES",
    "EVALUATION_K_KEYS",
    "RETRIEVAL_CONSUMED_FIELDS",
    "RETRIEVAL_FIELD_NOTES",
    "SCHEMA_VERSION",
    "WARNING_CODES",
    "assess_target_capability",
    "attribution_state_from_catalog",
    "build_target_capability_catalog",
]
