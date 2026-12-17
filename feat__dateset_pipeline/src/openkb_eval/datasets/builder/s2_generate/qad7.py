"""QA-D7 汇总检索集派生入口（需求 100048；102886 收紧；105097 收尾）：零真实模型调用。

**D7 规范定位（REQUIREMENTS §3.6 口径纪律 / 评测集规范 §3.7-4）**：
QA-D7 = 混合分布场景的独立测量（非 D1/D2/D3 合并值）——从 QA-D1/D2/D3
源题分层派生（全量默认 125:50:25），**逐题继承源题 gold**，字段：
source_case_ids / source_dataset_versions / source_dataset_mix /
source_dataset_counts / primary_source_dataset / evaluation_k。

**派生铁律（§3.7-4 + 需求 100048）**：
- 一条派生题只继承**一个源题**（source_case_ids 单元素）——gold_doc_ids/
  gold_spans/answer_points 与源题**逐一对账**，禁止跨题并集；
- 简单复制不构成新增知识覆盖（不把 D7 计入独立知识覆盖数）；
- 源题资格：须为**固定 revision** 且正式接受。源题语义未决时，派生件只能
  **明确标记 diagnostic**，不伪称正式集。

**102886 收紧（蔡俊杰独立复核 9 类变更回归）**：
- 真实 ``source``：从固定源题恢复（继承源题登记的加工方式事实），按
  加工方式口径映射 CASE_SOURCE_VALUES 枚举并随附原始来源事实；
  source 正式语义（加工方式 vs 语料来源）与 D6 同源待李悦契约——
  ``metadata.source_enum_status`` 显式标记，不静默定论；
- ``paraphrases``：严格继承字段——源题非空须逐字一致；源题为 null 时允许
  显式人工补齐（``metadata.paraphrases_provenance=manual_supplement``），
  未登记的差异一律报 issue；
- ``relevance_grades``：继承源题**实际登记值**，禁止统一填 3；源题无登记
  （null/无字段）时逐条标 ``basis=diagnostic_placeholder_pending_source_value``
  并列缺件——真实继承与诊断占位分层可见，不猜填；
- ``evaluation_k``/``hop_count``：D1/D2=5、D3 按机器可读跳数（2 跳=10、
  3~4 跳=20）；D3 源缺 hop_count 或跳数无效（1 或 ≥5）**拒绝派生**，
  不默认 20；源题显式 K 与规则值不一致**报错**（人工裁决，不静默沿用）；
- ``validate_d7_case``：题面/变体/证据片段/等级/固定来源版本与 revision/
  K/counts+mix/source 继承/hop_count 九类均核到**实际内容**（非字段存在），
  应严格继承字段与允许变换字段显式区分；
- 内容摘要：``compute_d7_content_digest``（算法标识
  ``s2-qad7-content-digest/1`` + 固定输入字段 + 紧凑序列化）——可由交付
  终态独立复算；数据集版本（``dataset_version``，包名描述**不作**正式
  版本，未登记即 None）、单题 ``unit_revision``、源题 ``source_revision``
  三层分开；正式版本与台账 unit_id 由蔡侧控制层核定，未登记保持待登记。

**105097 收尾（蔡俊杰五项缺口——在 102886/102893 基线上离线修）**：
- ①顶层 ``source``：目标枚举 synthetic/human/production；已确认模型生成
  路径显式映射 ``synthetic``（SELF_GEN 保留为原始来源事实 source_fact；
  D3 人工修订方式另记 ``metadata.source_revision_record``）；
- ②固定源绑定逐值核对：``source_dataset_versions`` 与固定源描述**逐值相等**
  （换成其他非空值同样报 issue——不只查非空）；``metadata.
  source_content_sha256`` 与固定源内容指纹逐值相等；题号（source_case_ids）
  与 ``metadata.source_revision`` 逐值核对；
- ③等级标记对齐：占位等级（diagnostic_placeholder）显式排除在正式等级
  与验收分母之外（``metadata.relevance_grades_acceptance``）——不视为真实
  继承；0001 型真实继承保留 review=pending 待审态并同步汇总 basis；
- ④runner 幂等重做：按**稳定输入身份**（源题号+源 revision+源内容指纹+
  unit_revision）复用既有 case——同源重放不新增、新源追加不误跳、损坏
  目录明确报错（不静默跳过）；
- ⑤D1b 消费骨架（105181 键修正+105215 表头精确化）：窗口消费键 = 陈宇
  契约四元组 (doc, block_id, sub_table, window_id)——window_id **在键内**；
  doc = gold_doc_ids 语料文档标识，文本块 sub_table 恒 0；表格窗**原样保留**
  header_confidence（枚举 confirmed_by_separator/derived 不改写）与
  header_row 坐标（header_row_start/end 对 + header_row_text）；真实 usage 仅
  在未来已授权批次**自然命中样本全文**时登记——恒 None，不补造。

**他人产物复用边界**：蔡俊杰（S5/控制层）正式源资格和台账 unit_id 由其
控制层核定——本模块不接管控制层放行职责，产出恒为诊断身份。

**校验能力边界（如实声明）**：validate_d7_case 证明**结构与血缘**——
源题可解析、gold 逐字一致、mix 加和为 1 且与 counts/primary 一致、
evaluation_k/hop_count 继承一致、等级分层如实。**混合分布下的检索效果**
须 SUT 联调（本侧无 SUT，不宣称已测得）。

复用：qad4 的离线入口/留痕模式；CaseIdAllocator（QAD7- 前缀）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

QAD7_DATASET_ID = "QA-D7"
#: 0.3.1（105181）：D1b 消费键修正——陈宇四元组 (doc, block_id, sub_table,
#: window_id)；0.3.2（105215）：表头字段按陈宇联评物料精确化——header_confidence
#: 枚举原样保留 + header_row_start/end 坐标对 + header_row_text（候选派生逻辑
#: 与 0.3.0 一致，digest 契约不变）。
QAD7_PIPELINE_VERSION = "s2-qad7/0.3.2-offline-derive-105097-d1bkey"
QAD7_CASE_ID_PATTERN = r"^QAD7-\d{4}$"

#: ①顶层 source 目标枚举（105097-蔡①）：synthetic / human / production
CASE_SOURCE_VALUES = ("synthetic", "human", "production")
#: 原始来源事实 → 顶层枚举的默认映射（已确认模型自出题路径）：
#: SELF_GEN（自生成）与 synthetic 均为模型生成 → synthetic；
#: 其余加工方式（如 human 人工修订链）须显式给 top_source，不静默映射。
SOURCE_ENUM_DEFAULT_TOP = {"synthetic": "synthetic", "SELF_GEN": "synthetic"}

#: ③占位等级排除口径（105097-蔡③）：占位值不视为真实继承——
#: 不计入正式等级与验收分母。
GRADE_EXCLUDED_FROM = ("formal_grades", "acceptance_denominator")
INHERITED_REVIEW_NOTE = (
    "pending（97190-③ 占位分级语义——聚合值，3 级判定留人工/S3；继承原值不视为语义通过）"
)

#: ⑤D1b 窗口消费键（陈宇契约 105181 修正）：四元组 (doc, block_id, sub_table,
#: window_id)——window_id **在键内**（105097 版键缺 window_id，已修正）。
#: - doc = 语料库文档标识（gold_doc_ids 中的 corpus doc_id，如 insurance-…/
#:   PUBBJ-…——与 chunk/text_sha256 溯源同一命名空间；非 QA case_id/dataset_id）；
#: - 文本块 sub_table 恒 0；表格窗保留 header_confidence 与 header_row 坐标
#: （105215 按陈宇联评物料 D1b复跑_20261201 精确化：坐标=header_row_start/
#:   header_row_end 字符区间对 + header_row_text 原文切片；105181 版自造单值
#:   header_row 字段会丢坐标——已修，未登记即 None 不补造）。
D1B_CONSUMPTION_KEYS = ("doc", "block_id", "sub_table", "window_id")
#: 表头置信枚举（陈宇联评物料 rerun_v03.py L156-158 口径）：
#: confirmed_by_separator=分隔行(|---|)前一行为表头；derived=引导段/非分隔符
#: 确认（首个表头行之前的引导行单独成段）。转换层原样保留，不改写。
HEADER_CONFIDENCE_ENUM = ("confirmed_by_separator", "derived")
#: 表头坐标与文本字段（陈宇物料表格窗形态——原样透传）
HEADER_ROW_FIELDS = ("header_row_start", "header_row_end", "header_row_text")
D1B_USAGE_STATUS = ("pending_authorized_batch_full_text（仅未来已授权批次自然命中"
                    "样本全文时登记真实 usage——零模型调用不补造）")


def read_d1b_fulltext(data: bytes, *, source: str = "<bytes>") -> str:
    """D1b 全文消费/跨度回指公共读取入口（106631 定位/107528 修复）。

    基准：原字节按 UTF-8 直解，**保留行尾**（含 CRLF）。
    禁止 Path.read_text / ZipExtFile 文本模式——universal newlines 会把
    CRLF 归一为 LF，曾致 insurance 窗跨度回指出现「字节级失败→\\n→\\r\\n
    重建一致」的读取伪影（106373 当时误判包内 fulltext 为 LF；106631 以
    ZIP 原字节基准证实包内实为 CRLF，898/898 窗逐字回指全过）。
    跨度坐标（char_start/char_end）一律以本入口返回值为基准解释。
    """
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:  # pragma: no cover - 物料异常防御
        raise D7DerivationError(
            f"D1b 全文 {source} 非 UTF-8 可解码（{exc}）——"
            "拒绝归一化/替换解码，物料须原字节 UTF-8") from exc


def read_d1b_fulltext_path(path: Any) -> str:
    """read_d1b_fulltext 的文件路径包装：read_bytes 后走公共入口。"""
    return read_d1b_fulltext(path.read_bytes(), source=str(path))

#: 允许的源数据集（§3.7-4：source_case_ids 须能在对应版本 QA-D1/D2/D3 解析）
SOURCE_DATASETS = ("QA-D1", "QA-D2", "QA-D3")

#: 全量分层比例（规范：200 = 125:50:25）；小样诊断按实际源数登记
FULL_STRATIFICATION = {"QA-D1": 125, "QA-D2": 50, "QA-D3": 25}

#: evaluation_k 继承规则（100051 对齐蔡侧 native_case_schema 契约——避免平行权威）：
#: QA-D1/QA-D2 单跳检索 k=5；QA-D3 按机器可读跳数（2 跳 10、3~4 跳 20）。
RULE_EVALUATION_K = {"QA-D1": 5, "QA-D2": 5}

#: D3 跳数有效区间（2~4 跳；1 跳与 ≥5 跳无既定规则——拒绝，不默认 20）
VALID_D3_HOP_RANGE = (2, 4)


def source_evaluation_k(dataset_id: str, hop_count: int | None) -> int:
    """按已确认规则计算 K（仅对无显式登记的源题使用——显式 K 见核对函数）。

    106490（cjj 边界）：跳数参与判断前严格整数校验——bool 是 int 子类须显式
    拒绝；2.5 落 2~4 区间曾被当 3~4 跳返回 20；字符串比较抛 TypeError 而非
    D7DerivationError 口径。合法整数结果全保留。
    """
    if dataset_id in RULE_EVALUATION_K:
        return RULE_EVALUATION_K[dataset_id]
    if dataset_id == "QA-D3":
        if hop_count is None:
            raise D7DerivationError("QA-D3 源缺机器可读 hop_count——拒绝派生（不默认 20）")
        if isinstance(hop_count, bool) or not isinstance(hop_count, int):
            raise D7DerivationError(
                f"QA-D3 源 hop_count={hop_count!r} 非整数（类型 {type(hop_count).__name__}）"
                "——拒绝派生（须 int；bool/float/str 一律拒绝），不默认 20")
        if not (VALID_D3_HOP_RANGE[0] <= hop_count <= VALID_D3_HOP_RANGE[1]):
            raise D7DerivationError(
                f"QA-D3 源 hop_count={hop_count} 无既定规则（有效 2~4 跳）——拒绝派生，不默认 20")
        return 10 if hop_count == 2 else 20
    raise D7DerivationError(f"无 evaluation_k 规则的源数据集 {dataset_id}")


def reconcile_evaluation_k(dataset_id: str, hop_count: int | None,
                           source_explicit_k: int | None) -> int:
    """K 核对：显式 K 与规则值不一致即报错（人工裁决）——不静默沿用任一值。"""
    rule_k = source_evaluation_k(dataset_id, hop_count)
    if source_explicit_k is not None and source_explicit_k != rule_k:
        raise D7DerivationError(
            f"源题显式 evaluation_k={source_explicit_k} 与规则值 {rule_k} 不一致（{dataset_id}"
            f" hop_count={hop_count}）——人工裁决前拒绝派生（显式 K 不一致也报错）")
    return rule_k


class D7DerivationError(ValueError):
    """D7 派生不满足血缘/结构校验。"""


class D7SourceCase(BaseModel):
    """固定 revision 源题（从各权威包加载的最小字段集）。

    102886 新增：source_enum/source_fact（真实来源事实）、
    relevance_grades_source（源题实际等级登记）、hop_count（D3 机器可读）、
    source_explicit_k（源题显式 K）、content_sha256（源题内容指纹）。
    """

    model_config = ConfigDict(extra="allow")

    case_id: str
    dataset_id: str
    revision: str
    question: str
    gold_doc_ids: list[str]
    answer_points: list[str] | None = None
    gold_spans: list[Any] | None = None
    paraphrases: list[str] | None = None
    evaluation_k: int | None = None
    source_path: str = ""
    #: 源题真实来源（加工方式口径映射值；原始事实随附——枚举语义待契约）
    source_enum: str | None = None
    source_fact: str | None = None
    #: 源题实际 relevance_grades 登记（dict[doc_id] -> grade）；None=源题未登记
    relevance_grades_source: dict[str, int] | None = None
    #: D3 机器可读跳数（QA-D3 源必填；其余数据集应为 None）
    hop_count: int | None = None
    #: 源题显式 K（与 evaluation_k 同义保留字段——None=源题未显式登记）
    source_explicit_k: int | None = None
    #: 源题内容指纹（权威包行 SHA/digest——固定来源对账用）
    content_sha256: str | None = None
    # —— 105097 收尾新增（蔡俊杰①/②/③） ——
    #: 顶层 source 目标枚举值显式登记；None=按 SOURCE_ENUM_DEFAULT_TOP 默认映射
    top_source: str | None = None
    #: 人工修订方式另记（105097-蔡①：不以修订方式定 source——单独登记）
    source_revision_record: str | None = None
    #: 生成链登记（102893 origin_generation 逐字透传——登记字段，不进摘要）
    origin_generation: dict[str, Any] | None = None
    #: K 登记依据（102893 evaluation_k_basis 逐字透传）
    evaluation_k_basis: str | None = None
    #: 源题等级登记位置（102893 relevance_grades_source_path 逐字透传）
    relevance_grades_source_path: str | None = None
    #: 源枚举语义状态文本（102893 案例级逐字透传；None=通用占位文案）
    source_enum_status_text: str | None = None

    @field_validator("dataset_id")
    @classmethod
    def _dataset_allowed(cls, v: str) -> str:
        if v not in SOURCE_DATASETS:
            raise D7DerivationError(f"源数据集 {v!r} 不在 QA-D1/D2/D3")
        return v

    @field_validator("revision")
    @classmethod
    def _revision_fixed(cls, v: str) -> str:
        if not v or v.startswith("latest"):
            raise D7DerivationError("源题 revision 须为固定版本（不接受 latest 指针）")
        return v

    @field_validator("hop_count", mode="before")
    @classmethod
    def _hop_count_strict_type(cls, v: Any) -> Any:
        """106376-蔡③：类型检查前置——2.5 跳/字符串『2』/布尔一律拒绝。

        pydantic 宽松模式会把 '2' 强转 int、2.5 直接报错——语义上跳数是
        计数，非整数形态（含可无损转换的字符串）不予接受。"""
        if v is None or (isinstance(v, int) and not isinstance(v, bool)):
            return v
        raise D7DerivationError(
            f"hop_count 须为整数（实际 {v!r}——2.5 跳/字符串/布尔拒绝，106376-蔡③）")

    @field_validator("hop_count")
    @classmethod
    def _hop_count_semantics(cls, v: int | None, info: Any) -> int | None:
        dataset = info.data.get("dataset_id")
        if dataset == "QA-D3":
            if v is None:
                raise D7DerivationError("QA-D3 源须提供机器可读 hop_count（缺失即拒绝，不默认 20）")
            if not (VALID_D3_HOP_RANGE[0] <= v <= VALID_D3_HOP_RANGE[1]):
                raise D7DerivationError(
                    f"QA-D3 源 hop_count={v} 无既定规则（有效 2~4 跳）——拒绝，不默认 20")
        elif v is not None:
            raise D7DerivationError(f"{dataset} 源不应登记 hop_count（仅 QA-D3 按跳数分 K）")
        return v

    @property
    def explicit_k(self) -> int | None:
        """源题显式 K（102886 新字段优先，兼容旧 evaluation_k 登记位）。"""
        return self.source_explicit_k if self.source_explicit_k is not None else self.evaluation_k


#: 内容摘要算法标识与固定输入字段（102886-④）——可由交付终态独立复算：
#: 序列化 = json.dumps(输入字段对象, ensure_ascii=False, sort_keys=True,
#:                      separators=(",", ":")) 后 sha256(utf-8)。
#: 契约说明：以下字段为**内容字段**——任一变化即摘要变化；metadata 登记
#: 字段（diagnostic/来源事实/占位标记等）**不在**摘要输入——纯登记字段补齐
#: 不影响摘要（102886 契约说明）。
CONTENT_DIGEST_ALGO = "s2-qad7-content-digest/1"
CONTENT_DIGEST_FIELDS = (
    "dataset_id", "question", "paraphrases", "gold_doc_ids", "gold_spans",
    "relevance_grades", "answer_points", "source_case_ids",
    "source_dataset_versions", "source_dataset_mix", "source_dataset_counts",
    "primary_source_dataset", "evaluation_k", "hop_count", "unit_revision",
)


def compute_d7_content_digest(record: dict[str, Any]) -> str:
    """内容摘要 helper（算法标识见 CONTENT_DIGEST_ALGO/CONTENT_DIGEST_FIELDS）。"""
    obj = {k: record.get(k) for k in CONTENT_DIGEST_FIELDS}
    canonical = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def derive_d7_case(
    source: D7SourceCase,
    *,
    source_dataset_versions: dict[str, str],
    evaluation_k: int | None = None,
    hop_count: int | None = None,
    manual_paraphrases: list[str] | None = None,
    unit_revision: str = "r2",
    diagnostic: bool = True,
    diagnostic_reason: str = "",
) -> dict[str, Any]:
    """单源题派生一条 D7 题（gold 逐字继承——禁止跨题并集；102886 收紧版）。

    - source_case_ids 恒为单元素（本源题）；question/gold_doc_ids/
      answer_points/gold_spans 逐字复制源题；
    - paraphrases：源题非空逐字继承；源题为 null 时可显式传
      manual_paraphrases（人工补齐，provenance 登记）——未登记差异由
      validate 拒绝；
    - relevance_grades：源题有登记→逐条 inherited_from_source；源题无登记
      →diagnostic_placeholder 占位+缺件登记（不统一填 3 冒称继承）；
    - source：继承源题 source_enum（真实来源事实随附）；枚举语义待契约；
    - K：reconcile 核对（显式 K 与规则不一致即报错）。
    """
    effective_hop = hop_count if hop_count is not None else source.hop_count
    k = reconcile_evaluation_k(source.dataset_id, effective_hop, source.explicit_k)
    if evaluation_k is not None and evaluation_k != k:
        raise D7DerivationError(
            f"显式 evaluation_k={evaluation_k} 与核对值 {k} 不一致（{source.dataset_id}"
            f" hop_count={effective_hop}）——报错不静默沿用（102886）")
    # —— paraphrases 分层（严格继承字段；补齐须登记 provenance） ——
    if source.paraphrases:
        paraphrases = list(source.paraphrases)
        paraphrases_provenance = "inherited_from_source"
    elif manual_paraphrases:
        paraphrases = [str(p) for p in manual_paraphrases]
        paraphrases_provenance = "manual_supplement_102886（人工补齐——非模型生成；源题 paraphrases=null）"
    else:
        paraphrases = None
        paraphrases_provenance = "source_null_and_no_manual_supplement"
    # —— relevance_grades 分层（真实继承 vs 诊断占位） ——
    grades: list[dict[str, Any]] = []
    grades_missing: list[str] = []
    formal_grade_docs: list[str] = []
    for d in source.gold_doc_ids:
        if source.relevance_grades_source and d in source.relevance_grades_source:
            # 105097-蔡③：真实继承保留 review=pending 待审态（97190-③ 逐字文案
            # 与 102893 已交付值一致——摘要 parity 由回归断言守护）
            grades.append({"doc_id": d, "grade": int(source.relevance_grades_source[d]),
                           "basis": "inherited_from_source", "review": INHERITED_REVIEW_NOTE})
            formal_grade_docs.append(d)
        else:
            grades.append({"doc_id": d, "grade": 3,
                           "basis": "diagnostic_placeholder_pending_source_value"})
            grades_missing.append(d)
    # —— ①顶层 source（105097-蔡①）：目标枚举显式映射 ——
    top_source = source.top_source or SOURCE_ENUM_DEFAULT_TOP.get(source.source_enum or "")
    if top_source is not None and top_source not in CASE_SOURCE_VALUES:
        raise D7DerivationError(
            f"顶层 source={top_source!r} 不在目标枚举 {CASE_SOURCE_VALUES}（105097-蔡①）")
    return {
        "dataset_id": QAD7_DATASET_ID,
        # ①顶层 source（105097-蔡①）：目标枚举 synthetic/human/production；
        # 已确认模型自出题路径显式映射 synthetic（SELF_GEN 原始事实留
        # metadata.source/source_fact；人工修订方式另记 source_revision_record）
        "source": top_source,
        "question": source.question,
        "paraphrases": paraphrases,
        "gold_doc_ids": list(source.gold_doc_ids),
        "gold_spans": [
            {"doc_id": (sp.get("doc_id") if isinstance(sp, dict) else
                        (source.gold_doc_ids[min(i, len(source.gold_doc_ids) - 1)] if source.gold_doc_ids else "")),
             "span": (sp.get("span") if isinstance(sp, dict) else sp)}
            for i, sp in enumerate(source.gold_spans or [])
        ] or None,
        "relevance_grades": grades,
        "scenario": "d7_mixed_diagnostic",
        "difficulty": "medium",
        "answer_points": list(source.answer_points or []),
        "source_case_ids": [source.case_id],
        "source_dataset_versions": dict(source_dataset_versions),
        "source_dataset_mix": {source.dataset_id: 1.0},
        "source_dataset_counts": {source.dataset_id: 1},
        "primary_source_dataset": source.dataset_id,
        "evaluation_k": k,
        "hop_count": effective_hop,
        # 版本三层分开：数据集版本（未登记=None）≠ 单题 revision ≠ 源题 revision
        "dataset_version": None,
        "unit_revision": unit_revision,
        "ledger_unit_id": None,
        "content_digest_algo": CONTENT_DIGEST_ALGO,
        "metadata": {
            "derived_by": QAD7_PIPELINE_VERSION,
            "source_revision": source.revision,
            "source_path": source.source_path,
            "source_content_sha256": source.content_sha256,
            "gold_inheritance": "逐字继承源题（单源）——未跨题合并",
            "is_test_output": True,
            "diagnostic": diagnostic,
            "diagnostic_reason": diagnostic_reason
            or "源题正式资格未定（语义复核/正式接受未完成）——诊断接入，不伪称正式集",
            "semantic_check": "left_to_S3",
            "knowledge_coverage_note": "派生题不新增知识覆盖（源题覆盖已在源数据集计一次）",
            # —— 102886 分层登记 ——
            "source": source.source_enum,
            "source_fact": source.source_fact,
            "source_enum_status": (source.source_enum_status_text
                                   or "CASE_SOURCE_VALUES 语义（加工方式 vs 语料来源）待李悦契约确认"
                                      "（与 D6 source 争议同源）——本值按加工方式口径继承源题登记事实，"
                                      "原始来源事实随附 source_fact"),
            # —— 105097-蔡①：顶层映射与人工修订方式分别登记 ——
            "source_top_level": {
                "value": top_source,
                "basis": ("105097-蔡① 已确认模型自出题路径显式映射 synthetic；"
                          "SELF_GEN 原始来源事实留 metadata.source/source_fact；"
                          "人工修订方式另记 source_revision_record（不以修订方式定 source）"),
                "target_enum": list(CASE_SOURCE_VALUES),
            },
            "source_revision_record": source.source_revision_record,
            # —— 102893 登记字段逐字透传（纯登记——不进内容摘要） ——
            "origin_generation": source.origin_generation,
            "evaluation_k_basis": source.evaluation_k_basis,
            "relevance_grades_source_path": source.relevance_grades_source_path,
            "paraphrases_provenance": paraphrases_provenance,
            # ③汇总 basis 与逐项 grades 同源计算（105097-蔡③：清理 0001 型
            # 汇总残留——汇总不得再写 diagnostic_placeholder 而逐项已继承）
            "relevance_grades_basis": [g["basis"] for g in grades],
            "relevance_grades_missing_source_value": grades_missing or None,
            # ③占位等级显式排除（105097-蔡③）：不视为真实继承——不计入
            # 正式等级与验收分母
            "relevance_grades_acceptance": {
                "formal_grade_docs": formal_grade_docs or None,
                "excluded_docs": grades_missing or None,
                "excluded_from": list(GRADE_EXCLUDED_FROM),
                "note": ("diagnostic_placeholder 等级为占位值——排除在正式等级与验收分母之外，"
                         "不视为真实继承；inherited_from_source 条目保留 review=pending 待审态"),
            },
            "hop_count_source": ("source_case_machine_readable（源题 hops 逐字定位登记）"
                                  if effective_hop is not None else None),
            "formal_version_status": "待蔡侧控制层核定（正式版本与台账 unit_id 未登记——不伪造）",
        },
    }


def _normalize_spans(spans: Any, doc_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """gold_spans 规范化形态（结构化 {doc_id, span}）用于逐字对账。

    源侧字符串形态按派生同款规则归属 doc_id（第 i 条→gold_doc_ids[min(i, n-1)]），
    保证字符串/结构化两种登记形态对账等价。
    """
    out: list[dict[str, Any]] = []
    for i, sp in enumerate(spans or []):
        if isinstance(sp, dict):
            out.append({"doc_id": sp.get("doc_id"), "span": sp.get("span")})
        else:
            fallback = (doc_ids or [])[min(i, len(doc_ids) - 1)] if doc_ids else None
            out.append({"doc_id": fallback, "span": sp})
    return out


def validate_d7_case(
    record: dict[str, Any],
    sources: dict[str, D7SourceCase],
    *,
    fixed_dataset_versions: dict[str, str] | None = None,
) -> list[str]:
    """§3.7-4 结构与血缘校验（102886 收紧+105097 收尾：核实际内容）——返回问题清单。

    九类：①题面 ②变体 ③证据片段 ④等级 ⑤固定来源版本/revision ⑥K
    ⑦counts/mix ⑧source 继承 ⑨hop_count。严格继承字段（题面/gold/等级真实
    值/K/源 revision）与允许变换字段（显式登记的人工变体/占位标记）显式区分；
    不只测字段存在——每项对比实际内容。

    105097 收尾强化：⑤固定源**逐值**核对（fixed_dataset_versions 提供时，
    数据集版本换任一非空值也报错；内容指纹与固定源描述逐值相等）；
    ⑧顶层 source 按目标枚举+确认映射核对；④占位等级验收排除口径一致性。
    """
    issues: list[str] = []
    scids = record.get("source_case_ids") or []
    if not scids:
        issues.append("source_case_ids 为空")
        return issues
    if len(scids) != 1:
        issues.append(f"source_case_ids 须单元素（逐题继承）——实际 {len(scids)} 条（禁止跨题并集）")
    source = sources.get(scids[0]) if len(scids) == 1 else None
    if source is None:
        issues.append(f"源题 {scids[0]} 不可解析（不在固定 revision 源清单）")
        return issues
    # ① 题面：逐字一致（严格继承）
    if record.get("question") != source.question:
        issues.append("① 题面 question 与源题不一致（严格继承字段——须逐字一致）")
    # ② 变体：与源一致，或显式人工补齐登记（允许变换须登记 provenance）
    provenance = (record.get("metadata") or {}).get("paraphrases_provenance")
    if source.paraphrases:
        if list(record.get("paraphrases") or []) != list(source.paraphrases):
            issues.append("② paraphrases 与源题登记不一致且无人工补齐登记（严格继承字段）")
        elif provenance not in (None, "inherited_from_source"):
            issues.append("② paraphrases 源题非空却登记人工补齐 provenance——继承与补齐混用")
    else:
        if record.get("paraphrases") is not None and provenance != "manual_supplement_102886（人工补齐——非模型生成；源题 paraphrases=null）":
            issues.append("② 源题 paraphrases=null 而派生件给出变体——缺 manual_supplement 登记（未登记差异不予通过）")
    # ③ 证据片段：规范化后逐字对账（源侧字符串形态按派生同款规则归属 doc_id）
    if _normalize_spans(record.get("gold_spans"), record.get("gold_doc_ids")) != \
            _normalize_spans(source.gold_spans, source.gold_doc_ids):
        issues.append("③ gold_spans 与源题不一致（规范化形态逐字对账——严格继承）")
    if list(record.get("gold_doc_ids") or []) != list(source.gold_doc_ids):
        issues.append("gold_doc_ids 与源题不一致（须逐字继承）")
    if sorted(record.get("answer_points") or []) != sorted(source.answer_points or []):
        issues.append("answer_points 与源题不一致（须逐字继承）")
    # ④ 等级：逐条核对实际内容——真实继承须等于源值；占位须显式标记
    grades = record.get("relevance_grades") or []
    grade_map = {g.get("doc_id"): g for g in grades if isinstance(g, dict)}
    if set(grade_map) != set(source.gold_doc_ids):
        issues.append("④ relevance_grades 文档集合与 gold_doc_ids 不一致")
    for d in source.gold_doc_ids:
        g = grade_map.get(d) or {}
        basis = g.get("basis")
        src_val = (source.relevance_grades_source or {}).get(d)
        if src_val is not None:
            if basis != "inherited_from_source" or g.get("grade") != src_val:
                issues.append(f"④ doc {d} 源题登记等级={src_val}——派生件须 inherited_from_source 且等值"
                              f"（实际 basis={basis} grade={g.get('grade')}）")
        else:
            if basis != "diagnostic_placeholder_pending_source_value":
                issues.append(f"④ doc {d} 源题无等级登记——派生件不得冒称继承（basis 须为"
                              f" diagnostic_placeholder_pending_source_value；实际 {basis}）")
    if grades and not all(isinstance(g, dict) and "basis" in g for g in grades):
        issues.append("④ relevance_grades 条目缺 basis 分层标记（真实继承/诊断占位须可见）")
    # ④ 105097-蔡③：汇总 basis 与逐项一致 + 验收分母排除口径一致
    md_acc = (record.get("metadata") or {}).get("relevance_grades_acceptance") or {}
    if md_acc:
        rec_inherited = sorted(g.get("doc_id") for g in grades
                               if g.get("basis") == "inherited_from_source")
        rec_excluded = sorted(g.get("doc_id") for g in grades
                              if g.get("basis") == "diagnostic_placeholder_pending_source_value")
        if sorted(md_acc.get("formal_grade_docs") or []) != rec_inherited:
            issues.append("④ metadata.relevance_grades_acceptance.formal_grade_docs 与逐项继承集合不一致")
        if sorted(md_acc.get("excluded_docs") or []) != rec_excluded:
            issues.append("④ metadata.relevance_grades_acceptance.excluded_docs 与逐项占位集合不一致")
        if rec_excluded and not set(GRADE_EXCLUDED_FROM).issubset(set(md_acc.get("excluded_from") or [])):
            issues.append("④ 占位等级存在但 excluded_from 未含正式等级与验收分母排除标记")
        inherited_bad = [g for g in grades
                         if g.get("basis") == "inherited_from_source" and not g.get("review")]
        if inherited_bad:
            issues.append("④ 真实继承等级缺 review 待审标记（inherited 条目须随附 pending 态）")
    # ⑤ 固定来源版本/revision（105097-蔡②：与固定源描述**逐值**核对——
    # 换成另一个非空值同样报错，不只查非空）
    versions = record.get("source_dataset_versions") or {}
    if source.dataset_id not in versions or not str(versions[source.dataset_id]).strip():
        issues.append(f"⑤ source_dataset_versions 缺源数据集 {source.dataset_id} 版本登记")
    fixed_ver = (fixed_dataset_versions or {}).get(source.dataset_id)
    if fixed_ver is not None and versions.get(source.dataset_id) != fixed_ver:
        issues.append(f"⑤ source_dataset_versions[{source.dataset_id}] 与固定源描述逐值不一致"
                      f"（实际 {versions.get(source.dataset_id)!r} ≠ 固定 {fixed_ver!r}）"
                      "——105097-蔡②：换成其他非空值也须报错")
    if scids[0] != source.case_id:
        issues.append(f"⑤ 源题号逐值不一致（source_case_ids={scids[0]!r} ≠ 固定 {source.case_id!r}）")
    if (record.get("metadata") or {}).get("source_revision") != source.revision:
        issues.append("⑤ metadata.source_revision 与源题固定 revision 不一致")
    # ⑤ 105097-蔡②：内容指纹逐值核对（固定源登记值 vs metadata 登记值）
    md = record.get("metadata") or {}
    md_sha = md.get("source_content_sha256")
    if source.content_sha256:
        if md_sha != source.content_sha256:
            issues.append(f"⑤ metadata.source_content_sha256 与固定源内容指纹逐值不一致"
                          f"（实际 {(md_sha or '')[:16]!r} ≠ 固定 {source.content_sha256[:16]!r}）"
                          "——105097-蔡②：改摘要也须报错")
    elif md_sha:
        issues.append("⑤ 固定源未登记内容指纹而派生件自带 source_content_sha256——多出未经固定源登记的值")
    # ⑥ K：非空；与源显式 K/规则值一致（不一致在派生层已报错——此处兜底核对）
    k = record.get("evaluation_k")
    if k is None:
        issues.append("⑥ evaluation_k 缺失（须继承源题或显式登记）")
    else:
        try:
            expected_k = reconcile_evaluation_k(source.dataset_id,
                                                record.get("hop_count") or source.hop_count,
                                                source.explicit_k)
        except D7DerivationError as exc:
            issues.append(f"⑥ {exc}")
        else:
            if k != expected_k:
                issues.append(f"⑥ evaluation_k={k} 与核对值 {expected_k} 不一致（源显式 K={source.explicit_k}）")
    # ⑦ counts/mix/primary
    mix = record.get("source_dataset_mix") or {}
    counts = record.get("source_dataset_counts") or {}
    primary = record.get("primary_source_dataset")
    # 106376-蔡③：类型检查——mix 须为对象且权重为数值（字符串/布尔拒绝，
    # 防止 sum(str) 崩溃或字符串权重静默通过）
    mix_total: float | None = None
    if not isinstance(mix, dict):
        issues.append(f"⑦ source_dataset_mix 须为对象（实际 {type(mix).__name__}——106376-蔡③）")
        mix = {}
    else:
        bad_mix = [k for k, v in mix.items()
                   if isinstance(v, bool) or not isinstance(v, (int, float))]
        if bad_mix:
            issues.append(f"⑦ source_dataset_mix 含非数值权重 {bad_mix}"
                          f"（字符串/布尔拒绝——106376-蔡③；实际 "
                          f"{ {k: mix[k] for k in bad_mix} }）")
        else:
            mix_total = float(sum(mix.values()))
    if mix_total is not None and abs(mix_total - 1.0) > 1e-9:
        issues.append(f"⑦ source_dataset_mix 加和须为 1（实际 {mix_total}）")
    if set(mix) != {primary}:
        issues.append("⑦ source_dataset_mix 键须与 primary_source_dataset 一致（单源）")
    if counts != {source.dataset_id: 1}:
        issues.append("⑦ source_dataset_counts 须为 {源:1}（单源派生）")
    if primary != source.dataset_id:
        issues.append(f"⑦ primary_source_dataset 须为 {source.dataset_id}（实际 {primary}）")
    # ⑧ source 继承一致性（105097-蔡①：顶层枚举 + 原始事实两层分别核对）
    md = record.get("metadata") or {}
    expected_top = source.top_source or SOURCE_ENUM_DEFAULT_TOP.get(source.source_enum or "")
    if expected_top is None:
        issues.append(f"⑧ 源登记来源 {source.source_enum!r} 无默认顶层映射——须显式 top_source（105097-蔡①）")
    else:
        if record.get("source") != expected_top:
            issues.append(f"⑧ 顶层 source 与确认映射不一致（实际 {record.get('source')!r} ≠"
                          f" 映射 {expected_top!r}——已确认模型自出题路径显式 synthetic；SELF_GEN 原始事实留 metadata.source）")
        if record.get("source") not in CASE_SOURCE_VALUES:
            issues.append(f"⑧ 顶层 source={record.get('source')!r} 不在目标枚举 {CASE_SOURCE_VALUES}")
    if md.get("source") != source.source_enum:
        issues.append("⑧ metadata.source 与源题登记来源枚举不一致（真实来源须继承源题事实）")
    if source.source_fact and not md.get("source_fact"):
        issues.append("⑧ 源题来源事实（source_fact）未随附——原始来源事实不得丢弃")
    if not md.get("source_enum_status"):
        issues.append("⑧ source 枚举语义状态未登记（待契约确认标记缺失）")
    # ⑨ hop_count：D3 源须有机器可读跳数且随附；非 D3 不应登记
    # 106376-蔡③：值域检查前置类型检查——2.5 跳等非整数先拒（2≤2.5≤4 会
    # 混过区间判断，且浮点跳数与源整数登记不等值比较语义不明）
    rec_hop = record.get("hop_count")
    if rec_hop is not None and (isinstance(rec_hop, bool)
                                or not isinstance(rec_hop, int)):
        issues.append(f"⑨ hop_count 须为整数（实际 {rec_hop!r}——2.5 跳等非整数拒绝，"
                      "106376-蔡③）")
        rec_hop = None
    if source.dataset_id == "QA-D3":
        if record.get("hop_count") is None:
            issues.append("⑨ QA-D3 源派生件缺机器可读 hop_count（不默认 20）")
        elif record["hop_count"] != source.hop_count:
            issues.append("⑨ hop_count 与源题登记不一致")
    elif record.get("hop_count") is not None:
        issues.append("⑨ 非 QA-D3 源不应登记 hop_count")
    return issues


#: 稳定输入身份字段（105097-蔡④）：同源重放按此复用既有 case——
#: (源题号, 源固定 revision, 源内容指纹, 单题 unit_revision)
D7_IDENTITY_FIELDS = ("source_case_id", "source_revision", "source_content_sha256", "unit_revision")


def d7_case_identity(record: dict[str, Any]) -> tuple[str, str, str | None, str] | None:
    """从既有 d7_candidate.json 提取稳定输入身份；身份字段缺失/畸形返回 None。

    幂等契约（105097-蔡④）的复用键：同一固定源（题号+revision+内容指纹+unit_revision）
    重放时复用既有 case——不新增、不重复占号；身份不可识别的产物视为损坏，由
    runner 明确报错（不静默跳过）。
    """
    try:
        scids = record.get("source_case_ids") or []
        if len(scids) != 1 or not scids[0]:
            return None
        md = record.get("metadata") or {}
        rev = md.get("source_revision")
        if not rev or not record.get("unit_revision"):
            return None
        return (str(scids[0]), str(rev), md.get("source_content_sha256"), str(record["unit_revision"]))
    except (AttributeError, TypeError, KeyError):
        return None


def source_identity(source: D7SourceCase, unit_revision: str) -> tuple[str, str, str | None, str]:
    """源题稳定输入身份（与 d7_case_identity 同构）。"""
    return (source.case_id, source.revision, source.content_sha256, unit_revision)


def build_d1b_consumption_rows(
    sources: list[D7SourceCase],
    *,
    unit_revision: str,
    windows_by_doc: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """D1b 窗口消费骨架（105181 键修正：零模型调用——usage 恒 None，不补造）。

    - 消费键 = 陈宇契约四元组 (doc, block_id, sub_table, window_id)——
      window_id 在键内：同一 block 多个子表各 window_id=0、或同一子表
      window_id=0/1，均按四元组分别取回互不合并；
    - doc = gold_doc_ids 中的语料库文档标识（corpus doc_id——与 chunk/
      text_sha256 溯源同一命名空间；非 QA case_id/dataset_id）；
    - 默认每 doc 一条文本块占位窗（block_id=0/sub_table=0/window_id=0，
      kind=text，window_id_status=unassigned_pending_authorized_batch）；
      真实块/窗划分由转换层登记后经 windows_by_doc 传入——骨架不补造
      （兼容陈宇物料行键名 block_kind）；
    - 文本块 sub_table 恒 0；表格窗（kind=table）**原样保留**表头四字段
      （105215 陈宇物料口径）：header_confidence（枚举 confirmed_by_separator/
      derived 不改写）+ header_row_start/header_row_end 坐标对 +
      header_row_text（未登记即 None）；
    - 真实 usage 仅在未来已授权批次**自然命中样本全文**时登记。
    """
    rows: list[dict[str, Any]] = []
    for s in sources:
        for doc in s.gold_doc_ids:
            wins = (windows_by_doc or {}).get(doc)
            if wins is None:
                wins = [{"block_id": 0, "sub_table": 0, "window_id": 0, "kind": "text"}]
            for w in wins:
                kind = w.get("kind") or w.get("block_kind") or "text"
                row: dict[str, Any] = {
                    "key": {
                        "doc": doc,
                        "block_id": int(w["block_id"]),
                        "sub_table": int(w["sub_table"]) if w.get("sub_table") is not None else 0,
                        "window_id": int(w["window_id"]),
                    },
                    "kind": kind,
                    "window_id_status": ("unassigned_pending_authorized_batch"
                                         if w["window_id"] == 0 and not w.get("assigned")
                                         else "registered"),
                    "usage": None,
                    "usage_status": D1B_USAGE_STATUS,
                    "unit_revision": unit_revision,
                    # 血缘字段（非键——键仅四元组）
                    "source_dataset": s.dataset_id,
                    "source_case_id": s.case_id,
                    "source_revision": s.revision,
                    "source_content_sha256": s.content_sha256,
                }
                if kind == "text":
                    row["sub_table_note"] = "文本块——sub_table 恒 0（陈宇口径 105181）"
                else:  # table：表头四字段原样保留（105215 陈宇物料口径——不改写/不丢）
                    row["header_confidence"] = w.get("header_confidence")
                    row["header_row_start"] = w.get("header_row_start")
                    row["header_row_end"] = w.get("header_row_end")
                    row["header_row_text"] = w.get("header_row_text")
                rows.append(row)
    return rows


def fetch_d1b_rows(
    rows: list[dict[str, Any]], *,
    doc: str, block_id: int, sub_table: int, window_id: int,
) -> list[dict[str, Any]]:
    """按消费键四元组精确取回 D1b 消费行（105181 回归入口）。"""
    key = {"doc": doc, "block_id": block_id, "sub_table": sub_table, "window_id": window_id}
    return [r for r in rows if r.get("key") == key]


def validate_d1b_rows(rows: list[dict[str, Any]]) -> list[str]:
    """D1b 消费键结构校验（105181+105215）：键齐全/唯一、文本块 sub_table=0、
    表格窗保留表头四字段（header_confidence 枚举 + header_row 坐标对 + 文本）、
    usage 恒 None。枚举外值（如数值置信度）一律报错——防止改写/夹具倒退。"""
    issues: list[str] = []
    seen: set[tuple] = set()
    for r in rows:
        key = r.get("key") or {}
        if set(key) != set(D1B_CONSUMPTION_KEYS):
            issues.append(f"D1b 消费键字段不齐（实际 {sorted(key)} ≠ {list(D1B_CONSUMPTION_KEYS)}）")
            continue
        ident = (key["doc"], key["block_id"], key["sub_table"], key["window_id"])
        if ident in seen:
            issues.append(f"D1b 消费键重复（{ident}）")
        seen.add(ident)
        if r.get("kind") == "text" and key["sub_table"] != 0:
            issues.append(f"文本块 sub_table 须为 0（实际 {key['sub_table']}，doc={key['doc']}）")
        if r.get("kind") == "table":
            missing = [f for f in ("header_confidence",) + HEADER_ROW_FIELDS if f not in r]
            if missing:
                issues.append(f"表格窗缺表头字段 {missing}（doc={key['doc']}）")
            hc = r.get("header_confidence")
            if hc is not None and hc not in HEADER_CONFIDENCE_ENUM:
                issues.append(f"header_confidence={hc!r} 不在对接口径枚举 "
                              f"{HEADER_CONFIDENCE_ENUM}（doc={key['doc']}——原样保留，禁止改写/数值）")
            hs, he = r.get("header_row_start"), r.get("header_row_end")
            if (hs is None) != (he is None):
                issues.append(f"header_row 坐标对须同现/同缺（doc={key['doc']}：start={hs} end={he}）")
        if r.get("usage") is not None:
            issues.append("usage 须恒 None（仅未来已授权批次自然命中样本全文时登记）")
    return issues


def run_qad7_offline(
    sources: list[D7SourceCase],
    output_root: Path,
    *,
    source_dataset_versions: dict[str, str],
    evaluation_k: int | None = None,
    hop_count: int | None = None,
    diagnostic_reason: str = "",
    manual_paraphrases: dict[str, list[str]] | None = None,
    unit_revision: str = "r2",
    fixed_dataset_versions: dict[str, str] | None = None,
    windows_by_doc: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """D7 离线派生全链路（102886 → 105097 收尾）：固定源 → 派生 → 校验 → 导出。

    幂等契约（105097-蔡④ 重做）：按**稳定输入身份**（D7_IDENTITY_FIELDS）复用
    case——①同源重放（同题号/revision/指纹/unit_revision）复用原 case 不新增、
    不重复占号（登记 skipped_existing + identity_reused，重放漂移逐项报 issues）；
    ②新源追加正常分配下一号；③既有产物损坏（d7_candidate.json 缺失/不可解析/
    身份字段缺失）**明确报错**（D7DerivationError，列出损坏目录——不静默跳过、
    不覆盖）。runner 依赖：models.CaseIdAllocator 与 qad3.scan_qad3_allocated_ids。
    """
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids

    output_root.mkdir(parents=True, exist_ok=True)
    source_map = {s.case_id: s for s in sources}

    # —— 幂等前置扫描：既有 QAD7- 产物建身份索引；损坏明确报错 ——
    identity_index: dict[tuple, str] = {}
    corrupted: list[str] = []
    existing_qad7: set[str] = set()
    # 目录名并集（登记根扫描 + 实际目录枚举）——损坏产物解析不出 case_id
    # 时仍能被发现（105097-蔡④：损坏不静默漏扫）
    dir_ids = {p.name for p in output_root.iterdir()
               if p.is_dir() and p.name.startswith("QAD7-")}
    for cid in sorted(dir_ids | {c for c in scan_qad3_allocated_ids(output_root)
                                 if c.startswith("QAD7-")}):
        existing_qad7.add(cid)
        cand_path = output_root / cid / "d7_candidate.json"
        reason = None
        if not cand_path.exists():
            reason = "d7_candidate.json 缺失"
        else:
            try:
                rec = json.loads(cand_path.read_text(encoding="utf-8"))
                ident = d7_case_identity(rec)
                if ident is None:
                    reason = "身份字段缺失/畸形（source_case_ids/source_revision/unit_revision 不可识别）"
                else:
                    identity_index[ident] = rec.get("case_id") or cid
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                reason = f"d7_candidate.json 不可解析（{exc}）"
        if reason is not None:
            corrupted.append(f"{cid}: {reason}")
    if corrupted:
        raise D7DerivationError(
            "输出目录存在损坏/无法识别的 D7 产物（105097-蔡④ 明确报错，不静默跳过）：\n  "
            + "\n  ".join(sorted(corrupted))
            + "\n——请先修复或移出该目录后重跑；本 runner 不覆盖既有产物。")
    alloc = CaseIdAllocator.from_existing_ids(sorted(existing_qad7), dataset_id="QA-D7")

    summary: dict[str, Any] = {
        "pipeline_version": QAD7_PIPELINE_VERSION,
        "model_calls": 0,
        "formal_quota_registered": False,
        "sources_total": len(sources),
        "derived": 0,
        "skipped_existing": 0,
        "identity_reused": 0,
        "validation_pass": 0,
        "validation_fail": 0,
        "full_stratification_target": FULL_STRATIFICATION,
        "this_run_stratification": {},
        "dataset_version": None,
        "dataset_version_status": "待蔡侧控制层登记（包名描述不作正式数据集版本）",
        "unit_revision": unit_revision,
        "diagnostic": True,
        "idempotency_contract": {
            "identity_fields": list(D7_IDENTITY_FIELDS),
            "replay": "同稳定输入身份 → 复用原 case（不新增、不重复占号；漂移逐项报 issues "
                      "并计入失败汇总；复用前重算内容摘要并核验报告；题面/改写等内容输入"
                      "变化报冲突——106376-蔡②）",
            "append": "新源（身份未登记）→ 正常分配下一 QAD7- 编号",
            "corrupted": "既有产物身份不可识别/文件损坏 → D7DerivationError 明确报错",
        },
        "control_layer_note": "蔡俊杰控制层正式源资格与台账 unit_id 核定——本侧产出恒诊断身份；DERIVATION_SOURCES 接入前不伪称正式派生",
        "semantic_disclaimer": "结构与血缘校验通过 ≠ 混合分布检索效果已测——须 SUT 联调（本侧无 SUT）",
        "content_digest_contract": {
            "algo": CONTENT_DIGEST_ALGO,
            "input_fields": list(CONTENT_DIGEST_FIELDS),
            "serialization": "json.dumps(输入字段对象, ensure_ascii=False, sort_keys=True, separators=(',',':')) 的 sha256(utf-8)",
            "field_change_policy": "内容字段变化→摘要变化；metadata 登记字段（来源事实/占位标记等）补齐不影响摘要",
        },
        "d1b_consumption": {
            "keys": list(D1B_CONSUMPTION_KEYS),
            "contract": ("陈宇契约（105181 修正）：消费键 (doc, block_id, sub_table, window_id)"
                         "——window_id 在键内；doc=gold_doc_ids 语料文档标识；文本块 sub_table=0；"
                         "表格窗保留 header_row/header_confidence（未登记 None）"),
            "usage_policy": ("真实 usage 仅在未来已授权批次自然命中样本全文时登记"
                             "（pending_authorized_batch_full_text）——恒 None 不补造"),
        },
    }
    per_source: list[dict[str, Any]] = []
    for source in sources:
        # D3 源：机器可读跳数缺失/无效直接拒绝（不默认 20）
        effective_hop = hop_count if hop_count is not None else source.hop_count
        try:
            k_final = reconcile_evaluation_k(source.dataset_id, effective_hop, source.explicit_k)
            if evaluation_k is not None and evaluation_k != k_final:
                raise D7DerivationError(
                    f"显式 evaluation_k={evaluation_k} 与核对值 {k_final} 不一致（{source.case_id}）——报错不静默沿用")
        except D7DerivationError as exc:
            per_source.append({"source": source.case_id, "rejected": True, "reason": str(exc)})
            summary["derived"] += 1
            summary["validation_fail"] += 1
            continue
        # —— 幂等：同稳定输入身份 → 复用原 case（不新增、不覆盖） ——
        ident = source_identity(source, unit_revision)
        if ident in identity_index:
            reused_id = identity_index[ident]
            stored = json.loads((output_root / reused_id / "d7_candidate.json").read_text(encoding="utf-8"))
            drift = validate_d7_case(stored, source_map, fixed_dataset_versions=fixed_dataset_versions)
            # 106376-蔡②：复用前重算内容摘要并核验报告（登记值/终态复算/
            # validation_report 三方一致——改摘要为全 0 等篡改可检出）
            replay_issues = list(drift)
            recomputed = compute_d7_content_digest(stored)
            if stored.get("content_digest") != recomputed:
                replay_issues.append(
                    f"复用核验：内容摘要自不一致（登记 {str(stored.get('content_digest'))[:16]!r}"
                    f" ≠ 终态复算 {recomputed[:16]!r}——重放不覆盖，需人工裁决）")
            try:
                rep_json = json.loads((output_root / reused_id / "validation_report.json")
                                      .read_text(encoding="utf-8"))
                if rep_json.get("content_digest") != recomputed:
                    replay_issues.append("复用核验：validation_report 摘要与终态复算不一致")
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                replay_issues.append("复用核验：validation_report.json 缺失/不可解析")
            # 106376-蔡②：影响派生内容的输入变化（题面漂移/manual_paraphrases
            # 换改写等）→ 以当前输入重派生比对内容字段，明确报冲突
            fresh = derive_d7_case(
                source, source_dataset_versions=source_dataset_versions,
                evaluation_k=k_final, hop_count=effective_hop,
                manual_paraphrases=(manual_paraphrases or {}).get(source.case_id),
                unit_revision=unit_revision, diagnostic=True,
                diagnostic_reason=diagnostic_reason)
            if stored.get("content_digest") != compute_d7_content_digest(fresh):
                changed = [f for f in CONTENT_DIGEST_FIELDS
                           if json.dumps(stored.get(f), ensure_ascii=False, sort_keys=True)
                           != json.dumps(fresh.get(f), ensure_ascii=False, sort_keys=True)]
                replay_issues.append(
                    f"复用冲突：影响派生内容的输入变化（{changed}）——重放不覆盖，需人工裁决")
            summary["skipped_existing"] += 1
            summary["identity_reused"] += 1
            summary["replay_checked"] = summary.get("replay_checked", 0) + 1
            if replay_issues:
                # 106376-蔡②：题面漂移等重放问题计入失败汇总（不静默仅记录）
                summary["replay_drift_fail"] = summary.get("replay_drift_fail", 0) + 1
                summary["validation_fail"] += 1
            per_source.append({"case_id": reused_id, "source": source.case_id,
                               "skipped_existing": True, "identity_reused": True,
                               "replay_drift_issues": replay_issues})
            continue
        record = derive_d7_case(
            source,
            source_dataset_versions=source_dataset_versions,
            evaluation_k=k_final,
            hop_count=effective_hop,
            manual_paraphrases=(manual_paraphrases or {}).get(source.case_id),
            unit_revision=unit_revision,
            diagnostic=True,
            diagnostic_reason=diagnostic_reason,
        )
        case_id = alloc.next_id()
        record["case_id"] = case_id
        record["content_digest"] = compute_d7_content_digest(record)
        issues = validate_d7_case(record, source_map, fixed_dataset_versions=fixed_dataset_versions)
        case_dir = output_root / case_id
        if case_dir.exists():
            # 新号目录已被无身份产物占用——同损坏口径明确报错（不覆盖）
            raise D7DerivationError(
                f"新分配编号 {case_id} 的目录已存在但未登记稳定身份（{case_dir}）——"
                "占用来源不可识别（105097-蔡④ 损坏口径：明确报错，不覆盖）。"
                "请核查该目录后重跑。")
        case_dir.mkdir(parents=True, exist_ok=True)
        (case_dir / "d7_candidate.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n"
        )
        (case_dir / "validation_report.json").write_text(
            json.dumps({"case_id": case_id, "source": source.case_id, "issues": issues,
                         "content_digest": record.get("content_digest"),
                         "content_digest_algo": CONTENT_DIGEST_ALGO},
                        ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n"
        )
        ok = not issues
        summary["derived"] += 1
        summary["validation_pass" if ok else "validation_fail"] += 1
        summary["this_run_stratification"][source.dataset_id] = (
            summary["this_run_stratification"].get(source.dataset_id, 0) + 1
        )
        per_source.append({"case_id": case_id, "source": source.case_id,
                           "source_revision": source.revision, "evaluation_k": k_final,
                           "hop_count": effective_hop, "issues": issues,
                           "content_digest": record.get("content_digest")})
    summary["per_case"] = per_source
    # —— D1b 消费骨架（105181 键修正：陈宇四元组 (doc, block_id, sub_table,
    #    window_id)；usage 恒 None） ——
    d1b_rows = build_d1b_consumption_rows(
        sources, unit_revision=unit_revision, windows_by_doc=windows_by_doc)
    d1b_issues = validate_d1b_rows(d1b_rows)
    summary["d1b_consumption"]["rows"] = len(d1b_rows)
    summary["d1b_consumption"]["validation_issues"] = d1b_issues
    (output_root / "d1b_consumption.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in d1b_rows),
        encoding="utf-8", newline="\n")
    summary["ended_at"] = datetime.now(timezone.utc).isoformat()
    (output_root / "d7_offline_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n"
    )
    return summary
