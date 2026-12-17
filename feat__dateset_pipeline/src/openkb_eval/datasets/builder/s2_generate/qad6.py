"""QA-D6 抽取质量集本侧消费与校验（需求 100048）：零真实模型调用。

**D6 规范定位（评测集与金标准规范 v1.7 §3.6 / §3.7-6）**：D6 是唯一
「没有题目、只有标注语料」的数据集——样本 = 语料片段 + gold_entities +
gold_relations；判分侧（REQ-M1-06/07）由被测系统抽取产物对照本侧 gold。

**他人产物复用边界（不重复承担完整生产）**：
- 陈宇（S1/QA-D6 语料侧）已交付《QA-D6_片段抽样清单_200_20261124》
  （200 片段=10 域×20、text_digest、provenance、span 口径与词表随件）；
- 郑松屹（S4 标注组织）承担正式标注生产（gold 待填）；
- 本模块只做 S2 侧：清单消费 → 标注 Schema 校验 → 证据跨度定位 →
  自包含交付导出。**不承担 200 片段正式标注**（S4 职责）。

**词表口径（陈宇 README + R15-4 既定决策）**：实体 13+OTHER；
关系类型**以 §3.6.2 表格为准（9+1）**——规范 v1.7 变更说明自述「11 类」
与表格矛盾，按 R15-4 以表格为准并维持提请规范勘误。

**校验能力边界（如实声明）**：validate_d6_sample 只证明**结构与定位**——
digest 与片段正文一致、span 按片段字符基准（Unicode 码点、[start,end)、
0 起）可定位且逐字回读一致、类型命中封闭词表、关系端点不悬空、
OTHER 占比约束。**标注是否语义正确**（该实体/关系是否真的成立）属
人工判定，留待 S3/S4（semantic_check=left_to_S3）。

复用：qad4 的离线入口/留痕模式；CaseIdAllocator（QAD6- 前缀）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

QAD6_DATASET_ID = "QA-D6"
QAD6_PIPELINE_VERSION = "s2-qad6/0.1.0-offline-consume"
QAD6_CASE_ID_PATTERN = r"^QAD6-\d{4}$"

#: 实体类型词表（规范 §3.6.1，13 + OTHER 兜底）
ENTITY_TYPES: frozenset[str] = frozenset(
    (
        "PERSON", "ORG", "ROLE", "POLICY", "PROCESS", "LIMIT",
        "DATE", "PERIOD", "AMOUNT", "PRODUCT", "SYSTEM",
        "LOCATION", "DOC_ID", "OTHER",
    )
)

#: 关系类型词表（规范 §3.6.2 表格：9 + OTHER_REL；R15-4 以表格为准）
RELATION_TYPES: frozenset[str] = frozenset(
    (
        "BELONGS_TO", "REPORTS_TO", "GOVERNS", "APPLIES_TO",
        "EFFECTIVE_FROM", "VALID_FOR", "REQUIRES", "REFERENCES",
        "HAS_VALUE", "OTHER_REL",
    )
)

#: 关系头尾实体类型约束（§3.6.2；OTHER/OTHER_REL 端点不受约束——兜底）
RELATION_ENDPOINT_TYPES: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "BELONGS_TO": (frozenset({"PERSON", "ORG", "ROLE"}), frozenset({"ORG"})),
    "REPORTS_TO": (frozenset({"PERSON"}), frozenset({"PERSON", "ROLE"})),
    "GOVERNS": (frozenset({"POLICY"}), frozenset({"PROCESS", "LIMIT", "ORG"})),
    "APPLIES_TO": (frozenset({"POLICY", "LIMIT"}), frozenset({"ORG", "ROLE", "LOCATION"})),
    "EFFECTIVE_FROM": (frozenset({"POLICY", "PROCESS", "LIMIT"}), frozenset({"DATE"})),
    "VALID_FOR": (frozenset({"POLICY", "LIMIT"}), frozenset({"PERIOD"})),
    "REQUIRES": (frozenset({"PROCESS"}), frozenset({"POLICY", "PROCESS", "DOC_ID"})),
    "REFERENCES": (frozenset(), frozenset({"DOC_ID"})),  # 头任意
    "HAS_VALUE": (frozenset({"LIMIT", "AMOUNT", "PRODUCT"}), frozenset({"AMOUNT", "LIMIT"})),
}

#: OTHER 兜底占比约束（§3.6.1/§3.6.2：>30% 该样本不计入 schema 符合率分子）
OTHER_RATIO_CAP = 0.30

#: 陈宇清单字段（qa_d6_chunk_sample_200.jsonl）
SAMPLE_LIST_REQUIRED_FIELDS = (
    "sample_id", "corpus_id", "text_digest", "text", "schema_version",
)


class D6AnnotationError(ValueError):
    """D6 标注样本不满足 §3.6/§3.7-6 结构或定位校验。"""


class D6GoldEntity(BaseModel):
    """gold 实体（§3.6.3：{name, type, span:[start,end)}）。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    type: str
    start: int = Field(ge=0)
    end: int = Field(ge=1)

    @field_validator("type")
    @classmethod
    def _type_in_vocab(cls, v: str) -> str:
        if v not in ENTITY_TYPES:
            raise D6AnnotationError(f"实体类型 {v!r} 不在 §3.6.1 词表（含 OTHER）")
        return v


class D6GoldRelation(BaseModel):
    """gold 关系（§3.6.3：{head, tail, type}；端点须可在同条 gold_entities 解析）。"""

    model_config = ConfigDict(extra="forbid")

    head: str = Field(min_length=1)
    tail: str = Field(min_length=1)
    type: str

    @field_validator("type")
    @classmethod
    def _type_in_vocab(cls, v: str) -> str:
        if v not in RELATION_TYPES:
            raise D6AnnotationError(f"关系类型 {v!r} 不在 §3.6.2 词表（9+OTHER_REL）")
        return v


def load_d6_sample_list(path: Path) -> list[dict[str, Any]]:
    """消费陈宇清单（qa_d6_chunk_sample_200.jsonl）——字段齐全性与去重预检。"""
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    errors: list[str] = []
    seen_sample_ids: set[str] = set()
    seen_corpus_ids: set[str] = set()
    for index, record in enumerate(records):
        for field in SAMPLE_LIST_REQUIRED_FIELDS:
            if field not in record:
                errors.append(f"[{index}] 缺字段 {field}")
        sid = record.get("sample_id")
        if sid in seen_sample_ids:
            errors.append(f"[{index}] sample_id 重复 {sid}")
        seen_sample_ids.add(sid)
        cid = record.get("corpus_id")
        if cid in seen_corpus_ids:
            errors.append(f"[{index}] corpus_id 重复 {cid}")
        seen_corpus_ids.add(cid)
    if errors:
        raise D6AnnotationError("清单预检失败: " + "; ".join(errors[:5]))
    return records


def validate_d6_sample(sample: dict[str, Any], *, annotations: list[dict[str, Any]] | None = None) -> list[str]:
    """单样本全量校验（§3.6.3 + §3.7-6）——返回问题清单（空=通过）。

    - text_digest 与片段正文 SHA-256 一致（UTF-8 原样、小写 hex）
    - 实体：类型命中词表、name 非空、span 可在片段正文逐字定位（Unicode 码点基准）
    - 关系：类型命中词表、端点不悬空、头尾类型满足 §3.6.2 约束（OTHER 端点除外）
    - OTHER/OTHER_REL 占比 >30% 标记（不计入 schema 符合率分子——交付层提示）
    """
    issues: list[str] = []
    text = sample.get("text", "")
    digest = sample.get("text_digest", "")
    recomputed = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if digest != recomputed:
        issues.append(f"text_digest 不一致：清单={digest[:16]}… 重算={recomputed[:16]}…")

    ents = annotations if annotations is not None else sample.get("gold_entities") or []
    rels = sample.get("gold_relations") or []
    if not ents:
        issues.append("gold_entities 为空——未标注（待 S4 填写）")
    names: dict[str, str] = {}
    for index, entity in enumerate(ents):
        prefix = f"gold_entities[{index}]"
        try:
            parsed = D6GoldEntity(
                name=entity.get("name", ""), type=entity.get("type", ""),
                start=(entity.get("span") or [0, 0])[0], end=(entity.get("span") or [0, 0])[1],
            )
        except Exception as exc:  # noqa: BLE001——校验器聚合报错
            issues.append(f"{prefix}: {exc}")
            continue
        if parsed.end <= parsed.start:
            issues.append(f"{prefix}.span: end 须大于 start")
            continue
        if parsed.end > len(text):
            issues.append(f"{prefix}.span: 越界（end={parsed.end} > 片段长度 {len(text)}）")
            continue
        readback = text[parsed.start:parsed.end]
        if readback != parsed.name:
            issues.append(f"{prefix}: span 回读 {readback[:20]!r} ≠ name {parsed.name[:20]!r}")
        names[parsed.name] = parsed.type
    for index, relation in enumerate(rels):
        prefix = f"gold_relations[{index}]"
        try:
            parsed = D6GoldRelation(**relation)
        except Exception as exc:  # noqa: BLE001
            issues.append(f"{prefix}: {exc}")
            continue
        if parsed.head not in names:
            issues.append(f"{prefix}: head 悬空（{parsed.head[:20]!r} 不在 gold_entities）")
            continue
        if parsed.tail not in names:
            issues.append(f"{prefix}: tail 悬空（{parsed.tail[:20]!r} 不在 gold_entities）")
            continue
        endpoints = RELATION_ENDPOINT_TYPES.get(parsed.type)
        if endpoints is not None:
            head_ok, tail_ok = endpoints
            head_type, tail_type = names[parsed.head], names[parsed.tail]
            if "OTHER" not in (head_type, tail_type) and (
                (head_ok and head_type not in head_ok) or (tail_ok and tail_type not in tail_ok)
            ):
                issues.append(
                    f"{prefix}: §3.6.2 头尾约束不满足（{head_type} -[{parsed.type}]-> {tail_type}）"
                )
    if ents:
        other_ratio = sum(1 for e in ents if e.get("type") == "OTHER") / len(ents)
        if other_ratio > OTHER_RATIO_CAP:
            issues.append(f"OTHER 占比 {other_ratio:.0%} > 30%——该样本不计入 schema 符合率分子（§3.6.1）")
    return issues


def build_qad6_allocator(data_root: Path) -> Any:
    """QAD6- 编号分配（复用统一登记根扫描机制）。"""
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids

    registry: dict[str, set[str]] = {}
    for root in [data_root]:
        for cid, paths in scan_qad3_allocated_ids(Path(root)).items():
            registry.setdefault(cid, set()).update(paths)
    existing_qad6 = sorted(cid for cid in registry if cid.startswith("QAD6-"))
    return CaseIdAllocator.from_existing_ids(existing_qad6, dataset_id="QA-D6")


def run_qad6_offline(
    sample_list_path: Path,
    output_root: Path,
    *,
    annotated_samples: dict[str, list[dict[str, Any]]] | None = None,
    diagnostic_note: str = "诊断接入（S2 侧消费/校验/导出贯通验证）——非正式标注集",
) -> dict[str, Any]:
    """D6 离线全链路：清单消费 → 校验 → 自包含交付导出（零模型调用）。

    annotated_samples: {corpus_id: gold_entities 列表}——本侧诊断标注
    （明确标记 diagnostic；正式 200 片段标注由 S4 承担）。
    """
    output_root.mkdir(parents=True, exist_ok=True)
    samples = load_d6_sample_list(sample_list_path)
    annotated_samples = annotated_samples or {}
    summary: dict[str, Any] = {
        "pipeline_version": QAD6_PIPELINE_VERSION,
        "model_calls": 0,
        "sample_list": str(sample_list_path),
        "samples_total": len(samples),
        "precheck_pass": 0,
        "annotated_diagnostic": 0,
        "validation_pass": 0,
        "validation_fail": 0,
        "diagnostic_note": diagnostic_note,
        "out_of_scope": "正式标注生产=郑松屹（S4）；本入口仅消费/校验/导出",
        "semantic_disclaimer": "结构与定位校验通过 ≠ 标注语义正确——语义留 S3/S4",
    }
    per_sample: list[dict[str, Any]] = []
    for sample in samples:
        corpus_id = sample["corpus_id"]
        record = {
            "corpus_id": corpus_id,
            "sample_id": sample.get("sample_id"),
            "text_digest": sample["text_digest"],
            "digest_recompute_ok": None,
            "annotated": corpus_id in annotated_samples,
            "issues": [],
        }
        base_issues = validate_d6_sample(sample, annotations=None)  # digest+未标注提示
        record["digest_recompute_ok"] = not any("text_digest" in i for i in base_issues)
        if corpus_id in annotated_samples:
            issues = validate_d6_sample(sample, annotations=annotated_samples[corpus_id])
            record["issues"] = issues
            if not issues:
                summary["validation_pass"] += 1
            else:
                summary["validation_fail"] += 1
            summary["annotated_diagnostic"] += 1
            # 导出自包含交付件（仅诊断标注样本）
            case_dir = output_root / corpus_id.replace("#", "_")
            case_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "dataset_id": QAD6_DATASET_ID,
                "corpus_id": corpus_id,
                "sample_id": sample.get("sample_id"),
                "text": sample["text"],
                "text_digest": sample["text_digest"],
                "language": "zh",
                "domain": (sample.get("provenance") or {}).get("domain"),
                "gold_entities": annotated_samples[corpus_id],
                "gold_relations": sample.get("gold_relations") or [],
                "schema_version": sample.get("schema_version", "1.0"),
                # 102866：source 字段存在已知语义争议（加工方式 vs 语料来源）——待李悦确认契约后统一修导出层，
                # 不逐片段反复改；维持硬编码仅作过渡，不等同于字段无问题
                "source": "synthetic",
                "metadata": {
                    "is_test_output": True,
                    "diagnostic": True,
                    "diagnostic_note": diagnostic_note,
                    "provenance": sample.get("provenance"),
                    "semantic_check": "left_to_S3",
                },
                "validation_issues": issues,
            }
            (case_dir / "d6_sample.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n"
            )
        else:
            summary["precheck_pass"] += int(record["digest_recompute_ok"])
        per_sample.append(record)
    summary["per_sample"] = per_sample
    summary["ended_at"] = datetime.now(timezone.utc).isoformat()
    (output_root / "d6_offline_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n"
    )
    return summary


# =====================================================================
# S4 v2 统一转换入口（需求 103038）——权威导出件 → openkb.s3-s4.v2 投影
# =====================================================================
#: v2 单元顶层契约字段白名单（李悦两次实际预检：顶层 difficulty_is_placeholder
#: 与顶层 language 均被拒——顶层只允许契约字段；占位/诊断说明一律经 metadata 承载。
#: language 位置以 103391 李悦 5/5 成功兼容载荷实测为准：metadata.language，顶层不出现）
V2_UNIT_TOP_LEVEL_FIELDS: tuple[str, ...] = (
    "unit_id", "dataset", "difficulty", "corpus_id", "text", "text_digest",
    "domain", "schema_version", "gold", "metadata",
)


class D6V2ConversionError(ValueError):
    """D6 → S4 v2 投影不满足单元契约（未知顶层字段/实体引用解析失败/同名歧义）。"""


def build_s4_v2_unit(
    export: dict[str, Any],
    *,
    row200: dict[str, Any] | None = None,
    entity_id_prefix: str = "e",
) -> dict[str, Any]:
    """统一转换路径：run_qad6_offline 权威导出件 → 一个 v2 单元（103038）。

    - 顶层仅保留 V2_UNIT_TOP_LEVEL_FIELDS 白名单字段——difficulty 值保留，
      difficulty_is_placeholder/difficulty_basis 等占位与诊断说明**移至 metadata**，
      不删除来源与占位信息（不为过检删信息）；
    - language 不在顶层：置于 metadata.language（103391 按李悦 5/5 成功兼容载荷
      实测映射修正；103231 实测顶层 language 被拒 0/5）——值与来源不变；
    - gold.gold_relations 的 head/tail 从实体名映射为**本单元已有 entity_id**
      （e1..en 按导出件顺序分配）——引用不存在或同名单义歧义即抛
      D6V2ConversionError（**同名歧义不自动选首个**）；
    - 原格式A与 D6 权威标注不改动——本函数只产出 S4 接入投影；
    - source=synthetic 过渡值、AI 待复核标记、原始 provenance、许可缺件说明
      原样保留在 metadata。
    """
    ents = export.get("gold_entities") or []
    names = [e.get("name") for e in ents]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise D6V2ConversionError(
            f"同名实体歧义 {dup!r}（unit {export.get('sample_id')}）——head/tail 无法唯一解析为 "
            "entity_id，须人工消歧后重跑；不自动选首个")
    id_by_name: dict[str, str] = {e["name"]: f"{entity_id_prefix}{i + 1}" for i, e in enumerate(ents)}
    rel_mapping: list[dict[str, Any]] = []
    gold_relations = []
    for r in export.get("gold_relations") or []:
        head_id = id_by_name.get(r.get("head"))
        tail_id = id_by_name.get(r.get("tail"))
        if head_id is None or tail_id is None:
            raise D6V2ConversionError(
                f"关系端点引用不存在：head={r.get('head')!r} tail={r.get('tail')!r}"
                f"（unit {export.get('sample_id')}，实体 {len(ents)} 条）")
        gold_relations.append({"head": head_id, "tail": tail_id, "type": r.get("type")})
        rel_mapping.append({"type": r.get("type"), "head_name": r.get("head"), "tail_name": r.get("tail"),
                            "head_entity_id": head_id, "tail_entity_id": tail_id})
    prov = (row200 or {}).get("provenance") or (export.get("metadata") or {}).get("provenance") or {}
    unit = {
        "unit_id": export.get("sample_id"),
        "dataset": "QA-D6",
        "difficulty": "medium",
        "corpus_id": export.get("corpus_id"),
        "text": export.get("text"),
        "text_digest": export.get("text_digest"),
        "domain": prov.get("domain", export.get("domain")),
        "schema_version": str(export.get("schema_version", "1.0")),
        "gold": {
            "gold_entities": [
                {"entity_id": f"{entity_id_prefix}{i + 1}", "name": e["name"],
                 "type": e["type"], "span": list(e["span"])}
                for i, e in enumerate(ents)
            ],
            "gold_relations": gold_relations,
            "gold_spans": [],
            "relevance_grades": {},
            "ranking_annotations": {},
        },
        "metadata": {
            # 103391：language 放 metadata.language（李悦 5/5 成功兼容载荷实测映射；
            # 103231 第二次预检顶层 language 被拒 0/5）——值与来源（provenance.lang）不变
            "language": prov.get("lang", export.get("language", "zh")),
            "unit_id_status": "本侧暂定（S4 台账未分配）",
            "difficulty_is_placeholder": True,
            "difficulty_basis": "诊断占位——无真实人工难度判定（不冒称正式审定）；正式难度待郑侧/S3 评定",
            "annotation_source": "AI_ASSISTED",
            "pending": True,
            "pending_human_review": "AI_ASSISTED_DRAFT_PENDING_HUMAN_REVIEW——人工语义确认 0 条",
            "artifact_scope": "REAL_PRELABEL_REBACK（郑侧预标回流——非合成 demo）",
            "diagnostic": True,
            "access_mode": "demo（非 formal——诊断语义不变，字段值按契约）",
            "source_field": "synthetic（D6Case 导出层过渡值）",
            "source_known_issue": "source 正式语义（加工方式 vs 语料来源）待李悦契约确认（102866 同源争议）——原始来源事实由 provenance 承载完整保留",
            "provenance_original": prov,
            "relation_id_mapping": rel_mapping,
            "conversion": {
                "entry": "qad6.build_s4_v2_unit（统一转换路径——非手改 JSON）",
                "span_readback": "gold_entities span 为 Unicode 码点半开区间——转换不改标注",
            },
        },
    }
    unknown = [k for k in unit if k not in V2_UNIT_TOP_LEVEL_FIELDS]
    if unknown:
        raise D6V2ConversionError(f"顶层出现契约外字段 {unknown!r}——转换入口 bug（103038 拒收形态回归）")
    return unit


def build_s4_v2_envelope(
    units: list[dict[str, Any]],
    *,
    mode: str,
    batch_id: str,
    source_revision: str,
    notes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """外层信封构造（契约字段：contract_version/mode/batch_id/source_revision/units）。"""
    for u in units:
        unknown = [k for k in u if k not in V2_UNIT_TOP_LEVEL_FIELDS]
        if unknown:
            raise D6V2ConversionError(f"单元顶层契约外字段 {unknown!r}——拒绝构造（103038 拒收形态）")
    env = {
        "contract_version": "openkb.s3-s4.v2",
        "mode": mode,
        "batch_id": batch_id,
        "source_revision": source_revision,
        "units": units,
    }
    if notes:
        env["batch_notes"] = notes
    return env
