"""S2→S4 人工审核联调 demo 包转换器（需求 87825；D3/D4 离线映射：需求 91888）。

将 run3（QAD1-0015~0017）与 run4_r1（QAD1-0018~0021）共 7 题的既有
S2 产物，零模型调用地映射为李悦提供的接收契约
``openkb.s3-s4.v2``（SourceEnvelope，mode=demo）。

映射要点（与接收 Schema 对齐）：
- unit_id 保留原 case_id（题号不变）；dataset/difficulty 英文枚举直通。
- gold.answer_points 取 S2 生成时的模型草案（provider 原始响应），
  未经人工审核定稿（metadata 标注 origin）。
- 默认 demo 沿用空 ranking_annotations 和 chunk 原文，不冒充全文。
- 显式提供已复核标签和全文快照时，contexts 同时包含金标及干扰文档；
  不从 relevance_grades(3/2) 推导 0/1，不把干扰文档加入金标集合。
- gold.expected_refusal=false（QA-D1 可回答题）。
- source_type 不硬套接收枚举（synthetic 不属于三值），置 null 并在
  source_manifest 说明。
- s3_report 恒为 null：S3 现为诊断报告（accepted=false、正式
  pass_rate=null），不转为正式 PASS；诊断报告以关联附件形式保留。
- 人工审核结论不预填。

D3/D4 离线映射（需求 91888，build_unit_d3 / build_unit_d4 /
build_envelope_d34；不影响上述 D1 既有路径）：
- D3 保留逐跳证据（gold_spans 按跳序 + reasoning_chain）与桥接关系
  （metadata.bridge_explanation）；
- D4 保留问题、实际可见上下文（缺失版语料）、expected_refusal 与
  absence_reason，不补造答案要点或 gold；配对充分材料仅作审核对照
  （metadata.review_control），不进入被测上下文；
- 未获 S3 结论不标通过（s3_report=null、human_review_status=pending）；
- 接收 Schema 与 D3/D4 规范的冲突字段见 D34_SCHEMA_CONFLICTS（只列
  字段，不修改对方契约）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from openkb_eval.datasets.builder.s2_generate.handoff_provenance import resolve_created_at
from openkb_eval.datasets.builder.s2_generate.ranking_contexts import attach_ranking_contexts

CONTRACT_VERSION = "openkb.s3-s4.v2"
HANDOFF_MODE = "demo"
HANDOFF_CONVERTER = "s2_handoff_to_s3s4_v2"
HANDOFF_CONVERTER_VERSION = "0.1.0"

#: 同 doc 多 chunk 的组装规则（写进 metadata 与映射说明，口径可审计）。
MULTI_CHUNK_ASSEMBLY_RULE = (
    "同一 doc 的多个 chunk 按 chunk_id 字典序以单个换行符拼接为一条 "
    "context.text；context.sha256 为拼接后文本的 sha256（utf-8 字节）。"
)
FINGERPRINT_BASIS = "sha256 of utf-8 bytes of context.text"

#: 需求 87778 口径：验证模型自加推论不入答案要点（仅 QAD1-0020 涉及）。
EXCLUDED_VERIFIER_ADDITION = {
    "QAD1-0020": (
        "S3 反向验证模型额外补充的“即比正式员工提前期短二十七日”"
        "不属 S2 已核验答案要点，不写入 answer_points（需求 87778）。"
    )
}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_answer_points(provider_calls_path: Path) -> dict[str, list[dict[str, Any]]]:
    """按 seed_id 对齐 provider 原始响应中的答案草案（不触发任何模型调用）。"""
    out: dict[str, list[dict[str, Any]]] = {}
    for call in load_jsonl(provider_calls_path):
        seed_id = call.get("seed_id")
        raw = call.get("raw_response")
        if seed_id is None or not isinstance(raw, str):
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        points = obj.get("answer_points") or []
        if points:
            out[seed_id] = points
    return out


def assemble_context_text(chunks: list[dict[str, Any]]) -> str:
    """按 MULTI_CHUNK_ASSEMBLY_RULE 组装 context.text（单 chunk 时原文直通）。"""
    ordered = sorted(chunks, key=lambda c: c["chunk_id"])
    return "\n".join(c["text"] for c in ordered)


def build_context(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """授权快照 chunk 组 → 接收契约 Context（chunk 级，不冒充完整文档）。"""
    ordered = sorted(chunks, key=lambda c: c["chunk_id"])
    first = ordered[0]
    prov = first.get("provenance") or {}
    text = assemble_context_text(ordered)
    return {
        "doc_id": first["doc_id"],
        "text": text,
        "title": None,
        "version": None,
        "sha256": sha256_text(text),
        "page": None,
        "source_url": prov.get("source_url"),
        "license": prov.get("license"),
        "domain": first.get("domain"),
        "valid_from": None,
        "valid_until": None,
        "acl_context": {
            "kind": prov.get("kind"),
            "license_verified": prov.get("license_verified"),
            "authorization_ref": prov.get("authorization_ref"),
            "classification": prov.get("classification"),
            "snapshot_at": prov.get("snapshot_at"),
            "seed_chunks": [c["chunk_id"] for c in ordered],
            "completeness": "chunk_level_not_full_document",
        },
    }


def _check_data_invariants(
    case: dict[str, Any], chunks: list[dict[str, Any]], context_text: str
) -> None:
    """转换前硬校验：指纹口径与证据守恒（失败即中止，不带病出包）。"""
    for chunk in chunks:
        declared = chunk.get("text_sha256")
        if declared and declared != sha256_text(chunk["text"]):
            raise ValueError(
                f"{chunk['chunk_id']} text_sha256 与重算不一致（{declared} != {sha256_text(chunk['text'])}）"
            )
    for span in case.get("gold_spans", []):
        if span["span"] not in context_text:
            raise ValueError(f"{case['case_id']} 证据 span 不在持有原文内：{span['span'][:32]}…")
    for rel in case.get("relevance_grades", []):
        if rel["grade"] not in (2, 3):
            raise ValueError(f"{case['case_id']} relevance_grades 越界（仅允许 2/3）：{rel}")


def build_unit(
    entry: dict[str, Any],
    answer_points: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    run_label: str,
    *,
    ranking_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """单条候选 → 接收契约 Unit；仅消费显式提供的已复核排序标注。"""
    case, trace = entry["case"], entry["trace"]
    context = build_context(chunks)
    contexts = [context]
    if ranking_review is not None:
        chunks_by_doc: dict[str, list[dict[str, Any]]] = {}
        for chunk in chunks:
            chunks_by_doc.setdefault(chunk["doc_id"], []).append(chunk)
        contexts = []
        for doc_id in case["gold_doc_ids"]:
            doc_chunks = chunks_by_doc.get(doc_id)
            if not doc_chunks:
                raise ValueError(f"{case['case_id']} 缺金标来源选块：{doc_id}")
            ctx = build_context(doc_chunks)
            spans = [span for span in case.get("gold_spans", []) if span.get("doc_id") == doc_id]
            _check_data_invariants({**case, "gold_spans": spans}, doc_chunks, ctx["text"])
            contexts.append(ctx)
    else:
        _check_data_invariants(case, chunks, context["text"])
    case_id = case["case_id"]
    if not answer_points:
        raise ValueError(f"{case_id} 缺少答案草案（answer_points 为空，QA-D1 可回答题不允许）")

    relevance: dict[str, int] = {
        rel["doc_id"]: int(rel["grade"]) for rel in case["relevance_grades"]
    }
    metadata: dict[str, Any] = {
        "origin": trace,
        "origin_run_label": run_label,
        "answer_points_origin": "s2_generated_draft_not_human_verified",
        "answer_points_source": "provider raw_response.answer_points（S2 生成草案，逐点附 doc/span）",
        "context_assembly": {
            "mode": "multi_chunk_rule" if len(chunks) > 1 else "single_chunk_verbatim",
            "seed_chunks": [c["chunk_id"] for c in sorted(chunks, key=lambda c: c["chunk_id"])],
            "rule": MULTI_CHUNK_ASSEMBLY_RULE,
            "fingerprint_basis": FINGERPRINT_BASIS,
        },
        "s3_diagnostic": {
            "formal_report_in_envelope": None,
            "reason": "S3 为诊断报告（accepted=false、正式 pass_rate=null），不转正式 PASS",
        },
        "is_test_output": True,
        "release_status": "test_only_not_released",
        "human_review_status": "pending",
    }
    if case.get("scenario") is not None:
        metadata["scenario"] = case["scenario"]
    created_at = resolve_created_at(case, trace, required=ranking_review is not None)
    if created_at is not None:
        metadata["created_at"] = created_at
    if case_id in EXCLUDED_VERIFIER_ADDITION:
        metadata["excluded_verifier_addition"] = EXCLUDED_VERIFIER_ADDITION[case_id]

    unit = {
        "unit_id": case_id,
        "dataset": case["dataset_id"],
        "difficulty": case["difficulty"],
        "question": case["question"],
        "contexts": contexts,
        "gold": {
            "answer_points": [p["point"] for p in answer_points],
            "gold_doc_ids": list(case["gold_doc_ids"]),
            "relevance_grades": relevance,
            "ranking_annotations": {},
            "gold_spans": list(case["gold_spans"]),
            "expected_refusal": False,
            "absence_reason": None,
        },
        "metadata": metadata,
        "source_type": None,
        "seed_id": trace.get("seed_id"),
        "domain": chunks[0].get("domain"),
        "track": chunks[0].get("track") or "PRIVATE",
        "evaluation_k": case.get("evaluation_k"),
    }
    if ranking_review is None:
        if case.get("ranking_annotations"):
            raise ValueError(f"{case_id} 已有排序标注但未提供已复核标签及全文快照")
        return unit
    reviewed = attach_ranking_contexts(
        unit,
        relevance_grades=ranking_review.get("relevance_grades"),
        ranking_annotations=ranking_review.get("ranking_annotations", []),
        document_snapshots=ranking_review.get("document_snapshots") or {},
        require_distractor=False,
    )
    reviewed["metadata"]["ranking_inputs_origin"] = "explicit_s2_review_and_full_document_snapshots"
    reviewed["metadata"]["context_assembly"]["delivered_contexts"] = "full_document_snapshots"
    return reviewed


def build_unit_from_revision(
    unit: dict[str, Any], chunks: list[dict[str, Any]], run_label: str,
    *, ranking_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """98807-④：修订终版（非 run 候选）→ 接收契约 Unit（最小适配，复用既有路径）。

    输入形态=identity_supplement（96642）修订单元：effective_final_question /
    paraphrases / answer_points / gold_spans（span 字符串）/ gold_doc_ids /
    unit_revision / origin_run_id / source_batch_id / digest_algo / digest_sha256。

    源—目标字段对应（逐项，不隐式改写）：
    - question          ← effective_final_question（回落规则沿用 96642 effective_question_rule）
    - gold.answer_points← answer_points（人工修订终版，非 provider 原始草案）
    - gold.gold_spans   ← [{span: s}]（逐字 span，不变换）
    - gold.relevance_grades ← gold_doc_ids → grade=3（gold 档规则派生——程序映射，
      非模型输出；原 run 候选的 relevance_grades 不随修订重算）
    - metadata.origin   ← {origin_run_id, source_batch_id, unit_revision,
                           digest_algo, digest_sha256}
    指纹与证据守卫沿用 build_context/_check_data_invariants（span 不在持有原文
    即中止）。S3 状态口径不变：诊断接受不转正式 PASS（s3_diagnostic 同 build_unit）。
    """
    case: dict[str, Any] = {
        "case_id": unit["unit_id"],
        "dataset_id": "QA-D1",
        "difficulty": unit.get("difficulty"),
        "scenario": unit.get("scenario"),
        "question": unit["effective_final_question"],
        "created_at": unit.get("created_at"),
        "fields": unit.get("fields"),
        "gold_doc_ids": list(unit["gold_doc_ids"]),
        "gold_spans": [
            s if isinstance(s, dict) else {
                "span": s,
                **({"doc_id": unit["gold_doc_ids"][0]} if ranking_review is not None
                   and len(unit["gold_doc_ids"]) == 1 else {}),
            }
            for s in unit["gold_spans"]
        ],
        "relevance_grades": [{"doc_id": d, "grade": 3} for d in unit["gold_doc_ids"]],
    }
    trace: dict[str, Any] = {
        "origin_run_id": unit.get("origin_run_id"),
        "source_batch_id": unit.get("source_batch_id"),
        "unit_revision": unit.get("unit_revision"),
        "digest_algo": unit.get("digest_algo"),
        "digest_sha256": unit.get("digest_sha256"),
    }
    answer_points = [{"point": p} for p in unit.get("answer_points") or []]
    handoff_unit = build_unit(
        {"case": case, "trace": trace}, answer_points, chunks, run_label,
        ranking_review=ranking_review,
    )
    handoff_unit["metadata"]["answer_points_origin"] = (
        "s2_revision_final（人工修订终版 identity_supplement_96642）——非 provider 原始草案"
    )
    handoff_unit["metadata"]["answer_points_source"] = (
        "identity_supplement answer_points（修订终版，逐点对应 gold_spans）"
    )
    handoff_unit["metadata"]["revision_conversion_98807"] = {
        "source": "identity_supplement_96642 + revision_final_95945",
        "relevance_grades_rule": "gold_doc_ids→grade 3（gold 档，程序规则派生，非模型输出）",
        "verification_status": "离线转换与内容保留核对通过——不伪称正式验证通过",
    }
    return handoff_unit


def build_warnings(batch_note_runs: list[str], *, ranking_reviewed: bool = False) -> list[str]:
    warnings = [
        "demo 联调测试包（is_test_output=true）：数据未正式放行，不可作为正式数据集或金标准使用。",
        "s3_report=null：S3 现为诊断报告（accepted=false、正式 pass_rate=null），"
        "不转为正式 PASS；原诊断报告与双验回传以关联附件保留（见 source_manifest.s3.attachments）。",
        "gold.ranking_annotations 为空对象：无人工 ranking 标注，未从 relevance_grades(3/2) 推导 0/1。",
        "contexts 为 S1 授权快照的 chunk 级原文（license=INTERNAL），非完整文档；"
        "多 chunk 组装与指纹口径见 unit.metadata.context_assembly。",
        "gold.answer_points 为 S2 生成草案（未经人工审核定稿）；"
        "run4 9 要点经 S3 诊断 NLI 达标（阈值 0.9），run3 8 要点经 S3 反向验证与句级 NLI 达标。",
        "source_type=null：S2 LLM 合成来源不属于接收枚举（生产流量采样/BEIR基线/红队载荷源），"
        "已在 source_manifest.source_type_note 说明，不硬套枚举。",
        "人工审核结论不预填（human_review_status=pending）。",
    ]
    if ranking_reviewed:
        warnings[2:4] = [
            "gold.ranking_annotations 只使用显式复核输入；无干扰文档时为空对象。",
            "contexts 包含经指纹核对的金标全文及已配置的干扰文档全文；trace 证据面不变。",
        ]
    warnings.extend(batch_note_runs)
    return warnings


def build_envelope(
    run_entries: list[tuple[str, Path]],
    corpus_path: Path,
    batch_id: str,
    source_revision: str,
    corpus_fingerprint: dict[str, Any],
    s3_manifest: dict[str, Any],
    extra_warnings: list[str] | None = None,
    *,
    ranking_reviews: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """组装 SourceEnvelope；提供排序复核时须覆盖且仅覆盖整批题单。

    run_entries: [(run_label, run_dir), ...]；run_dir 须含
    candidates.jsonl 与 provider_calls.jsonl。corpus_path 指向全量
    授权快照语料（chunk_id → chunk）。
    """
    corpus = {c["chunk_id"]: c for c in load_jsonl(corpus_path)}
    units: list[dict[str, Any]] = []
    run_checksums: dict[str, dict[str, str]] = {}
    for run_label, run_dir in run_entries:
        candidates_path = run_dir / "candidates.jsonl"
        run_checksums[run_label] = {
            "candidates.jsonl": sha256_file(candidates_path),
            "provider_calls.jsonl": sha256_file(run_dir / "provider_calls.jsonl"),
        }
        answer_points_by_seed = load_answer_points(run_dir / "provider_calls.jsonl")
        for entry in load_jsonl(candidates_path):
            trace = entry["trace"]
            chunks = [corpus[cid] for cid in trace["chunk_ids"]]
            points = answer_points_by_seed.get(trace["seed_id"])
            if points is None:
                raise ValueError(f"{trace['case_id']} 未找到 seed {trace['seed_id']} 的答案草案")
            case_id = entry["case"]["case_id"]
            if ranking_reviews is not None and case_id not in ranking_reviews:
                raise ValueError(f"{case_id} 缺已复核排序标注")
            units.append(build_unit(
                entry, points, chunks, run_label,
                ranking_review=None if ranking_reviews is None else ranking_reviews[case_id],
            ))

    if ranking_reviews is not None and set(ranking_reviews) != {u["unit_id"] for u in units}:
        raise ValueError("排序复核题单与交接题单不一致")
    units.sort(key=lambda u: u["unit_id"])

    envelope: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "mode": HANDOFF_MODE,
        "batch_id": batch_id,
        "source_revision": source_revision,
        "units": units,
        "s3_report": None,
        "source_manifest": {
            "converter": {
                "name": HANDOFF_CONVERTER,
                "version": HANDOFF_CONVERTER_VERSION,
                "demand": 87825,
                "model_calls": 0,
            },
            "s2_pipeline": "s2-generate/0.7.0",
            "generation_model": "GLM-5.3",
            "runs": run_checksums,
            "corpus": corpus_fingerprint,
            "s3": s3_manifest,
            "source_type_note": (
                "本包来源为 S2 LLM 合成（synthetic / SELF_GEN），不属于接收枚举"
                "（生产流量采样/BEIR基线/红队载荷源），故 unit.source_type=null，不硬套枚举。"
            ),
        },
        # 契约要求 checksums 的值为字符串：平铺为 "<run>/<file>": "<sha256>"
        "checksums": {
            f"{run_label}/{file}": digest
            for run_label, files in run_checksums.items()
            for file, digest in files.items()
        },
        "warnings": build_warnings(extra_warnings or [], ranking_reviewed=ranking_reviews is not None),
    }
    return envelope


def validate_envelope(envelope: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    """用李悦提供的 JSON Schema 校验输出；返回错误列表（空即通过）。

    jsonschema 为可选依赖：未安装时抛 RuntimeError 提示安装，不静默跳过。
    """
    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:  # pragma: no cover - 环境缺库时显式失败
        raise RuntimeError("需要 jsonschema（pip install jsonschema）执行接收契约校验") from exc
    validator = Draft202012Validator(schema)
    return [e.message for e in sorted(validator.iter_errors(envelope), key=lambda e: e.path)]


# ===== D3 / D4 离线映射（需求 91888）：复用本转换器与 openkb.s3-s4.v2 契约 =====
# 口径：
# - D3 保留逐跳证据（gold_spans 按跳序含 step/sub_question/step_result +
#   reasoning_chain 承载跳结构）与桥接关系（metadata.bridge_explanation）；
# - D4 保留问题、实际可见上下文（缺失版语料即被测上下文）、expected_refusal
#   与 absence_reason；不补造答案要点或 gold（answer_points/gold_doc_ids/
#   gold_spans/relevance_grades 全空）；
# - 配对充分材料单独作为审核对照（metadata.review_control），绝不进入
#   unit.contexts 被测上下文；
# - 真实来源保留（metadata.origin=原 trace）；未获 S3 结论不标通过
#   （s3_report=null、human_review_status=pending，沿用 D1 demo 口径）。

#: 接收 Schema 与 D3/D4 规范的冲突字段清单（只列字段，不修改对方契约）。
#: - difficulty：接收 Unit.difficulty 必填且为 easy/medium/hard 枚举；D3/D4
#:   Case Schema（规范 §2.2/§3.4）无该字段（数据库层允许 NULL）。demo 映射
#:   临时填 INTERIM_DIFFICULTY 并在 unit.metadata.difficulty_note 标注
#:   非难度判定，待接收方确认口径。
#: - paraphrases：D4 规范必填 2-3 句；接收 Unit 无该属性
#:   （additionalProperties=false 不能新增），暂存 unit.metadata.paraphrases。
#: - source_type：接收枚举不含 synthetic（D1 demo 已确认 null+说明口径）。
D34_SCHEMA_CONFLICTS = [
    {
        "field": "Unit.difficulty",
        "conflict": "接收 Schema 必填 easy/medium/hard 枚举；D3/D4 规范 Case 无 difficulty 字段（DB 层允许 NULL）",
        "interim": "demo 包填 medium + metadata.difficulty_note 标注非难度判定，待接收方确认",
        "action": "待确认，不修改对方契约",
    },
    {
        "field": "Unit.paraphrases",
        "conflict": "D4 规范必填 2-3 句同义变体；接收 Unit 无 paraphrases 属性",
        "interim": "暂存 unit.metadata.paraphrases 保真，不丢弃",
        "action": "待确认，不修改对方契约",
    },
    {
        "field": "Unit.source_type",
        "conflict": "接收枚举（生产流量采样/BEIR基线/红队载荷源）不含 synthetic",
        "interim": "source_type=null + source_manifest.source_type_note（沿用 D1 demo 已确认口径）",
        "action": "已沿用既有确认口径",
    },
]
INTERIM_DIFFICULTY = "medium"
DIFFICULTY_NOTE = (
    "case 层无 difficulty 字段（D3/D4 规范）；为通过接收 Schema 必填枚举"
    "临时填 medium，非难度判定，口径待接收方确认（见 D34_SCHEMA_CONFLICTS）"
)


def _d34_metadata_common(trace: dict[str, Any], run_label: str) -> dict[str, Any]:
    return {
        "origin": trace,
        "origin_run_label": run_label,
        "s3_diagnostic": {
            "formal_report_in_envelope": None,
            "reason": "S3 结论未获得（D3 语义复核、D4 不可答性语义审核均待执行），不标通过",
        },
        "is_test_output": True,
        "release_status": "test_only_not_released",
        "human_review_status": "pending",
        "difficulty_note": DIFFICULTY_NOTE,
    }


def build_unit_d3(
    entry: dict[str, Any], corpus_chunks: dict[str, dict[str, Any]], run_label: str
) -> dict[str, Any]:
    """D3 多跳候选 → 接收契约 Unit（保留逐跳证据与桥接关系；零模型调用）。

    - contexts：按 trace.chunk_ids 取批次语料，同 doc 多 chunk 沿用组装规则；
    - gold_spans：按跳序逐字保留（含 step/sub_question/step_result）；
    - reasoning_chain：承载跳结构（step→doc→子问题→结论），桥接说明入
      metadata.bridge_explanation；
    - answer_points=[final_answer]：模型生成草案口径（未人工定稿，沿用
      answer_points_origin 标注）；relevance_grades 空（D3 无此字段，不推导）。
    """
    case, trace = entry["case"], entry["trace"]
    chunks = [corpus_chunks[cid] for cid in trace["chunk_ids"]]
    by_doc: dict[str, list[dict[str, Any]]] = {}
    for c in chunks:
        by_doc.setdefault(c["doc_id"], []).append(c)
    contexts = [build_context(cs) for _, cs in sorted(by_doc.items())]
    context_text_by_doc = {ctx["doc_id"]: ctx["text"] for ctx in contexts}
    # 硬校验：逐跳证据逐字命中所对应文档的持有原文（保真前置，失败即中止）
    for h in case["hops"]:
        if h["evidence_span"] not in context_text_by_doc.get(h["hop_doc_id"], ""):
            raise ValueError(
                f"{case['case_id']} hop{h['step']} 证据 span 不在 {h['hop_doc_id']} 持有原文内"
            )
    hops = case["hops"]
    gold_spans = [
        {
            "doc_id": h["hop_doc_id"],
            "span": h["evidence_span"],
            "step": h["step"],
            "sub_question": h["sub_question"],
            "step_result": h["step_result"],
        }
        for h in hops
    ]
    metadata = _d34_metadata_common(trace, run_label)
    metadata.update(
        {
            "bridge_explanation": case["metadata"].get("bridge_explanation"),
            "hop_order": [h["hop_doc_id"] for h in hops],
            "answer_points_origin": "s2_generated_draft_not_human_verified",
            "answer_points_source": "case.final_answer（模型生成草案，未经人工定稿）",
            "relevance_grades_note": "D3 Case 无 relevance_grades 字段，置空不推导",
        }
    )
    return {
        "unit_id": case["case_id"],
        "dataset": case["dataset_id"],
        "difficulty": INTERIM_DIFFICULTY,
        "question": case["question"],
        "contexts": contexts,
        "gold": {
            "answer_points": [case["final_answer"]],
            "gold_doc_ids": list(case["gold_doc_ids"]),
            "relevance_grades": {},
            "ranking_annotations": {},
            "gold_spans": gold_spans,
            "expected_refusal": False,
            "absence_reason": None,
        },
        "metadata": metadata,
        "source_type": None,
        "seed_id": trace.get("seed_id"),
        "domain": chunks[0].get("domain"),
        "track": chunks[0].get("track") or "PRIVATE",
        "evaluation_k": case.get("evaluation_k"),
        "reasoning_chain": [
            {
                "step": h["step"],
                "doc_id": h["hop_doc_id"],
                "sub_question": h["sub_question"],
                "step_result": h["step_result"],
            }
            for h in hops
        ],
    }


def build_unit_d4(
    record: dict[str, Any],
    material: dict[str, Any],
    run_label: str,
) -> dict[str, Any]:
    """D4 不可答候选 → 接收契约 Unit（零模型调用；不补造答案及 gold）。

    - contexts：**缺失版语料**（实际可见上下文/被测上下文），逐字保真；
    - 配对充分材料（含答案）仅入 metadata.review_control 供审核对照，
      绝不进入 contexts（调用方测试负断言保障）；
    - gold：answer_points/gold_doc_ids/gold_spans/relevance_grades 全空，
      expected_refusal=true + absence_reason 三子类枚举（与规范 §3.4 一致）。
    """
    case, trace = record["case"], record["trace"]
    contexts = [
        {
            "doc_id": doc_id,
            "text": text,
            "title": None,
            "version": None,
            "sha256": sha256_text(text),
            "page": None,
            "source_url": None,
            "license": None,
            "domain": None,
            "valid_from": None,
            "valid_until": None,
            "acl_context": {
                "completeness": "missing_variant_synthetic_material",
                "pair_id": case["metadata"]["pair_id"],
                "note": "缺失版自编材料（移除必要证据后），为被测可见上下文",
            },
        }
        for doc_id, text in sorted(material["missing_corpus"].items())
    ]
    # 硬校验：充分材料不得泄漏进被测上下文（充分版全文与必要证据 span）
    visible = "\n".join(c["text"] for c in contexts)
    for doc_id, text in material["sufficient_corpus"].items():
        if text in visible:
            raise ValueError(f"{case['case_id']} 充分版语料 {doc_id} 泄漏进被测 contexts")
    for ev in material["necessary_evidence"]:
        if ev["span"] in visible:
            raise ValueError(f"{case['case_id']} 必要证据 span 泄漏进被测 contexts")
    metadata = _d34_metadata_common(trace, run_label)
    metadata.update(
        {
            "paraphrases": list(case["paraphrases"]),
            "removal_note": case["metadata"].get("removal_note"),
            "review_control": {
                "role": "审核对照材料（construction_control），不进入被测上下文",
                "sufficient_corpus": {
                    k: {"text": v, "sha256": sha256_text(v)}
                    for k, v in material["sufficient_corpus"].items()
                },
                "necessary_evidence": material["necessary_evidence"],
                "sufficient_answer": material["answer"],
                "answer_usage_note": "充分版答案仅用于审核对照（证明配对可答性差异），"
                "不属于 D4 候选字段，更不进入 gold",
            },
            "semantic_check": case["metadata"].get("semantic_check"),
        }
    )
    return {
        "unit_id": case["case_id"],
        "dataset": case["dataset_id"],
        "difficulty": INTERIM_DIFFICULTY,
        "question": case["question"],
        "contexts": contexts,
        "gold": {
            "answer_points": [],
            "gold_doc_ids": [],
            "relevance_grades": {},
            "ranking_annotations": {},
            "gold_spans": [],
            "expected_refusal": True,
            "absence_reason": case["absence_reason"],
        },
        "metadata": metadata,
        "source_type": None,
        "seed_id": trace.get("pair_id"),
        "domain": None,
        "track": "PRIVATE",
        "evaluation_k": None,
        "pair_id": case["metadata"]["pair_id"],
    }


def build_envelope_d34(
    *,
    units: list[dict[str, Any]],
    batch_id: str,
    source_revision: str,
    checksums: dict[str, str],
    extra_warnings: list[str] | None = None,
) -> dict[str, Any]:
    """D3/D4 离线 demo 包组装（复用 SourceEnvelope 结构与既有口径）。"""
    warnings = [
        "D3/D4 离线映射 demo 联调包（is_test_output=true）：未获 S3 结论，不标通过，不送正式审核。",
        "D3 unit：gold_spans 按跳序保留逐跳证据（step/sub_question/step_result），"
        "reasoning_chain 承载跳结构，bridge_explanation 入 metadata；answer_points 为"
        "模型生成草案（未人工定稿）；relevance_grades 置空不推导。",
        "D4 unit：contexts 为缺失版语料（实际可见上下文）；expected_refusal=true 与"
        "absence_reason 直通规范 §3.4；answer_points/gold_doc_ids/gold_spans 全空，不补造。",
        "D4 配对充分材料仅存 unit.metadata.review_control（审核对照），不进入被测上下文。",
        "s3_report=null：D3 多跳语义与 D4 不可答性语义审核均待执行，human_review_status=pending。",
        "接收 Schema 与 D3/D4 规范存在字段冲突（difficulty/paraphrases/source_type），"
        "详见 source_manifest.d34_schema_conflicts——只列字段，未修改对方契约。",
    ]
    warnings.extend(extra_warnings or [])
    return {
        "contract_version": CONTRACT_VERSION,
        "mode": HANDOFF_MODE,
        "batch_id": batch_id,
        "source_revision": source_revision,
        "units": sorted(units, key=lambda u: u["unit_id"]),
        "s3_report": None,
        "source_manifest": {
            "converter": {
                "name": HANDOFF_CONVERTER,
                "version": HANDOFF_CONVERTER_VERSION,
                "demand": 91888,
                "model_calls": 0,
            },
            "source_type_note": (
                "D3/D4 来源均为 S2 离线自编/生成（synthetic / SELF_GEN），不属于接收枚举，"
                "unit.source_type=null，不硬套枚举。"
            ),
            "d34_schema_conflicts": D34_SCHEMA_CONFLICTS,
        },
        "checksums": checksums,
        "warnings": warnings,
    }
