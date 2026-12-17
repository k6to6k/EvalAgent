"""QA-D1 候选 Case 数据模型（S2 候选阶段，规范 v1.7 §3.2 / §3.7）。

字段口径（对上一轮报告“12 个字段 / 11 个候选字段”的澄清）：
§3.2 字段表对 QA-D1 适用 12 个 = 11 个必填（case_id / dataset_id / question /
paraphrases / gold_doc_ids / gold_spans / relevance_grades / scenario /
difficulty / source / evaluation_k〔检索类必填〕）+ 1 个可选
（ranking_annotations，§3.2:218 标“否”，可延后）。QA-D7 专用字段
（source_case_ids / primary_source_dataset）与 SEC-D1 专用字段（acl_context）
不适用于 QA-D1。

三个“来源”词表严格分开，不得混用：
- CandidateCase.source        用例级构建来源：synthetic / human / production（§3.2:221）；
- CandidateTrace.dataset_source_mark 数据集元数据级来源标记：SELF_GEN（§3.1:180；
  BEIR_NATIVE 是 FiQA 原生 queries+qrels 的 QA-D2 独立路径，不进入本次 QA-D1 重新出题）；
- CandidateTrace.provenance_snapshot[].kind  S1 语料来源：authorized_snapshot / beir / redteam。

刻意不存在的字段（不生成、不伪造）：iaa_record、κ、S4 锁定结果、version、
changelog、created_at（S5 发布信息）。CandidateTrace.generated_at 是 S2 生成时间，
与 S5 发布版本创建时间是两个时间戳。

本校验仅覆盖结构与引用等可确定性检查，不宣称答案正确或已通过 S3/S4。
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Set as AbstractSet
from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from openkb_eval.datasets.builder.s2_generate.s1_contract import (
    KNOWN_S1_SCENARIOS,
    PENDING_SCENARIO_LABELS,
)

QA_D1_DATASET_ID = "QA-D1"
#: §3.2:224 —— QA-D1 单跳源题 evaluation_k 固定为 5
QA_D1_EVALUATION_K = 5
#: §3.2:211 —— 用例编号形如 QAD1-0123（4 位数字，批内唯一，由代码分配）
QA_D1_CASE_ID_PATTERN = r"^QAD1-\d{4}$"

#: QA-D4 编号前缀（需求 91881；规范 §3.4 用例编号形如 QAD4-0031）。
#: QA-D4C（可答对照集，§3.4.1）本轮未实现，不注册前缀——未实现的题型不占枚举。
#: QA-D5 编号前缀（需求 91899；规范 §3.3 用例编号形如 QAD5-0088）。
DATASET_ID_PREFIXES = {
    "QA-D1": "QAD1",
    "QA-D2": "QAD2",
    "QA-D3": "QAD3",
    "QA-D4": "QAD4",
    "QA-D5": "QAD5",
    # 100048：QA-D6（抽取质量标注样本，case_id 形如 QAD6-0021——规范 §3.6.3 样例）
    # 与 QA-D7（汇总检索派生题，编号与 cjj 分支 numbering_preview 的 QAD7 前缀一致）。
    "QA-D6": "QAD6",
    "QA-D7": "QAD7",
}

#: QA-D2 数据集元数据级来源标记（需求 88181；口径修正：需求 88221）：
#: - NATIVE_CONVERTED —— **内部转换路径标识**（FinQA/TAT-QA 官方原题零模型转换），
#:   不是正式契约枚举；正式来源枚举待团队确认，S2 不自行扩展契约。
#: - SELF_GEN —— 模型基于公共语料自出题（复用 QA-D1 生成管线组件）。
#: 注意：BEIR_NATIVE 预留给 FiQA 原生 queries+qrels 的 QA-D2 独立路径（§3.1:180
#: 注释，未实现）；FinQA/TAT-QA 原题转换**不得套用** BEIR_NATIVE。
#: 已纠正的合成批次（如 B-2026-11-04，kind=beir + company-NN 序列特征，
#: native_id 全空）仅作明确标记的测试夹具，禁止冒充官方原生数据（需求 88221）。
QAD2_NATIVE_SOURCE_MARK = "NATIVE_CONVERTED"
QAD2_SELFGEN_SOURCE_MARK = "SELF_GEN"

DIFFICULTY_VALUES = ("easy", "medium", "hard")
CASE_SOURCE_VALUES = ("synthetic", "human", "production")
GOLD_GRADE_VALUES = (2, 3)
RANKING_GRADE_VALUES = (0, 1)


class GoldSpan(BaseModel):
    """每篇 gold 文档的答案定位片段（§3.2:216）。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(min_length=1)
    span: str = Field(min_length=1)


class RelevanceGrade(BaseModel):
    """每 gold 文档的 2-3 相关度分级（3=直接含答案，2=必要配套，§3.2:217）。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(min_length=1)
    grade: int

    @field_validator("grade")
    @classmethod
    def _validate_grade(cls, value: int) -> int:
        if value not in GOLD_GRADE_VALUES:
            raise ValueError(f"relevance grade 只能为 {GOLD_GRADE_VALUES}，得到 {value}")
        return value


class RankingAnnotation(BaseModel):
    """排序评测补充文档及 0-1 分级（§3.2:218，可选；只参与 nDCG 不进 recall 分母）。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(min_length=1)
    grade: int

    @field_validator("grade")
    @classmethod
    def _validate_grade(cls, value: int) -> int:
        if value not in RANKING_GRADE_VALUES:
            raise ValueError(f"ranking grade 只能为 {RANKING_GRADE_VALUES}，得到 {value}")
        return value


class ProvenanceEntry(BaseModel):
    """溯源快照：逐 chunk 原样保留 S1 provenance 关键字段，不补造。"""

    model_config = ConfigDict(extra="allow")

    chunk_id: str
    doc_id: str
    kind: str
    license: str
    classification: str
    license_verified: bool


class CandidateCase(BaseModel):
    """QA-D1 候选 Case（S2 草稿：题面 + 初标金标准，§4.1:591）。

    结构性约束（必填/枚举/数量/覆盖关系）在 pydantic 层强制；
    引用类约束（gold 是否在输入与证据集内、span 是否匹配原文、case_id 批内唯一）
    由 validate_candidate() 结合 SeedContext 判定。
    """

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(pattern=QA_D1_CASE_ID_PATTERN)
    dataset_id: str
    question: str = Field(min_length=1, max_length=8192)
    paraphrases: list[str] = Field(min_length=2, max_length=3)
    gold_doc_ids: list[str] = Field(min_length=1)
    gold_spans: list[GoldSpan] = Field(min_length=1)
    relevance_grades: list[RelevanceGrade] = Field(min_length=1)
    ranking_annotations: list[RankingAnnotation] | None = None
    scenario: str
    difficulty: Literal["easy", "medium", "hard"]
    source: Literal["synthetic", "human", "production"]
    evaluation_k: int = QA_D1_EVALUATION_K

    @field_validator("paraphrases")
    @classmethod
    def _validate_paraphrases(cls, value: list[str]) -> list[str]:
        for item in value:
            if not item.strip():
                raise ValueError("paraphrases 不允许空字符串")
        if len(set(value)) != len(value):
            raise ValueError("paraphrases 不得重复")
        return value

    @field_validator("gold_doc_ids")
    @classmethod
    def _validate_gold_unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("gold_doc_ids 不得重复")
        return value

    @field_validator("scenario")
    @classmethod
    def _validate_scenario(cls, value: str) -> str:
        # S1 英文枚举 → 规范中文标签映射未确认（PENDING_SCENARIO_LABELS），
        # 此处保留 S1 原值；未知值交由输入适配层以 SCENARIO_UNKNOWN 显式报错。
        if value not in KNOWN_S1_SCENARIOS:
            raise ValueError(
                f"scenario 未知值 {value!r}；已知 S1 场景 {sorted(KNOWN_S1_SCENARIOS)}，"
                f"未确认映射见 PENDING_SCENARIO_LABELS"
            )
        return value

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> CandidateCase:
        if self.dataset_id != QA_D1_DATASET_ID:
            raise ValueError(f"本模型仅面向 {QA_D1_DATASET_ID}，得到 {self.dataset_id}")
        if self.evaluation_k != QA_D1_EVALUATION_K:
            raise ValueError(
                f"{QA_D1_DATASET_ID} 单跳源题 evaluation_k 固定为 {QA_D1_EVALUATION_K}"
            )

        gold_set = set(self.gold_doc_ids)
        grade_doc_list = [item.doc_id for item in self.relevance_grades]
        if len(grade_doc_list) != len(set(grade_doc_list)):
            # 文档级评级：每 doc 恰好一条（需求 84539；片段级多档须先聚合）
            duplicated = sorted({d for d in grade_doc_list if grade_doc_list.count(d) > 1})
            raise ValueError(
                f"relevance_grades 是文档级评级，{duplicated} 存在重复条目（须先聚合）"
            )
        grade_docs = set(grade_doc_list)
        if grade_docs != gold_set:  # §3.7 规则 4：覆盖全部 gold，一篇不漏、不多收
            missing = sorted(gold_set - grade_docs)
            extra = sorted(grade_docs - gold_set)
            raise ValueError(f"relevance_grades 必须恰好覆盖 gold_doc_ids；漏 {missing} 多 {extra}")

        # 注：多篇 gold 全为 grade=3 的标注在有依据时允许（需求 83879 取消硬限制）；
        # “不得机械为所有输入文档默认赋 grade=3”是对生成侧（Provider/模板）的约束，
        # 模型层保留 grade 枚举 {2,3}、gold↔grades 一一对应与证据引用检查。

        span_docs = {item.doc_id for item in self.gold_spans}
        if not span_docs <= gold_set:
            raise ValueError(f"gold_spans 引用了非 gold 文档：{sorted(span_docs - gold_set)}")
        if not gold_set <= span_docs:  # §3.2:216 “每篇 gold 文档的答案定位片段”
            raise ValueError(f"gold_spans 未覆盖全部 gold 文档：{sorted(gold_set - span_docs)}")

        if self.ranking_annotations is not None:
            rank_docs = {item.doc_id for item in self.ranking_annotations}
            overlap = sorted(rank_docs & gold_set)  # §3.7 规则 4
            if overlap:
                raise ValueError(f"ranking_annotations 不得与 gold_doc_ids 重复：{overlap}")
        return self


class QAD2CandidateCase(BaseModel):
    """QA-D2 候选 Case（需求 88181 最小闭环；检索类 Case Schema §3.2 同构）。

    与 QA-D1 CandidateCase 的差异（均为 QA-D2 构造路径的如实口径，非缺省放宽）：
    - case_id 形如 QAD2-0123（数据集内唯一，规范 §3.2:211）；
    - paraphrases 允许空数组：原题转换基线（NATIVE_CONVERTED）不臆造改写，
      缺省以空数组交付并在 trace 标注 paraphrases_status=pending（待人工/模型补，
      不补造）；
    - gold_spans 允许空数组：FinQA/TAT-QA 算术型答案（如 1660 / -8.1）为表格
      计算结果，converted_text 中无逐字 span；此时留空并在 trace 标注
      span_status=computed_answer_no_literal_span，不伪造定位片段；
    - source：NATIVE_CONVERTED 路径为 human（benchmark 人工标注原题），
      SELF_GEN 路径为 synthetic；
    - evaluation_k 固定 5（§3.2 检索类：QA-D2 单跳源题）；
    - 域外属性不写入本模型：是否域外取决于与被测知识库的关系（gold 不在被测
      语料中），不能只凭 S1 cross_domain 标签认定，见 trace.external_status。
    """

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(pattern=r"^QAD2-\d{4}$")
    dataset_id: str
    question: str = Field(min_length=1, max_length=8192)
    paraphrases: list[str] = Field(default_factory=list)
    gold_doc_ids: list[str] = Field(min_length=1)
    gold_spans: list[GoldSpan] = Field(default_factory=list)
    relevance_grades: list[RelevanceGrade] = Field(min_length=1)
    ranking_annotations: list[RankingAnnotation] | None = None
    scenario: str
    difficulty: Literal["easy", "medium", "hard"]
    source: Literal["synthetic", "human", "production"]
    evaluation_k: int = 5
    answer_points: list[str] = Field(default_factory=list)  # 答案草案（原题 answer 原值字符串化）

    @field_validator("paraphrases")
    @classmethod
    def _validate_paraphrases(cls, value: list[str]) -> list[str]:
        for item in value:
            if not item.strip():
                raise ValueError("paraphrases 不允许空字符串")
        if len(set(value)) != len(value):
            raise ValueError("paraphrases 不得重复")
        return value

    @field_validator("gold_doc_ids")
    @classmethod
    def _validate_gold_unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("gold_doc_ids 不得重复")
        return value

    @field_validator("scenario")
    @classmethod
    def _validate_scenario(cls, value: str) -> str:
        if value not in KNOWN_S1_SCENARIOS:
            raise ValueError(
                f"scenario 未知值 {value!r}；已知 S1 场景 {sorted(KNOWN_S1_SCENARIOS)}"
            )
        return value

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> QAD2CandidateCase:
        if self.dataset_id != "QA-D2":
            raise ValueError(f"本模型仅面向 QA-D2，得到 {self.dataset_id}")
        if self.evaluation_k != 5:
            raise ValueError("QA-D2 单跳源题 evaluation_k 固定为 5")
        gold_set = set(self.gold_doc_ids)
        grade_docs = [g.doc_id for g in self.relevance_grades]
        if len(grade_docs) != len(set(grade_docs)):
            raise ValueError("relevance_grades 文档级评级不得重复")
        if set(grade_docs) != gold_set:
            missing = sorted(gold_set - set(grade_docs))
            extra = sorted(set(grade_docs) - gold_set)
            raise ValueError(f"relevance_grades 必须恰好覆盖 gold_doc_ids；漏 {missing} 多 {extra}")
        span_docs = {s.doc_id for s in self.gold_spans}
        if not span_docs <= gold_set:
            raise ValueError(f"gold_spans 引用了非 gold 文档：{sorted(span_docs - gold_set)}")
        return self


class AttemptRecord(BaseModel):
    """单次生成尝试记录（重试/失败同样留痕）。"""

    model_config = ConfigDict(extra="forbid")

    attempt_no: int = Field(ge=1)
    outcome: Literal["accepted", "failed"]
    code: str | None = None  # 失败时的错误码
    note: str | None = None


class CandidateTrace(BaseModel):
    """S2 溯源记录（与规范 Case 字段分开组织，不污染下游 Case 字段）。

    刻意不含：iaa_record / kappa / S4 锁定结果 / version / changelog / created_at。
    """

    model_config = ConfigDict(extra="forbid")

    case_id: str
    seed_id: str
    batch_id: str
    run_id: str | None = None  # S2 单次运行唯一标识（需求 86095；正式 Case 字段不含）
    chunk_ids: list[str] = Field(min_length=1)  # 输入顺序保留
    doc_ids: list[str] = Field(min_length=1)  # join 得到，按首次出现去重保序
    dataset_id: str
    build_method: Literal["s2_llm_generate"] = "s2_llm_generate"
    dataset_source_mark: Literal["SELF_GEN"] = "SELF_GEN"
    provenance_snapshot: list[ProvenanceEntry] = Field(min_length=1)
    model_name: str | None = None
    model_version: str | None = None
    model_params: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    template_id: str | None = None
    template_version: str | None = None
    prompt_fingerprint: str | None = None  # 渲染后 prompt 的 sha256
    pipeline_version: str = Field(min_length=1)
    generated_at: datetime
    attempts: list[AttemptRecord] = Field(default_factory=list)
    #: 逐题版本号（S3 冻结输入要求，需求 93171）：与 content_sha256/validation_id
    #: 形成不可歧义绑定；初版 r1，任何实质修订（S4 改题/证据）须产生新 unit_revision
    #: 并重新验证，不得复用旧 PASS 摘要。
    unit_revision: str = "r1"
    # chunk_ids 保留请求输入范围；只有这里的单元是模型实际选中的验证证据。
    selected_evidence_unit_ids: list[str] | None = None
    answer_point_unit_ids: list[str] | None = None

    @model_validator(mode="after")
    def _validate_refs(self) -> CandidateTrace:
        if self.dataset_id != QA_D1_DATASET_ID:
            raise ValueError(f"本模型仅面向 {QA_D1_DATASET_ID}")
        if len(set(self.chunk_ids)) != len(self.chunk_ids):
            raise ValueError("chunk_ids 不得重复")
        if len(set(self.doc_ids)) != len(self.doc_ids):
            raise ValueError("doc_ids 不得重复")
        snapshot_chunks = {item.chunk_id for item in self.provenance_snapshot}
        if snapshot_chunks != set(self.chunk_ids):
            raise ValueError("provenance_snapshot 必须与 chunk_ids 一一对应")
        selected, points = self.selected_evidence_unit_ids, self.answer_point_unit_ids
        if selected is not None or points is not None:
            if (not selected or not points or not all(uid.strip() for uid in selected + points)
                    or len(set(selected)) != len(selected) or set(points) - set(selected)):
                raise ValueError("答案要点单元必须在实际选中的证据单元内")
        return self


class CaseIdAllocator:
    """case_id 由代码管理：批内递增分配 + 唯一性登记（§3.2:211）。

    已知限制（截至本实现，如实声明，不宣称满足跨批唯一）：
    - 编号范围 QAD1-0001..QAD1-9999（规范样例 4 位形态）；耗尽抛错，扩位需规范确认；
    - 唯一性仅在单个 allocator 实例（进程内）生效，跨运行/跨批次不保证唯一，
      跨批最终唯一依赖落盘对账与 S5 版本化入库校验（§3.7 规则 3 数据集内唯一）；
    - 重跑行为：新建实例从 start 重新编号，会与已落盘候选撞号；
      兼容方案：from_existing_ids() 以已落盘 case_id 初始化占用集，next_id 自动跳号。
    """

    MAX_NUMBER = 9999

    def __init__(self, dataset_id: str = QA_D1_DATASET_ID, start: int = 1) -> None:
        prefix = DATASET_ID_PREFIXES.get(dataset_id)
        if prefix is None:
            raise ValueError(f"未定义 case_id 前缀的数据集：{dataset_id}")
        if not 1 <= start <= self.MAX_NUMBER:
            raise ValueError(f"start 必须在 1..{self.MAX_NUMBER} 内")
        self._prefix = prefix
        self._next = start
        self._assigned: set[str] = set()

    @classmethod
    def from_existing_ids(
        cls, existing: Iterable[str], dataset_id: str = QA_D1_DATASET_ID
    ) -> CaseIdAllocator:
        """以已落盘 case_id 初始化（重跑兼容方案）。

        分配策略（需求 87758）：**只递增，不回填历史空洞**——起始号 =
        已登记最大号 + 1；此前实现从最小空闲号回填，曾把已交付归档中
        仍占用的编号重新分配（run4 撞号事件）。
        单进程串行使用：无文件锁，不宣称支持多进程/并发分配。
        """
        allocator = cls(dataset_id=dataset_id)
        for case_id in existing:
            allocator._assigned.add(case_id)
        numbers = [
            int(cid.rsplit("-", 1)[1])
            for cid in allocator._assigned
            if cid.startswith(allocator._prefix + "-")
        ]
        if numbers:
            allocator._next = max(numbers) + 1
        return allocator

    def next_id(self) -> str:
        while self._next <= self.MAX_NUMBER:
            candidate = f"{self._prefix}-{self._next:04d}"
            self._next += 1
            if candidate not in self._assigned:
                self._assigned.add(candidate)
                return candidate
        raise ValueError(f"case_id 编号已耗尽（{self._prefix}-0001..{self._prefix}-9999）")

    def reserve(self, case_id: str) -> bool:
        """登记外部构造的 case_id；冲突（已存在）返回 False。"""
        if case_id in self._assigned:
            return False
        self._assigned.add(case_id)
        return True

    @property
    def assigned_count(self) -> int:
        return len(self._assigned)


class CandidateErrorCode(str, Enum):
    """候选引用级校验错误码（结构错误由 pydantic 承担，不在此列）。"""

    CASE_ID_DUPLICATE = "CASE_ID_DUPLICATE"
    GOLD_DOC_NOT_IN_INPUT = "GOLD_DOC_NOT_IN_INPUT"
    GOLD_DOC_NOT_EVIDENCE = "GOLD_DOC_NOT_EVIDENCE"
    SPAN_TEXT_NOT_FOUND = "SPAN_TEXT_NOT_FOUND"


class CandidateIssue(BaseModel):
    """单条候选校验问题。"""

    model_config = ConfigDict(extra="forbid")

    code: CandidateErrorCode
    field: str
    message: str


def validate_candidate(
    case: CandidateCase,
    doc_ids: AbstractSet[str],
    evidence_doc_ids: AbstractSet[str],
    doc_texts: dict[str, str],
    allocator: CaseIdAllocator | None = None,
) -> list[CandidateIssue]:
    """引用级确定性校验：gold 只能引用该次输入中确实存在且被选为证据的文档，
    gold_spans 必须能在其引用原文中找到（子串匹配）；case_id 批内唯一。

    边界声明：gold_spans 的原文子串匹配仅证明“片段确实出现在证据原文中”，
    不构成 S3 的反向验证或 NLI 蕴含等内容正确性验证，也不宣称通过 S3/S4。
    """
    issues: list[CandidateIssue] = []
    if allocator is not None and not allocator.reserve(case.case_id):
        issues.append(
            CandidateIssue(
                code=CandidateErrorCode.CASE_ID_DUPLICATE,
                field="case_id",
                message=f"case_id 批内重复：{case.case_id}",
            )
        )
    for doc_id in case.gold_doc_ids:
        if doc_id not in doc_ids:
            issues.append(
                CandidateIssue(
                    code=CandidateErrorCode.GOLD_DOC_NOT_IN_INPUT,
                    field="gold_doc_ids",
                    message=f"gold 文档不在本次输入中：{doc_id}",
                )
            )
        elif doc_id not in evidence_doc_ids:
            issues.append(
                CandidateIssue(
                    code=CandidateErrorCode.GOLD_DOC_NOT_EVIDENCE,
                    field="gold_doc_ids",
                    message=f"gold 文档在输入中但未被选为证据：{doc_id}",
                )
            )
    for item in case.gold_spans:
        text = doc_texts.get(item.doc_id)
        if text is not None and item.span not in text:
            issues.append(
                CandidateIssue(
                    code=CandidateErrorCode.SPAN_TEXT_NOT_FOUND,
                    field="gold_spans",
                    message=f"span 未出现在 {item.doc_id} 原文中：{item.span[:50]!r}",
                )
            )
    return issues


__all__ = [
    "AttemptRecord",
    "CASE_SOURCE_VALUES",
    "CandidateCase",
    "CandidateErrorCode",
    "CandidateIssue",
    "CandidateTrace",
    "CaseIdAllocator",
    "DIFFICULTY_VALUES",
    "DATASET_ID_PREFIXES",
    "GoldSpan",
    "PENDING_SCENARIO_LABELS",
    "ProvenanceEntry",
    "QA_D1_CASE_ID_PATTERN",
    "QA_D1_DATASET_ID",
    "QA_D1_EVALUATION_K",
    "QAD2CandidateCase",
    "QAD2_NATIVE_SOURCE_MARK",
    "QAD2_SELFGEN_SOURCE_MARK",
    "RankingAnnotation",
    "RelevanceGrade",
    "validate_candidate",
]
