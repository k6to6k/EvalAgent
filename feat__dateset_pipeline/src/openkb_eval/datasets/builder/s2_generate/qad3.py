"""QA-D3 多跳检索离线原型（需求 88774；语义复核与措辞修正：需求 88834）：零真实模型调用。

规范要点（评测集与金标准规范 §2.2 / §4.2）：
- 2-4 跳链式推理；"A 文档定义前置概念、B 文档用该概念承载答案"，
  A、B 互不包含对方答案（否则退化为单跳）；
- gold_doc_ids 按推理链顺序排列（首元素为第一跳文档）；
- evaluation_k：2 跳=10、3-4 跳=20（§3.2 检索类）；
- 链条断一跳即废弃（人工校验链路完整性——机械校验仅做结构层拦截）。

校验能力边界（88834 如实声明）：validate_multihop 为**结构检查**
（字面锚定/引用/gold 承载），不证明"删除证据后语义不可答"——语义级
leave-one-out 与改写式泄露检测需人工复核，未在本原型实现。

样例材料纪律（88834）：题面引入的补充前提（如"按上限全额报销"、
"离职后无法休假"）必须在 metadata.added_premise 显式登记为
**合成测试前提**，不得伪称原文已有；原文缺依据的结论标不成立或替换。

复用：CaseIdAllocator（QAD3 前缀）、交接写盘（write_handover 同格式）。
本原型样例仅供测试（is_test_output=true），不计入正式 QA-D3。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from openkb_eval.datasets.builder.s2_generate.generate import (
    check_cross_run_duplicate,
    normalize_text,
)

QA_D3_DATASET_ID = "QA-D3"
QAD3_PIPELINE_VERSION = "s2-qad3/0.1.0-offline-proto"

#: evaluation_k 口径（§3.2：2 跳=10，3-4 跳=20）
QAD3_EVALUATION_K = {2: 10, 3: 20, 4: 20}


class Hop(BaseModel):
    """单跳：子问题、证据、该跳结论（step_result 作为下一跳输入）。"""

    model_config = ConfigDict(extra="forbid")

    step: int  # 从 1 起
    hop_doc_id: str
    sub_question: str
    evidence_span: str  # 该跳证据（须逐字存在于 hop_doc_id 文本）
    step_result: str  # 该跳结论；下一跳 sub_question 须引用


class MultiHopCase(BaseModel):
    """QA-D3 离线样例（测试用途，不计入正式 D3）。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(pattern=r"^QAD3-\d{4}$")
    dataset_id: str = "QA-D3"
    question: str = Field(min_length=1, max_length=8192)
    hops: list[Hop] = Field(min_length=2, max_length=4)
    final_answer: str = Field(min_length=1)
    gold_doc_ids: list[str] = Field(min_length=2)
    gold_spans: list[dict[str, str]] = Field(default_factory=list)
    evaluation_k: int
    source: str = "synthetic"
    time_basis: dict[str, str] | None = None  # 涉及时间计算时必填基准日期
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_chain(self) -> MultiHopCase:
        if self.dataset_id != "QA-D3":
            raise ValueError(f"本模型仅面向 QA-D3，得到 {self.dataset_id}")
        n = len(self.hops)
        if self.evaluation_k != QAD3_EVALUATION_K[n]:
            raise ValueError(
                f"跳数 {n} 的 evaluation_k 应为 {QAD3_EVALUATION_K[n]}，得到 {self.evaluation_k}"
            )
        if [h.step for h in self.hops] != list(range(1, n + 1)):
            raise ValueError("hops 步号须从 1 连续递增")
        # gold_doc_ids 按跳序排列（首元素为第一跳文档；同 doc 复用去重保序）
        expect: list[str] = []
        for h in self.hops:
            if h.hop_doc_id not in expect:
                expect.append(h.hop_doc_id)
        if expect != self.gold_doc_ids:
            raise ValueError(f"gold_doc_ids 须按跳序排列：期望 {expect}，得到 {self.gold_doc_ids}")
        return self


def validate_multihop(case: MultiHopCase, corpus_texts: dict[str, str]) -> list[str]:
    """结构层校验（需求 88834 措辞修正）；返回问题清单（空即通过）。

    **能力边界（如实声明，不夸大）**：本函数全部为**结构检查**（字面/
    字段依赖层面）——①②③⑤ 为字面锚定与引用检查；④ 为 gold 承载检查。
    **不构成"删除证据后语义不可答"的证明**：语义级判定（移除任一关键
    证据后答案是否唯一可确定）需人工复核或模型语义判断，本原型未实现
    （需求 88774 第 3 条要求的 leave-one-out 语义验证以人工复核承担）。

    corpus_texts: {doc_id: doc 全文}。结构检查项：
    ① 证据锚定：每跳 evidence_span 逐字存在于对应文档；
    ② 链式引用（结构）：下一跳子问题引用上一跳结论的关键事实字面值；
    ③ gold 承载检查（leave-one-out 的结构层）：每个 gold 文档承载至少
       一跳（链条悬空即报）——非删除实验；
    ④ 时间计算须带基准日期（time_basis.base_date）。

    91858 修订：原「字面泄露检查」（final_answer 首句逐字出现于单一文档
    即拒收）**降级为提示**（见 literal_leak_hints），不再进入阻断 issues——
    桥接题 hop2 的证据句本身常含答案字面值（如「重大专项类项目由总经理
    审批」含答案「总经理」），字面出现不是伪多跳的充分证据；**单文档是否
    足够作答属语义判定，交 S3 复核**。证据引用（①）与结构错误（②③④）
    仍可阻断。
    """
    issues: list[str] = []
    # ① 证据锚定
    for h in case.hops:
        text = corpus_texts.get(h.hop_doc_id)
        if text is None:
            issues.append(f"hop{h.step}: 文档 {h.hop_doc_id} 不在语料")
        elif h.evidence_span not in text:
            issues.append(f"hop{h.step}: evidence_span 不在 {h.hop_doc_id} 原文中")
    # ② 链式引用（结构层）：下一跳子问题须引用上一跳结论的任一关键事实（金额/日期/数值）
    for prev, nxt in zip(case.hops, case.hops[1:], strict=False):  # 相邻跳错位配对，长度恒差 1
        facts = _key_facts(prev.step_result)
        if facts and not any(f in nxt.sub_question.replace(" ", "") for f in facts):
            issues.append(
                f"hop{nxt.step}: 子问题未引用上一跳结论关键事实（{'；'.join(facts[:3])}）——疑似并列而非链式（结构层字面检查）"
            )
    # ③（91858 降级）字面泄露不再阻断——见 literal_leak_hints（仅供 S3 复核提示）
    # ④ gold 承载检查（结构层）：每个 gold doc 承载至少一跳
    hop_docs = {h.hop_doc_id for h in case.hops}
    for doc in case.gold_doc_ids:
        if doc not in hop_docs:
            issues.append(
                f"leave_one_out[结构层gold承载检查]: gold 文档 {doc} 未承载任何跳（链条悬空）"
            )
    # ⑤ 时间计算基准
    needs_time = _key_value(case.final_answer) != "" and any(
        kw in case.question
        for kw in ("哪一天", "哪一日", "最迟", "之前", "截至", "几个工作日", "多少天")
    )
    if needs_time and not (case.time_basis and case.time_basis.get("base_date")):
        issues.append("涉及时间计算但未声明基准日期（time_basis.base_date）")
    return issues


def _key_value(text: str) -> str:
    """提取结论句的关键值（首个分号/句号前的主句），用于防泄露判定。"""
    for sep in ("；", "。", ";"):
        text = text.split(sep)[0]
    return text.strip()


def literal_leak_hints(case: MultiHopCase, corpus_texts: dict[str, str]) -> list[str]:
    """字面泄露提示（91858 由阻断降级）：final_answer 关键句逐字出现于某
    单一文档时仅返回提示，**不作为拒收依据**——桥接题 hop2 证据句常含
    答案字面值属正常形态；是否单文档足够作答（伪多跳）属语义判定，
    交 S3 复核。提示随 accepted 候选 metadata 落盘（literal_leak_hint）。
    """
    final_key = _key_value(case.final_answer)
    hints: list[str] = []
    for doc_id, text in corpus_texts.items():
        if final_key and final_key in text:
            hints.append(
                f"literal_leak_hint: 最终答案关键句（{final_key[:24]}…）逐字出现于 {doc_id}"
                "——仅提示，单文档是否足够作答交 S3 语义复核（改写式泄露亦不在本检查范围）"
            )
    return hints


def _key_facts(text: str) -> list[str]:
    """提取结论中的关键事实片段（日期、中文数值、阿拉伯数值），用于链式引用判定。

    下一跳子问题引用**任一**关键事实（如金额"一千五百元"、日期
    "2026 年 12 月 10 日"）即视为链式（该值由上一跳推出、不在题面给出）。
    """
    import re

    facts: list[str] = []
    facts += re.findall(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", text)
    facts += re.findall(r"[零一二三四五六七八九十百千万]+(?:个|元|天|日|学时|小时|倍)", text)
    facts += re.findall(r"\d+(?:\.\d+)?(?:\s*元|天|日|小时|倍)", text)
    return sorted(
        {f.replace(" ", "") for f in facts if len(f.replace(" ", "")) >= 2}, key=len, reverse=True
    )


def scan_qad3_allocated_ids(data_root: Path) -> dict[str, set[str]]:
    """QAD3 编号登记（91858 修复）：覆盖**已分配的失败记录**，不只扫成功
    candidates——首轮 QAD3-0009（parse_failed，仅存于 provider_calls 与
    summary.outcomes）曾被重新分配造成撞号。登记来源：
    ① candidates.jsonl 的 case_id（成功，复用 scan_allocated_case_ids）；
    ② provider_calls_sanitized.jsonl 每行 case_id（失败调用同样占号）；
    ③ summary.json 的 outcomes[].case_id（同上，双保险）；
    ④ id_collision_registry.json 的 entries[].new_case_id（撞号改号登记，
       使 r1 修订新号同样占号；candidates_r1.jsonl 本身仍不参与扫描——
       同号修订沿用 88741 版本纪律）。
    """
    root = Path(data_root)
    registry: dict[str, set[str]] = {}
    from openkb_eval.datasets.builder.s2_generate.generate import scan_allocated_case_ids

    registry.update(scan_allocated_case_ids(root))
    for path in sorted(root.glob("**/provider_calls_sanitized.jsonl")):
        rel = str(path.relative_to(root))
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            cid = record.get("case_id")
            if isinstance(cid, str):
                registry.setdefault(cid, set()).add(rel)
    for path in sorted(root.glob("**/summary.json")):
        rel = str(path.relative_to(root))
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        outcomes = data.get("outcomes")
        if not isinstance(outcomes, list):
            continue
        for o in outcomes:
            cid = o.get("case_id") if isinstance(o, dict) else None
            if isinstance(cid, str):
                registry.setdefault(cid, set()).add(rel)
    for path in sorted(root.glob("**/id_collision_registry.json")):
        rel = str(path.relative_to(root))
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        entries = data.get("entries")
        if not isinstance(entries, list):
            continue
        for e in entries:
            cid = e.get("new_case_id") if isinstance(e, dict) else None
            if isinstance(cid, str):
                registry.setdefault(cid, set()).add(rel)
    return registry


def build_qad3_allocator(data_root: Path) -> Any:
    """复用编号机制：扫描既有 QAD3- 编号（含失败记录与撞号登记），max+1 只递增。"""
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator

    allocated = scan_qad3_allocated_ids(data_root)
    existing = [cid for cid in allocated if cid.startswith("QAD3-")]
    return CaseIdAllocator.from_existing_ids(existing, dataset_id="QA-D3")


def write_case(out_dir: Path, records: list[dict[str, Any]], summary: dict[str, Any]) -> Path:
    """交接写盘（复用 candidates.jsonl 的 case+trace 包装格式）。

    93035 跨平台写盘修复：所有文本写盘显式 ``newline="\\n"``——Windows 文本
    模式默认会把 ``\\n`` 翻译为 ``\\r\\n``，导致落盘字节与 UTF-8 LF 字符串
    摘要不一致（郑松屹 D4 复跑失败根因）。显式 newline 保证任意平台落盘
    均为 LF 字节。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "candidates.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    with open(out / "summary.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return out / "candidates.jsonl"


# ===== 真实生成入口（需求 88885：本轮仅准备，不调用模型）=====

QAD3_GEN_TEMPLATE_ID = "qa_d3_multihop_gen"
QAD3_GEN_TEMPLATE_VERSION = "0.2.0-pre-real"

#: 生成要求模板——输入只含两份文档、种子标识与生成要求；
#: **不含任何人工参考问题/答案/推理链**（参考样例固定保留于
#: qad3_bridge_selfauthored_20261110，绝不进入 prompt，防夹带）。
#: 0.2.0（需求 91248，按 S3 反馈强化）：两份文档都须提供必要事实；
#: 问题不得泄露桥接信息；不得拼接两道独立问题；桥接不清或单文档
#: 已足够回答时允许拒绝（status=refused）；逐跳说明只保留简短事实
#: 与证据关联（short fact + verbatim quote + 定位）。
QAD3_GEN_TEMPLATE = """You are constructing one 2-hop retrieval question for QA-D3 (multi-hop chain).
You are given a seed and TWO independent documents (Document A and Document B).

Seed: {seed_id}
Document A ({doc_a_id}):
{doc_a_text}

Document B ({doc_b_id}):
{doc_b_text}

Task: write ONE question whose answer requires exactly two hops:
- Hop 1: locate a bridging fact in Document A (e.g. an entity's class/level/attribute);
- Hop 2: use that bridging fact to find the answer rule in Document B.

Hard rules:
1. BOTH documents must each supply a necessary fact: removing either document's
   fact must make the answer impossible to determine. If one document alone is
   sufficient, or the bridge is unclear, you MUST refuse (see below).
2. The question must NOT reveal the bridging concept, the intermediate hop-1
   result, or the answer.
3. Do NOT join two independent questions into one; the two hops must form one
   chain where hop 2 needs hop 1's result.
4. Each hop's evidence must be a verbatim span copied from that document,
   with its location (paragraph order or table row).
5. Do not invent facts; do not add premises beyond the two documents.
6. The final answer must not appear as a complete sentence in either document
   or in the question.

Refusal: if the bridge between the two documents is unclear, ambiguous, or one
document alone can answer, return {{"status": "refused", "reason": "..."}}
instead of forcing a question.

Return JSON only:
{{"status": "generated",
"question": "...",
"hops": [
 {{"step": 1, "doc": "A", "sub_question": "...", "evidence_span": "...", "evidence_location": "paragraph order=N | table row=M", "step_result": "<short fact only, e.g. 'Zhang Wei = M5'>"}},
 {{"step": 2, "doc": "B", "sub_question": "...", "evidence_span": "...", "evidence_location": "paragraph order=N | table row=M", "step_result": "<short fact only>"}}],
"bridge_explanation": "<one sentence: how hop-1's entity/attribute links to hop-2>",
"final_answer": "..."}}
"""


#: 91819-① 输出处理分类。完整代码围栏=```json ... ``` 整体包裹合法 JSON。
#: 空内容/拒绝/截断疑似/语法错误分别留痕；不猜补 JSON、不改答案、不自动重试。
#: 历史两次失败因响应缺失，不用于推断本修复效果（如实声明）。

_RE_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*\n(.*?)\n?```\s*$", re.S)


def _provider_report(provider: Any) -> dict[str, Any] | None:
    """提取 finish_reason/usage/model_reported（不含 key/base_url 值，凭据不落盘）。"""
    report = getattr(provider, "last_call_report", None)
    if not isinstance(report, dict):
        return None
    return {k: report.get(k) for k in ("finish_reason", "usage", "model_reported")}


def parse_generation_payload(raw: str) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """分类解析模型原始输出（不重试不补写）。

    返回 (obj_or_None, classification, detail)：
    - ok_plain_json          合法裸 JSON
    - ok_code_fence          完整 ```json 围栏包裹的合法 JSON（仅剥离围栏本身）
    - empty_content          空内容（strip 后为空）
    - refused                status=refused（桥接不清/单文档足够，合法拒绝）
    - parse_failed_truncation_suspect  JSON 起始合法但报错位于文本末尾附近
                                      （疑似截断——仅按错误位置分类，不断言模型截断）
    - parse_failed_syntax    其余 JSON 语法错误
    detail 携带 parse_error_position / fence_stripped 等（不含凭据）。
    """
    detail: dict[str, Any] = {}
    text = raw if isinstance(raw, str) else str(raw)
    if not text.strip():
        return None, "empty_content", {"raw_len": len(text)}

    fence = _RE_FENCE.match(text.strip())
    candidate, fence_stripped = (fence.group(1), True) if fence else (text, False)
    try:
        obj = json.loads(candidate)
    except json.JSONDecodeError as exc:
        pos = {"lineno": exc.lineno, "colno": exc.colno, "pos": exc.pos}
        detail["parse_error_position"] = pos
        if fence_stripped:
            detail["fence_stripped"] = True
            detail["inner_len"] = len(candidate)
        # 疑似截断：JSON 以合法起始符开头且错误位置位于文本末尾 8 字符内
        head_ok = candidate.lstrip()[:1] in "{["
        near_end = exc.pos is not None and exc.pos >= max(0, len(candidate.rstrip()) - 8)
        if head_ok and near_end:
            return None, "parse_failed_truncation_suspect", detail
        return None, "parse_failed_syntax", detail
    if not isinstance(obj, dict):
        return (
            None,
            "parse_failed_syntax",
            {"reason": "顶层不是 JSON 对象", "type": type(obj).__name__},
        )
    if fence_stripped:
        detail["fence_stripped"] = True
    if obj.get("status") == "refused":
        return obj, "refused", detail
    return obj, ("ok_code_fence" if fence_stripped else "ok_plain_json"), detail


def build_qad3_gen_prompt(
    seed_id: str, doc_a_id: str, doc_a_text: str, doc_b_id: str, doc_b_text: str
) -> str:
    """渲染 D3 生成 prompt（仅两份文档+种子+生成要求；无人工参考内容）。"""
    return QAD3_GEN_TEMPLATE.format(
        seed_id=seed_id,
        doc_a_id=doc_a_id,
        doc_a_text=doc_a_text,
        doc_b_id=doc_b_id,
        doc_b_text=doc_b_text,
    )


def assert_prompt_carries_no_reference(
    prompt: str,
    reference_samples: list[dict[str, Any]],
    doc_texts: list[str] | None = None,
) -> None:
    """离线防夹带检查：prompt 不得含任何参考样例的**人工新增**内容。

    参考样例字段值若与输入文档原文重合（evidence_span 取自文档、
    step_result 复述文档原句），模型本就可从文档读到——不属夹带，放行；
    人工构造的题面/答案/子问题/结论（非文档子串）进入 prompt 即拦截。
    """
    docs = doc_texts or []

    def _smuggled(value: str) -> bool:
        return bool(value) and value in prompt and not any(value in d for d in docs)

    for ref in reference_samples:
        for key in ("question", "final_answer"):
            if _smuggled(str(ref.get(key, ""))):
                raise ValueError(f"prompt 夹带参考样例 {key}（禁止：模型输入只含文档/种子/要求）")
        for hop in ref.get("hops", []):
            for key in ("sub_question", "step_result", "evidence_span"):
                value = str(hop.get(key, ""))
                if len(value) > 4 and _smuggled(value):
                    raise ValueError(f"prompt 夹带参考样例 hops.{key}（禁止人工推理链进入输入）")


def run_qad3_generation(
    *,
    seed_id: str,
    doc_a_id: str,
    doc_a_text: str,
    doc_b_id: str,
    doc_b_text: str,
    provider: Any,
    model_name: str,
    budget_config: Any,
    case_id: str,
    reference_samples: list[dict[str, Any]] | None = None,
    dedup_registry: dict[str, set[str]] | None = None,
    batch_seen: set[str] | None = None,
    temperature: float = 0.0,
    seed: int = 20261110,
) -> tuple[MultiHopCase | None, dict[str, Any]]:
    """D3 单种子真实生成入口（复用 Provider 接口与预算检查）。

    流程：渲染（无人工参考）→ 防夹带断言 → check_budget → provider.complete →
    身份守卫（99433：model_reported≠model_name 或缺失即 identity_* 失败留痕，
    不组装候选）→ 分类解析（91819：围栏/空/拒绝/截断疑似/语法）→
    跨运行+批内精确去重 → 程序核对（引用逐字/结构）→ MultiHopCase 构造。
    失败路径全部留痕（outcome + classification + detail + provider_call +
    prompt_sha256 指纹）：
    budget_blocked / identity_mismatch / identity_unconfirmed / empty_content /
    model_refused / provider_refused /
    parse_failed_truncation_suspect / parse_failed_syntax / exact_duplicate /
    exact_duplicate_intra_batch / reference_smuggled / invalid_structure /
    evidence_not_found / structural_check_failed（91858 前为
    literal_leak_or_chain：链式引用/gold 承载/时间基准等结构错误）。
    字面泄露自 91858 起降级为提示（outcome=accepted 附 literal_leak_hint），
    不再拒收——单文档是否足够作答属语义判定，交 S3。
    语义正确性不在本层判定——留给 S3 验证。
    """
    prompt = build_qad3_gen_prompt(seed_id, doc_a_id, doc_a_text, doc_b_id, doc_b_text)
    if reference_samples:
        try:
            assert_prompt_carries_no_reference(
                prompt, reference_samples, doc_texts=[doc_a_text, doc_b_text]
            )
        except ValueError as exc:
            return None, {"outcome": "reference_smuggled", "detail": str(exc), "provider_call": 0}
    from openkb_eval.datasets.builder.s2_generate.budget import check_budget

    decision = check_budget(prompt, budget_config, [])
    if not decision.passed:
        return None, {"outcome": "budget_blocked", "detail": decision.verdict, "provider_call": 0}

    raw = provider.complete(prompt, model=model_name, temperature=temperature, seed=seed)
    base = {
        "provider_call": 1,
        "prompt_chars": len(prompt),
        # 99433：prompt 指纹冻结（渲染后立即哈希，随成功/失败留痕一致携带），
        # 供执行授权对账与事后离线复渲染核验（不依赖调用日志中的完整 prompt）。
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "est_input_tokens": decision.est_input_tokens,
        "budget_total": decision.budget_total,
        "raw_response_full": raw,
        "raw_head_repr": repr(raw[:256]),
        "provider_report": _provider_report(provider),
    }
    # 99433：响应模型身份守卫（与 run_d5_gen / pack_runner-D1 同口径）——仅对
    # 真实 Provider 通道的**已完成响应**核对（last_call_report 含 model_configured
    # 键才参与；离线替身与无报告异常路径不参与，既有行为不变）。回显缺失=
    # UNCONFIRMED；.strip().lower() 不一致= MISMATCH（仅大小写规范化，不做别名
    # 或型号等价：glm-5.3 与 GLM-5.3 同模型，deepseek-flash 仍 MISMATCH）。
    # 失败处置：不组装候选、完整留痕（raw 保留）、调用已计费、单次调用不重试
    # ——批量层（qad3_batch.run_batch）据此暂停并跳过剩余种子。
    _identity_report = getattr(provider, "last_call_report", None)
    _identity_fail = None
    if isinstance(_identity_report, dict) and "model_configured" in _identity_report:
        _reported = _identity_report.get("model_reported")
        if _reported is None:
            _identity_fail = "MODEL_IDENTITY_UNCONFIRMED"
        elif str(_reported).strip().lower() != str(model_name).strip().lower():
            _identity_fail = "MODEL_IDENTITY_MISMATCH"
    if _identity_fail is not None:
        return None, {
            **base,
            "outcome": (
                "identity_mismatch"
                if _identity_fail == "MODEL_IDENTITY_MISMATCH"
                else "identity_unconfirmed"
            ),
            "fail_reason": _identity_fail,
            "detail": (
                f"配置 model={model_name}，服务端回显 model_reported="
                f"{_identity_report.get('model_reported')!r}——异模型或无法确认："
                "响应不组装候选、完整留痕、单次调用不重试；批量层暂停"
            ),
        }
    # 91819-①：复用 parse_generation_payload 分类（围栏/空/拒绝/截断疑似/语法）；
    # 完整原始响应统一随 base 落盘（成功也保留 raw，便于交付侧复核渲染响应）。
    obj, classification, pdetail = parse_generation_payload(raw)
    base["classification"] = classification
    base.update({k: v for k, v in pdetail.items() if k not in ("raw_len",)})
    if classification == "empty_content":
        return None, {
            **base,
            "outcome": "empty_content",
            "detail": f"模型返回空内容（raw_len={len(raw)}）",
        }
    if classification == "refused":
        # 0.2.0：status=refused（桥接不清/单文档已足够）为合法拒绝，单独留痕
        return None, {
            **base,
            "outcome": "model_refused",
            "detail": str(obj.get("reason") or obj)[:200] if isinstance(obj, dict) else "",
        }
    if obj is None:  # parse_failed_truncation_suspect / parse_failed_syntax
        report = base["provider_report"]
        reason = (
            "疑似截断（JSON 起始合法且解析错误位于文本末尾附近；仅按错误位置分类，不断言模型截断）"
            if classification == "parse_failed_truncation_suspect"
            else "JSON 语法错误"
        )
        return None, {
            **base,
            "outcome": classification,
            "detail": reason,
            "raw_response_full": raw,
            "provider_report": report,
        }
    if obj.get("status") != "generated":
        return None, {**base, "outcome": "provider_refused", "detail": str(obj)[:200]}

    # 91819-②：跨运行 + 批内精确去重（复用 QA-D1 归一化口径）
    question = str(obj.get("question", ""))
    paraphrases = [str(p) for p in (obj.get("paraphrases") or [])]
    if dedup_registry is not None:
        hit = check_cross_run_duplicate(question, paraphrases, dedup_registry)
        if hit is not None:
            return None, {**base, "outcome": "exact_duplicate", "detail": hit}
    if batch_seen is not None:
        keys = {normalize_text(t) for t in [question, *paraphrases]}
        if keys & batch_seen:
            return None, {
                **base,
                "outcome": "exact_duplicate_intra_batch",
                "detail": "题面命中本批已生成候选（精确归一化口径）",
            }
        batch_seen.update(keys)

    texts = {doc_a_id: doc_a_text, doc_b_id: doc_b_text}
    hops_raw = obj.get("hops") or []
    # 程序核对：引用与结构
    if len(hops_raw) != 2:
        return None, {
            **base,
            "outcome": "invalid_structure",
            "detail": f"hops 应为 2，得到 {len(hops_raw)}",
        }
    hops = []
    hop_locations: list[str] = []
    for i, h in enumerate(hops_raw, 1):
        doc_key = str(h.get("doc", ""))
        doc_id = doc_a_id if doc_key == "A" else doc_b_id if doc_key == "B" else None
        span = str(h.get("evidence_span", ""))
        if doc_id is None or not span or span not in texts[doc_id]:
            return None, {
                **base,
                "outcome": "evidence_not_found",
                "detail": f"hop{i} 证据未逐字命中 {doc_key} 文档",
            }
        hops.append(
            Hop(
                step=i,
                hop_doc_id=doc_id,
                sub_question=str(h.get("sub_question", "")),
                evidence_span=span,
                step_result=str(h.get("step_result", "")),
            )
        )
        hop_locations.append(str(h.get("evidence_location", "")))
    question = str(obj.get("question", ""))
    final_answer = str(obj.get("final_answer", ""))
    bridge = str(obj.get("bridge_explanation", ""))
    if not question or not final_answer:
        return None, {
            **base,
            "outcome": "invalid_structure",
            "detail": "question/final_answer 为空",
        }
    if not bridge:  # 0.2.0：桥接说明必填（明确 hop1 实体/属性如何连接 hop2）
        return None, {
            **base,
            "outcome": "invalid_structure",
            "detail": "bridge_explanation 缺失（0.2.0 模板必填）",
        }

    gold: list[str] = []
    for h in hops:
        if h.hop_doc_id not in gold:
            gold.append(h.hop_doc_id)
    try:
        case = MultiHopCase(
            case_id=case_id,
            question=question,
            hops=hops,
            final_answer=final_answer,
            gold_doc_ids=gold,
            gold_spans=[{"doc_id": h.hop_doc_id, "span": h.evidence_span} for h in hops],
            evaluation_k=10,
            metadata={
                "generated_by": "qad3_real_gen_entry",
                "semantic_check": "left_to_S3",
                "bridge_explanation": bridge,
                "evidence_locations": hop_locations,
            },
        )
    except Exception as exc:  # pydantic 结构校验失败
        return None, {**base, "outcome": "invalid_structure", "detail": str(exc)[:200]}
    issues = validate_multihop(case, texts)
    if issues:  # 证据引用/链式引用/gold 承载/时间基准等结构错误仍阻断（91858）
        return None, {
            **base,
            "outcome": "structural_check_failed",
            "detail": "; ".join(issues)[:200],
        }
    # 91858：字面泄露降级为提示（不阻断）——单文档是否足够作答交 S3 语义复核
    hints = literal_leak_hints(case, texts)
    if hints:
        case.metadata["literal_leak_hint"] = hints[0]
    return case, {
        **base,
        "outcome": "accepted",
        "bridge_explanation": bridge,
        "evidence_locations": hop_locations,
        **({"literal_leak_hint": hints[0]} if hints else {}),
    }


def sent_request_usage(provider_calls_path: Path) -> dict[str, dict[str, int]]:
    """109545：已发送请求口径——额度占用以「是否发送」为准，不受验收结果影响。

    从调用审计 provider_calls.jsonl 恢复 {task_id: {"calls": n, "usage_total": m}}：
    model_refused / parse_failed_* / evidence_not_found / structural_check_failed
    等未通过结局同样占用一次额度并计入 usage（每题一次零补试口径下 calls=1）。
    审计文件不存在/为空时返回空 dict（零发送起点）。行内 provider_report 缺失
    或 usage 缺失按 0 计（保留占用事实，不虚构用量）。
    """
    p = Path(provider_calls_path)
    if not p.exists():
        return {}
    agg: dict[str, dict[str, int]] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        tid = rec.get("task_id")
        if not tid:
            continue
        slot = agg.setdefault(tid, {"calls": 0, "usage_total": 0})
        slot["calls"] += 1
        rep = rec.get("provider_report") or {}
        slot["usage_total"] += int(
            ((rep.get("usage") or {}).get("total_tokens")) or 0)
    return agg
