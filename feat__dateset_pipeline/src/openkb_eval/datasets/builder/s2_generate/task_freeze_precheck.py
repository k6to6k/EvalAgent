"""冻结任务时补齐题目范围：TaskSpec 级预检（需求 103909）。

定位：TaskSpec 冻结（freeze）阶段的确定性预检——在调用模型之前核对
**产品/适用版本、逐项必答内容与必要证据**，缺证据或边界冲突的任务
**先退回调整**（RETURN_FOR_ADJUSTMENT），不进入生成队列。

复用入口：`d1_batch_freeze*` 冻结脚本在写入 frozen_manifest 前逐任务调用
`precheck_task_spec`；`pack_runner.run_batch` 前置同检（退回任务记
SKIPPED_PRECHECK_RETURN，不消耗请求额度）。

规则（零模型）：
- F1 THEME 语义冲突（97190-② 复检；T053 复现锚）：restriction_chunks 与
  keep/target 重叠 → 退回；
- F2 比较题版本证据缺失：知识点含比较版本词对，各版本词须出现在
  keep+contextual 证据文本中；
- F3 穷举题证据结构缺失：知识点要求完整名单，证据须含表格/列表结构
  （可承载逐项清单）；
- F4 档位题单位与端点：知识点含档位/比例/涨幅类词，证据须含≥2 组
  "数字+单位"；证据文本出现闭区间与"N<unit>以上"共享端点且无
  "（含/及以上"字样 → 边界冲突退回；
- F5 目标单元缺失（96283-② 复检）：单一对象任务 target_unit_ids 为空 → 退回。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

#: 预检处置：PASS=可冻结；RETURN_FOR_ADJUSTMENT=退回调整（不进生成队列）
DISPOSITION_PASS = "PASS"
DISPOSITION_RETURN = "RETURN_FOR_ADJUSTMENT"

#: 比较版本词（比较题逐版本必答；103909 需求 1）
_COMPARE_WORDS = (
    "计划一",
    "计划二",
    "标准版",
    "标准健告版",
    "免健告版",
    "年交版",
    "月交版",
    "新保",
    "转保",
)
#: 穷举意图（逐项列完整名单）
_EXHAUSTIVE_INTENT = re.compile(r"名单|清单|完整列出|逐项|分别有哪些|有哪些(机构|医院|诊所|疾病|药品|项目)")
#: 档位/比例意图（核单位与端点）
_TIER_INTENT = re.compile(r"档位|分档|保额|比例|涨幅|费率|窗口期|几次|次数")
#: 列表/表格结构标记（可承载穷举名单）
_LIST_STRUCTURE = re.compile(r"\||①|②|③|•|1\.|2\.|（一）|\\(一\\)")
#: 数字+单位（档位题证据要求 ≥2 组）
_NUM_UNIT = re.compile(r"\d+(?:\.\d+)?\s*(万|亿|元|%|折|天|日|次|岁|人|条|种|家|款|年|月|期)")
#: 区间端点重叠（退回调整；T053 同类问题之外的 0173 类边界）
_RANGE_CLOSED = re.compile(r"(\d+)\s*[-—~至]\s*(\d+)\s*(次|岁|天|日|元|万|%|人|年)")
_RANGE_OPEN_ABOVE = re.compile(r"(\d+)\s*(次|岁|天|日|元|万|%|人|年)\s*以上")
_EXPLICIT_INCLUSIVE = ("及以上", "含第", "（含", "(含", "包含本数")


@dataclass
class PrecheckReport:
    task_id: str
    disposition: str
    findings: list[dict[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.disposition == DISPOSITION_PASS


_HAN_RUN = re.compile(r"[一-鿿]{3,}")
#: 证据内丢字段模式（0165 形态：孤立"版"字——"（版）""年交 /（""版开放/版可/版仅""-版 ≈"）
_EVIDENCE_TOKEN_LOSS = re.compile(
    r"(?<![月年交\w])版\s*(开放|可|仅|费|≈)|（\s*版\s*）|\(\s*版\s*\)|年交\s*/\s*（|月交\s*/\s*（"
)


def _kp_fragments(kp: str, *, n: int = 4, cap: int = 16) -> list[str]:
    """知识点关键片段：汉字连续整段（≥n 字）与其 n-gram 滑窗的并集（去重限量）。"""
    out: list[str] = []
    seen: set[str] = set()

    def _add(g: str) -> None:
        if g and g not in seen and len(out) < cap:
            seen.add(g)
            out.append(g)

    for seg in _HAN_RUN.findall(kp or ""):
        if len(seg) >= n:
            _add(seg)
        for i in range(0, max(1, len(seg) - n + 1)):
            _add(seg[i : i + n])
    return out


def _evidence_text(spec_text_getter: Callable[[str], str], chunk_ids: list[str]) -> str:
    return "\n".join(spec_text_getter(cid) for cid in chunk_ids if spec_text_getter(cid))


def precheck_task_spec(
    *,
    task_id: str,
    knowledge_point: str,
    angle: str,
    keep_chunks: list[str],
    restriction_chunks: list[str],
    contextual_chunks: list[str],
    target_unit_ids: list[str],
    chunk_text: Callable[[str], str],
    target_view_text: str | None = None,
) -> PrecheckReport:
    """对单个 TaskSpec 做冻结预检；chunk_text(chunk_id)→证据文本。

    target_view_text（可选）：target_unit_ids 对应证据单元拼接文本（单元级目标
    视图）。提供时 F2/F4/F6 的"目标证据"判定以该视图为准——103948：103493 批次
    4 个 cannot_generate 的错位是**单元级**（知识点内容在 keep chunk 的非目标
    单元/重叠窗内），chunk 级视图无法区分，单元级视图才能在调用前拦截。
    """

    report = PrecheckReport(task_id=task_id, disposition=DISPOSITION_PASS)
    kp = f"{knowledge_point} {angle}".strip()
    keep_text = (
        target_view_text if target_view_text is not None
        else _evidence_text(chunk_text, keep_chunks)
    )
    ctx_text = _evidence_text(chunk_text, contextual_chunks)
    evidence_all = keep_text + "\n" + ctx_text

    def _ret(code: str, detail: str) -> None:
        report.findings.append({"code": code, "detail": detail})
        report.disposition = DISPOSITION_RETURN

    # F1 THEME 语义冲突（97190-②：restriction=non_goal，不得含目标 chunk）
    overlap = sorted(set(restriction_chunks) & (set(keep_chunks) | set(contextual_chunks)))
    if overlap:
        _ret(
            "THEME_RESTRICTION_OVERLAP",
            f"restriction_chunks 与 keep/contextual 重叠（{('、'.join(overlap[:3]))}）——"
            "non_goal 语义下目标 chunk 不得进入限制集，先退回调整",
        )

    # F2 比较题：逐版本证据核对
    words = [w for w in _COMPARE_WORDS if w in kp]
    if len(words) >= 2:
        missing = [w for w in words if w not in evidence_all]
        if missing:
            _ret(
                "COMPARE_VERSION_EVIDENCE_MISSING",
                f"比较题版本词 {('、'.join(missing))} 未出现在 keep/contextual 证据文本——"
                "逐版本必答内容缺必要证据",
            )

    # F3 穷举题：证据须含可承载完整名单的结构
    if _EXHAUSTIVE_INTENT.search(kp):
        struct_hits = len(_LIST_STRUCTURE.findall(keep_text))
        if struct_hits < 2:
            _ret(
                "EXHAUSTIVE_LIST_EVIDENCE_MISSING",
                f"穷举型知识点证据缺表格/列表结构（结构标记 {struct_hits}<2）——"
                "无法支撑逐项完整名单，先退回调整",
            )

    # F4 档位题：单位与端点
    if _TIER_INTENT.search(kp):
        num_units = _NUM_UNIT.findall(evidence_all)
        if len(num_units) < 2:
            _ret(
                "TIER_UNIT_EVIDENCE_MISSING",
                f"档位/比例型知识点证据中'数字+单位'锚仅 {len(num_units)} 组（<2）——"
                "档位单位无法核对",
            )
        if not any(k in evidence_all for k in _EXPLICIT_INCLUSIVE):
            closed = [(int(m.group(1)), int(m.group(2)), m.group(3))
                      for m in _RANGE_CLOSED.finditer(evidence_all)]
            opens = {(int(m.group(1)), m.group(2))
                     for m in _RANGE_OPEN_ABOVE.finditer(evidence_all)}
            clash = [(a, b, u) for a, b, u in closed if (b, u) in opens]
            if clash:
                a, b, u = clash[0]
                _ret(
                    "TIER_BOUNDARY_CONFLICT",
                    f"证据区间端点重叠：'{a}-{b}{u}'与'{b}{u}以上'共享端点 {b} 且无含端表述——"
                    "边界归属未定，先退回调整（由来源负责人确认口径）",
                )

    # F5 目标单元（96283-②：同 chunk 多对象任务须定位目标单元；空=未定位）
    if not target_unit_ids:
        _ret(
            "TARGET_UNIT_REQUIRED",
            "target_unit_ids 为空——多对象证据下题目对象无法定位，转人工确认而非猜测",
        )

    # F6 知识点证据错位（103909：103493 批次 4 个 cannot_generate 根因复现锚）——
    # knowledge_point 关键片段在 keep（目标）文本低命中而在 contextual 集中命中
    # → 目标单元定位错位（知识点内容主要存在于带入上下文），冻结前退回调整，
    # 避免模型正确拒绝（PROVIDER_CANNOT_GENERATE）浪费已授权请求。
    # 保守双判据（防概括性 kp 泛词误报）：
    #   ① 全部片段零命中于目标且 ≥1 命中于上下文（强形态：T003/T057/T063）；
    #   ② 目标命中率 <35% 且上下文命中 ≥2 且多于目标（弱形态：T029 概括性 kp）。
    frags = _kp_fragments(kp)
    if frags and ctx_text:
        in_keep = sum(1 for f in frags if f in keep_text)
        in_ctx = sum(1 for f in frags if f in ctx_text)
        strong = in_keep == 0 and in_ctx >= 1
        weak = (in_keep / len(frags) < 0.35 and in_ctx >= 2 and in_ctx > in_keep)
        if strong or weak:
            _ret(
                "KNOWLEDGE_POINT_ONLY_IN_CONTEXT",
                f"知识点关键片段（{len(frags)} 个）目标证据命中 {in_keep}、带入上下文命中 "
                f"{in_ctx}——目标单元定位错位，退回调整（否则模型将按 THEME 约束"
                "正确拒绝出题，浪费已授权请求）",
            )

    # F7 证据内丢字段模式（103948：0165 形态前置拦截）——证据文本含孤立"版"字段
    # （受控原件转换丢词，如"（版）""年交 /（≈年交÷11）""版开放 60 天"）时，
    # 依此证据出题将复制 0165 类字段缺失缺陷 → 冻结前退回（先修原件或换证据）。
    _m = _EVIDENCE_TOKEN_LOSS.search(evidence_all)
    if _m:
        _ret(
            "SOURCE_TOKEN_LOSS_IN_EVIDENCE",
            f"证据文本含孤立'版'字段模式（{ _m.group()[:24] }）——疑似受控原件转换"
            "丢词，依此出题将复制字段缺失缺陷；先修复原件或更换证据后重新冻结",
        )
    return report


def precheck_frozen_batch(
    specs: list[dict[str, Any]],
    *,
    chunk_text: Callable[[str], str],
) -> dict[str, Any]:
    """冻结批次级入口：逐任务预检并汇总（退回清单+通过清单）。"""
    reports = []
    for s in specs:
        r = precheck_task_spec(
            task_id=str(s["task_id"]),
            knowledge_point=str(s.get("knowledge_point") or ""),
            angle=str(s.get("angle") or ""),
            keep_chunks=list(s.get("keep_chunks") or []),
            restriction_chunks=list(s.get("restriction_chunks") or []),
            contextual_chunks=list(s.get("contextual_chunks") or []),
            target_unit_ids=list(s.get("target_unit_ids") or []),
            chunk_text=chunk_text,
        )
        reports.append({
            "task_id": r.task_id,
            "disposition": r.disposition,
            "findings": r.findings,
        })
    returned = [x for x in reports if x["disposition"] == DISPOSITION_RETURN]
    return {
        "total": len(reports),
        "passed": len(reports) - len(returned),
        "returned": len(returned),
        "reports": reports,
        "note": "退回任务不进入生成队列；调整依据见各 finding.code",
    }


__all__ = [
    "DISPOSITION_PASS",
    "DISPOSITION_RETURN",
    "PrecheckReport",
    "precheck_task_spec",
    "precheck_frozen_batch",
]
