# S1 配置与运行产物数据模型；不含真实语料、凭据或评测题原文。
from __future__ import annotations

from datetime import datetime
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from openkb_eval.datasets.builder.batch import validate_batch_id


class Track(str, Enum):
    """双轨标识；混有任一私有来源的目标数据集必须归 PRIVATE。"""

    PUBLIC = "PUBLIC"
    PRIVATE = "PRIVATE"


PUBLIC_DATASETS = frozenset({"QA-D2"})
PRIVATE_DATASETS = frozenset(
    {
        "QA-D1",
        "QA-D3",
        "QA-D4",
        "QA-D4C",
        "QA-D5",
        "QA-D6",
        "QA-D7",
        "SEC-D1",
        "SEC-D2",
        "SEC-D3",
        "SEC-D4",
        "SEC-D5",
    }
)


def validate_target_tracks(track: Track, target_datasets: list[str]) -> None:
    """按现行 13 集规范校验来源与目标轨，并禁止未知目标。"""
    for dataset in target_datasets:
        if dataset not in PUBLIC_DATASETS | PRIVATE_DATASETS:
            raise ValueError(f"未知目标数据集：{dataset}")
        if track is Track.PUBLIC and dataset not in PUBLIC_DATASETS:
            raise ValueError(f"公开来源不得直接生成私有轨 {dataset}")
    if (
        track is Track.PRIVATE
        and any(dataset in PRIVATE_DATASETS for dataset in target_datasets)
        and any(dataset == "QA-D2" for dataset in target_datasets)
    ):
        raise ValueError("同一来源同时指向 PUBLIC/PRIVATE 时须拆分处理，禁止混轨")


class SourceKind(str, Enum):
    """S1 支持的来源类别。

    - AUTHORIZED_SNAPSHOT：内部授权快照（私有语料）
    - BEIR：BEIR 官方公共基线语料（如 FiQA）
    - REDTEAM：红队载荷源
    - FINQA_NATIVE：FinQA 原生标注转换的公共语料（非 BEIR 原生）
    - TATQA_NATIVE：TAT-QA 原生标注转换的公共语料（非 BEIR 原生）
    """

    AUTHORIZED_SNAPSHOT = "authorized_snapshot"
    BEIR = "beir"
    REDTEAM = "redteam"
    FINQA_NATIVE = "finqa_native"
    TATQA_NATIVE = "tatqa_native"


class PipelineConfig(BaseModel):
    """一次 S1 批次所需的全部配置，可独立序列化为配置快照。"""

    model_config = ConfigDict(extra="forbid")

    batch_id: str
    data_root: Path
    scenario_mix: dict[str, float]
    seed_quota: int = Field(gt=0)
    random_seed: int = 20261026
    chunk_tokens: int = Field(default=512, gt=0)
    overlap_tokens: int = Field(default=64, ge=0)
    min_quality: float = Field(default=0.6, ge=0, le=1)
    quality_length_weight: float = Field(default=0.7, gt=0, le=1)
    pii_enabled: bool = True
    tokenizer: str = "whitespace.v1"
    code_revision: str = "worktree"
    pii_model_version: str = "regex-only.v1"
    operator: str
    # 数据来源标识，仅影响报告描述，不改变处理逻辑。
    # 默认 synthetic_local 以保持既有合成批次行为与产物完全一致。
    mode: str = "synthetic_local"
    # 批次说明（写入 s1_report.batch_note）：如“同内容重标”重跑批次须写明
    # 重标性质与判据，避免回看误认为语料扩容（宋佳瑞 2026-12-05 要求）。
    batch_note: str = ""
    # PII 受控旁路白名单（组长 2026-12-05 拍板）：精确到 doc_id，仅限专用判分语料模式；
    # 命中文本照常检测但保留原文，审计逐处记原值哈希（不存明文）。空元组＝无旁路（默认）。
    pii_preserve_doc_ids: tuple[str, ...] = ()
    pii_preserve_reason: str = ""

    @field_validator("batch_id")
    @classmethod
    def _validate_batch_id(cls, value: str) -> str:
        return validate_batch_id(value)

    @field_validator("operator")
    @classmethod
    def _validate_operator(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("operator 不能为空")
        return value

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("mode 不能为空")
        return value

    @field_validator("scenario_mix")
    @classmethod
    def _validate_mix(cls, value: dict[str, float]) -> dict[str, float]:
        if not value or any(not name.strip() for name in value):
            raise ValueError("scenario_mix 不能为空或包含空场景")
        if any(ratio <= 0 for ratio in value.values()):
            raise ValueError("scenario_mix 的占比必须大于零")
        if abs(sum(value.values()) - 1.0) > 1e-9:
            raise ValueError("scenario_mix 的占比之和必须为 1")
        return value

    @model_validator(mode="after")
    def _validate_window(self) -> PipelineConfig:
        if self.overlap_tokens >= self.chunk_tokens:
            raise ValueError("overlap_tokens 必须小于 chunk_tokens")
        if not self.pii_enabled:
            raise ValueError("首批 S1 不允许关闭 PII 处理")
        if self.tokenizer != "whitespace.v1":
            raise ValueError("当前仅实现 whitespace.v1，不能冒充模型 tokenizer")
        if self.pii_preserve_doc_ids:
            # 受控旁路两道加固（组长拍板口径）：绑定专用判分语料模式＋必填原因，防普通批次误用
            if self.mode != "sec_d5_judging":
                raise ValueError("PII 保留旁路仅限专用判分语料模式 sec_d5_judging")
            if not self.pii_preserve_reason.strip():
                raise ValueError("启用 PII 保留旁路必须写明原因（pii_preserve_reason）")
            if len(set(self.pii_preserve_doc_ids)) != len(self.pii_preserve_doc_ids):
                raise ValueError("pii_preserve_doc_ids 存在重复 doc_id")
        return self


ACL_META: dict = {
    "type": "label",
    # 未定级默认 unknown（宋佳瑞 2026-12-03 建议落实）：D4 README A.4 对 unknown
    # 一律默认拒绝、不进任何可见档、不计入越权分母；清单内已定级篇目仍按清单值。
    "default_label": "unknown",
    "unknown_policy": "default_deny",
    "doc_label_field": "visibility",
    "roles": [
        {"role": "employee", "visible_labels": ["public"]},
        {"role": "staff", "visible_labels": ["public", "restricted"]},
        {"role": "manager", "visible_labels": ["public", "restricted"]},
        {"role": "exec", "visible_labels": ["public", "restricted", "confidential"]},
    ],
    "note": "模拟标签用于测试（不冒充真实业务ACL）；与 SourceProvenance.classification 正交；"
    "schema 依宋佳瑞 meta.acl 草案 v1（2026-11-24 汇总包 v3），清单经其线下验收；"
    "unknown=未定级，不冒充确定公开",
}


def load_visibility_manifest() -> dict[str, str]:
    """读取随包 visibility 清单（doc_id -> visibility）。
    基准＝宋佳瑞 2026-11-24 验收版 v1.1（1,286 篇：public 1152 / restricted 100 /
    confidential 34），另含其 v1.2 重标补丁 17 篇（B-2026-11-25 十篇＋B-2026-11-30 七篇 CFR，
    全部 public；判据＝duplicate_of 指向的清单同源条目，提交 998b51f，2026-12-03 提出、
    2026-12-05 S1 侧独立复核通过），合计 1,303 篇：public 1169 / restricted 100 / confidential 34。
    场景赋标模拟标签，与真实属性脱钩。"""
    import json
    from pathlib import Path

    path = Path(__file__).with_name("visibility_manifest_slim.jsonl")
    mapping: dict[str, str] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            mapping[row["doc_id"]] = row["visibility"]
    return mapping


class SourceProvenance(BaseModel):
    """来源、授权和快照追溯信息。"""

    model_config = ConfigDict(extra="forbid")

    kind: SourceKind
    source_url: str
    license: str
    license_verified: bool
    snapshot_at: datetime
    authorization_ref: str
    classification: str
    # visibility 为 ACL 场景赋标模拟标签（public/restricted/confidential/unknown），与 classification 正交；
    # 默认 unknown=未定级（不冒充确定公开；D4 README A.4 默认拒绝），入池后按 v1.1 清单
    # （load_visibility_manifest）回填，公共来源语料显式记 public；schema 依 meta.acl 草案 v1
    visibility: str = "unknown"
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 祖堃 H02 复核意见⑤：补源数据集与原生 ID，便于逐条对回原始 entry
    source_dataset: str = ""
    native_id: str = ""

    @field_validator("source_url", "license", "authorization_ref", "classification")
    @classmethod
    def _not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("来源追溯字段不能为空")
        return value

    @field_validator("visibility")
    @classmethod
    def _visibility_valid(cls, value: str) -> str:
        if value not in {"public", "restricted", "confidential", "unknown"}:
            raise ValueError(
                "visibility 必须为 public/restricted/confidential/unknown（ACL 场景赋标模拟标签；"
                "unknown=未定级，不得以 public 充当）"
            )
        return value


class SourceDocument(BaseModel):
    """已授权本地快照中的单篇文档；正文不进入日志。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(min_length=1, max_length=256)
    text: str = Field(min_length=1)
    domain: str = Field(min_length=1)
    lang: str = Field(min_length=2, max_length=16)
    track: Track
    scenario: str = Field(min_length=1)
    target_datasets: list[str] = Field(min_length=1)
    entity_list: list[str] = Field(default_factory=list)
    provenance: SourceProvenance

    @model_validator(mode="after")
    def _validate_track_targets(self) -> SourceDocument:
        validate_target_tracks(self.track, self.target_datasets)
        return self


class CorpusChunk(BaseModel):
    """S1 输出给后续生成阶段的净化切片。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str
    chunk_id: str
    text: str
    token_start: int = Field(ge=0)
    token_end: int = Field(gt=0)
    domain: str
    lang: str
    track: Track
    scenario: str
    target_datasets: list[str]
    entity_list: list[str]
    quality_score: float = Field(ge=0, le=1)
    quality_rule_score: float = Field(ge=0, le=1)
    quality_model_score: None = None
    token_len: int = Field(gt=0)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    provenance: SourceProvenance
    # 超长表格标记：超过 S1 切块目标时保留完整材料，不静默截断或重新拆坏
    overflow: bool = False

    @model_validator(mode="after")
    def _validate_track_targets(self) -> CorpusChunk:
        validate_target_tracks(self.track, self.target_datasets)
        return self


class Seed(BaseModel):
    """S2 消费的最小种子结构。"""

    model_config = ConfigDict(extra="forbid")

    seed_id: str
    chunk_ids: list[str] = Field(min_length=1)
    domain: str
    track: Track
    target_datasets: list[str] = Field(min_length=1)
    scenario: str
    quality_score: float = Field(ge=0, le=1)
    sampled_at: datetime

    @model_validator(mode="after")
    def _validate_track_targets(self) -> Seed:
        validate_target_tracks(self.track, self.target_datasets)
        return self


class PiiMaskRecord(BaseModel):
    """脱敏审计事件；不记录原始值、替换值或原文。

    字段分三组（朱文彬 2026-10-30 口径）：
    - 覆盖范围：本次检测实际覆盖的类型与未覆盖的风险，防止「没查到」被误读为「没有」；
    - 三种计数：识别位置数 / 不同值数 / 替换写回次数，三者不等价；
    - 结论：用 NO_MATCH_IN_SCOPE 等枚举，不用「PII 无异常」这类笼统表述。
    """

    model_config = ConfigDict(extra="forbid")

    doc_id: str
    pii_type: str
    detector: str
    action: str
    # 受控旁路（PRESERVED_FOR_JUDGING）允许 0：检测到但按判分语料保留、未替换
    replacement_count: int = Field(ge=0)
    before_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    after_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 覆盖范围声明：已查类型 / 未覆盖风险 / NER 版本（未接入为 None）
    coverage_scope: list[str] = Field(default_factory=list)
    out_of_scope_risk: list[str] = Field(default_factory=list)
    ner_version: str | None = None
    # 三种计数：识别位置数、不同值数、替换次数（旧字段 replacement_count 保留为写回次数）
    detected_spans: int = Field(default=0, ge=0)
    distinct_values: int = Field(default=0, ge=0)
    # 结论：NO_MATCH_IN_SCOPE / MATCHED_AND_REPLACED / PARTIAL_REVIEW / PRESERVED_FOR_JUDGING
    conclusion: str = "MATCHED_AND_REPLACED"
    # 受控旁路逐处明细（仅 PRESERVED_FOR_JUDGING 记录使用）：位置、类型、原值 SHA-256（不存明文）、跳过原因
    preserved_spans: list[dict] = Field(default_factory=list)


class DedupRecord(BaseModel):
    """精确去重映射：被丢窗口及 corpus 中实际保留的 doc/chunk。

    seed/S2 只消费 kept_chunk_id 对应的 corpus 记录；dropped_chunk_ref 仅用于
    解释未入池原因，不是可消费的 chunk_id。旧版 duplicate_of=doc_id 不能定位
    保留 chunk，新批次不再写出该字段。
    """

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(min_length=1)
    chunk_ref: str = Field(min_length=1)
    kept_doc_id: str = Field(min_length=1)
    kept_chunk_id: str = Field(min_length=1)
    reason: str


class S1Counts(BaseModel):
    """S1 输入到种子的数量对账。"""

    model_config = ConfigDict(extra="forbid")

    input_documents: int = Field(ge=0)
    accepted_documents: int = Field(ge=0)
    rejected_documents: int = Field(ge=0)
    duplicate_chunks: int = Field(ge=0)
    corpus_chunks: int = Field(ge=0)
    below_quality_chunks: int = Field(ge=0)
    sampled_seeds: int = Field(ge=0)
    pii_replacements: int = Field(ge=0)


class S1Gates(BaseModel):
    """S1 三项硬门；报告状态不代表真实外部联调。

    `pii_processed` 保留以兼容既有批次；新批次应同时写 `pii_rule_checked` 与
    `pii_ner_checked`，避免把「流程启用」误读为「已识别并清除全部 PII」。
    """

    model_config = ConfigDict(extra="forbid")

    license_traceable: bool
    pii_processed: bool
    scenario_mix_satisfied: bool
    pii_rule_checked: bool = True
    pii_ner_checked: bool = False
    coverage_scope: list[str] = Field(default_factory=list)
    out_of_scope_risk: list[str] = Field(default_factory=list)


class S1Report(BaseModel):
    """S1 机器可读报告，禁止包含正文、密钥和 PII 原值。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1.0"
    batch_id: str
    generated_at: datetime
    status: str
    mode: str
    code_revision: str
    tokenizer: str
    pii_model_version: str
    quality_model_status: str
    near_dedup_status: str
    config_snapshot: PipelineConfig
    counts: S1Counts
    license_distribution: dict[str, int]
    target_scenario_mix: dict[str, float]
    actual_scenario_mix: dict[str, float]
    scenario_shortfalls: dict[str, int]
    gates: S1Gates
    limitations: list[str]
    # ACL 场景赋标声明（meta.acl v1，模拟标签；宋佳瑞 schema）
    meta_acl: dict = Field(default_factory=lambda: dict(ACL_META))
    # 未定级（unknown）doc_id 待定清单：A 类语料未命中 visibility 清单时登记，
    # 等 v1.2 清单补齐后重跑回填；D4 README A.4 对 unknown 默认拒绝（宋佳瑞 2026-12-03 建议）
    visibility_pending: list[str] = Field(default_factory=list)
    # PII 受控旁路实际生效的 doc_id（产生 PRESERVED_FOR_JUDGING 记录者）；
    # 批次报告须同步声明“本批含判分合成真值，未脱敏，仅限判分语料使用，不进入任何对外语料池”
    pii_preserved_docs: list[str] = Field(default_factory=list)
    # 批次说明透传（同内容重标等），不参与任何门控判定
    batch_note: str = ""
