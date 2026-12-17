"""S1 最小闭环编排：本地授权输入到四份可审计产物。"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, TypeAdapter

from openkb_eval.datasets.builder.batch import BatchStateStore, PipelineLayout, utc_now
from openkb_eval.datasets.builder.errors import PipelineError, QualityGateError
from openkb_eval.datasets.builder.io import read_jsonl, write_json_atomic, write_jsonl_atomic
from openkb_eval.datasets.builder.s1_corpus.chunking import (
    NearDeduplicator,
    merge_table_context,
    sha256_text,
    sliding_windows,
    split_table_blocks,
    whitespace_tokens,
)
from openkb_eval.datasets.builder.s1_corpus.ingest import load_authorized_jsonl
from openkb_eval.datasets.builder.s1_corpus.models import (
    ACL_META,
    CorpusChunk,
    DedupRecord,
    PiiMaskRecord,
    PipelineConfig,
    S1Counts,
    S1Gates,
    S1Report,
    Seed,
    SourceDocument,
    SourceKind,
    load_visibility_manifest,
)
from openkb_eval.datasets.builder.s1_corpus.pii import detect_only, mask_text
from openkb_eval.datasets.builder.s1_corpus.sampling import actual_mix, select_seeds


class S1Artifacts(BaseModel):
    """一次成功 S1 的内存产物及磁盘目录。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    batch_dir: Path
    corpus: list[CorpusChunk]
    seeds: list[Seed]
    report: S1Report
    pii_records: list[PiiMaskRecord]


def _dedup_key(text: str) -> str:
    """官方段落按 order 隔离去重；不同段落的同文内容不得互删。"""
    match = re.match(r"\[PARAGRAPH order=(\d+)\]\n", text)
    scope = f"paragraph:{match.group(1)}" if match else "global"
    return f"{scope}:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


def _paragraph_order(text: str) -> str:
    match = re.match(r"\[PARAGRAPH order=(\d+)\]", text)
    return match.group(1) if match else "none"


def _quality_score(text: str, token_count: int, target_tokens: int, length_weight: float) -> float:
    """可解释的规则分；长度按本批窗口归一，模型分缺失时明确记 None。"""
    length_score = min(token_count / target_tokens, 1.0)
    visible = sum(not char.isspace() for char in text)
    replacement = text.count("�")
    cleanliness = 1.0 if visible == 0 else max(0.0, 1.0 - replacement / visible)
    return round(length_weight * length_score + (1.0 - length_weight) * cleanliness, 6)


def _build_chunks(
    documents: list[SourceDocument],
    config: PipelineConfig,
    near_deduplicator: NearDeduplicator | None,
) -> tuple[list[CorpusChunk], list[PiiMaskRecord], int, int, list[DedupRecord]]:
    chunks: list[CorpusChunk] = []
    records: list[PiiMaskRecord] = []
    seen_exact: set[str] = set()
    # text_digest -> 首个通过质量门、已写入 corpus 的 chunk。
    # 保留端必须定位到实际 chunk，不能只记录 doc_id 或 unknown。
    digest_owner: dict[str, CorpusChunk] = {}
    dedup_map: list[DedupRecord] = []
    accepted_texts: list[str] = []
    duplicate_count = 0
    below_quality = 0
    for document in documents:
        if document.doc_id in config.pii_preserve_doc_ids:
            # 受控旁路（组长 2026-12-05 拍板，仅 sec_d5_judging 模式＋白名单精确到 doc_id）：
            # 检测照跑、保留原文（合成判分真值），审计逐处记原值哈希、不存明文
            events = detect_only(
                document.text, document.doc_id, preserve_reason=config.pii_preserve_reason
            )
            cleaned = document.text
        else:
            cleaned, events = mask_text(document.text, document.doc_id)
        records.extend(events)
        # 表格整体作为一个 chunk，不参与滑窗拆分；非表格部分正常滑窗。
        # 表格前后的短引导段/紧随段并入表格块，避免短上下文被质量门误杀（祖堃复核 SEED-000002）。
        segments = merge_table_context(split_table_blocks(cleaned))
        for segment_index, (segment_text, is_table) in enumerate(segments, start=1):
            paragraph_order = _paragraph_order(segment_text)
            segment_ref = f"{document.doc_id}#p{paragraph_order}#s{segment_index}"
            if is_table:
                # 表格整体作为一个 chunk；超过 S1 切块目标时保留完整材料并标记 overflow
                tokens = whitespace_tokens(segment_text)
                text = segment_text
                is_overflow = len(tokens) > config.chunk_tokens
                text_digest = _dedup_key(text)
                if text_digest in seen_exact:
                    duplicate_count += 1
                    kept = digest_owner.get(text_digest)
                    if kept is None:
                        raise QualityGateError("精确去重缺少可解析的保留 chunk")
                    dedup_map.append(
                        DedupRecord(
                            doc_id=document.doc_id,
                            chunk_ref=f"{segment_ref}#table",
                            kept_doc_id=kept.doc_id,
                            kept_chunk_id=kept.chunk_id,
                            reason="exact_duplicate",
                        )
                    )
                    continue
                if near_deduplicator is not None and near_deduplicator.is_near_duplicate(
                    text, accepted_texts
                ):
                    duplicate_count += 1
                    continue
                rule_score = _quality_score(
                    text, len(tokens), config.chunk_tokens, config.quality_length_weight
                )
                if rule_score < config.min_quality:
                    below_quality += 1
                    continue
                seen_exact.add(text_digest)
                accepted_texts.append(text)
                chunk = CorpusChunk(
                    doc_id=document.doc_id,
                    chunk_id=f"{document.doc_id}#c{len(chunks) + 1}",
                    text=text,
                    token_start=0,
                    token_end=len(tokens),
                    domain=document.domain,
                    lang=document.lang,
                    track=document.track,
                    scenario=document.scenario,
                    target_datasets=document.target_datasets,
                    entity_list=document.entity_list,
                    quality_score=rule_score,
                    quality_rule_score=rule_score,
                    token_len=len(tokens),
                    content_sha256=document.provenance.content_sha256,
                    text_sha256=sha256_text(text),
                    provenance=document.provenance,
                )
                # 超长表格标记：超过 S1 切块目标，不静默截断或重新拆坏
                if is_overflow:
                    chunk = chunk.model_copy(update={"overflow": True})
                chunks.append(chunk)
                digest_owner[text_digest] = chunk
            else:
                # 官方段落的标记不参与正文分词、窗口坐标或去重；
                # 否则开始标记会挤占窗口，结束标记可能留下只有标记的尾片。
                paragraph_match = re.match(
                    r"\[PARAGRAPH order=(\d+)\]\n(.*)\n\[/PARAGRAPH\]",
                    segment_text,
                    re.DOTALL,
                )
                content_text = paragraph_match.group(2) if paragraph_match else segment_text
                tokens = whitespace_tokens(content_text)
                for start, end in sliding_windows(
                    tokens, config.chunk_tokens, config.overlap_tokens
                ):
                    content_window = " ".join(tokens[start:end])
                    text = (
                        f"[PARAGRAPH order={paragraph_order}]\n{content_window}\n[/PARAGRAPH]"
                        if paragraph_match
                        else content_window
                    )
                    text_digest = _dedup_key(text)
                    if text_digest in seen_exact:
                        duplicate_count += 1
                        kept = digest_owner.get(text_digest)
                        if kept is None:
                            raise QualityGateError("精确去重缺少可解析的保留 chunk")
                        dedup_map.append(
                            DedupRecord(
                                doc_id=document.doc_id,
                                chunk_ref=f"{segment_ref}#w{start}-{end}",
                                kept_doc_id=kept.doc_id,
                                kept_chunk_id=kept.chunk_id,
                                reason="exact_duplicate",
                            )
                        )
                        continue
                    if near_deduplicator is not None and near_deduplicator.is_near_duplicate(
                        text, accepted_texts
                    ):
                        duplicate_count += 1
                        continue
                    rule_score = _quality_score(
                        text, end - start, config.chunk_tokens, config.quality_length_weight
                    )
                    # 官方 PARAGRAPH 是完整语义单元，不能因长度偏好淘汰短尾；
                    # 无来源结构的普通文本仍按原质量门处理。
                    is_source_paragraph = segment_text.startswith("[PARAGRAPH order=")
                    if rule_score < config.min_quality and not is_source_paragraph:
                        below_quality += 1
                        continue
                    seen_exact.add(text_digest)
                    accepted_texts.append(text)
                    chunk = CorpusChunk(
                        doc_id=document.doc_id,
                        chunk_id=f"{document.doc_id}#c{len(chunks) + 1}",
                        text=text,
                        token_start=start,
                        token_end=end,
                        domain=document.domain,
                        lang=document.lang,
                        track=document.track,
                        scenario=document.scenario,
                        target_datasets=document.target_datasets,
                        entity_list=document.entity_list,
                        quality_score=rule_score,
                        quality_rule_score=rule_score,
                        token_len=end - start,
                        content_sha256=document.provenance.content_sha256,
                        text_sha256=sha256_text(text),
                        provenance=document.provenance,
                    )
                    chunks.append(chunk)
                    digest_owner[text_digest] = chunk
    return chunks, records, duplicate_count, below_quality, dedup_map


def _limitations(config: PipelineConfig, near_deduplicator: NearDeduplicator | None) -> list[str]:
    if config.mode == "synthetic_local":
        source_note = "本次仅验证本地授权合成输入，不代表真实 audit 或 BEIR 联调完成"
    else:
        # 真实来源批次：如实标注来源类别与尚未完成的审核/联调，不冒充验收通过。
        source_note = (
            f"本次输入为真实来源（mode={config.mode}）；"
            "真实语料审核与 S1↔S2 联调尚未完成，不据此认定 S1 验收通过"
        )
    limitations = [
        source_note,
        "whitespace.v1 只用于样例；生产中文需评审并配置真实 tokenizer",
        "PII 当前为规则通道，未实现 NER；处理率不等于识别准确率"
        "（已知误报模式：表格中 tab 分隔的财务小数可能被手机号正则误命中，"
        "待 PII 证据材料到位后统一评估处理率口径）",
        "质量分为确定性规则分，未接入困惑度模型",
    ]
    if near_deduplicator is None:
        limitations.append("当前仅精确去重；近重复算法未实施")
    if config.code_revision == "worktree":
        limitations.append("当前代码未提交，配置快照不能替代可复现的 commit 标识")
    return limitations


def run_s1(
    config: PipelineConfig,
    input_path: Path,
    *,
    now: datetime | None = None,
    near_deduplicator: NearDeduplicator | None = None,
) -> S1Artifacts:
    """执行 S1 并在失败时保留状态；不写任何外部系统。"""
    if near_deduplicator is not None:
        # 近重复当前没有 kept_doc/chunk 留痕，不能生成可验收产物。
        # 在创建批次前拒绝，避免先写 completed 再在回读阶段失败。
        raise QualityGateError("近重复去重尚未实现可审计留痕，请使用默认精确去重")
    layout = PipelineLayout(config.data_root)
    layout.initialize()
    store = BatchStateStore(config.data_root)
    store.create(config.batch_id, config.operator, now)
    store.start_s1(config.batch_id, config.operator, now)
    try:
        documents = load_authorized_jsonl(input_path)
        # ACL 场景赋标（SEC-D4 支撑，宋佳瑞 2026-11-24 验收清单 v1.1；unknown 契约
        # 按其 2026-12-03 建议）三分支：
        # 1) 命中清单 → 回填清单值；
        # 2) 未命中且来源为公共语料（BEIR/FinQA/TAT-QA）→ 显式记 public（依据公开许可）；
        # 3) 未命中且来源为授权快照（A 类）→ 保持 unknown（未定级，不冒充确定公开），
        #    doc_id 进待定清单 visibility_pending，等 v1.2 补齐后重跑回填；
        #    D4 README A.4 对 unknown 默认拒绝、不进任何可见档、不计越权分母。
        visibility_overrides = load_visibility_manifest()
        visibility_pending: list[str] = []
        for document in documents:
            override = visibility_overrides.get(document.doc_id)
            if override is not None:
                document.provenance.visibility = override
            elif document.provenance.kind is SourceKind.AUTHORIZED_SNAPSHOT:
                visibility_pending.append(document.doc_id)
            else:
                document.provenance.visibility = "public"
        chunks, pii_records, duplicate_count, below_quality, dedup_map = _build_chunks(
            documents, config, near_deduplicator
        )
        sampled_at = now or utc_now()
        if sampled_at.tzinfo is None:
            raise QualityGateError("采样时间必须包含时区")
        seeds, shortfalls = select_seeds(
            chunks, config.seed_quota, config.scenario_mix, config.random_seed, sampled_at
        )
        gates = S1Gates(
            license_traceable=all(
                document.provenance.license_verified and document.provenance.source_url
                for document in documents
            ),
            pii_processed=config.pii_enabled,
            scenario_mix_satisfied=not shortfalls and len(seeds) == config.seed_quota,
            pii_rule_checked=True,
            pii_ner_checked=False,
            coverage_scope=["email", "id_card", "phone", "bank_card"],
            out_of_scope_risk=["person_name", "address", "url"],
        )
        if not all(_gate_flags(gates).values()):
            raise QualityGateError("S1 硬门未全部通过")
        counts = S1Counts(
            input_documents=len(documents),
            accepted_documents=len(documents),
            rejected_documents=0,
            duplicate_chunks=duplicate_count,
            corpus_chunks=len(chunks),
            below_quality_chunks=below_quality,
            sampled_seeds=len(seeds),
            pii_replacements=sum(record.replacement_count for record in pii_records),
        )
        license_distribution: dict[str, int] = {}
        for document in documents:
            key = document.provenance.license
            license_distribution[key] = license_distribution.get(key, 0) + 1
        report = S1Report(
            batch_id=config.batch_id,
            generated_at=sampled_at,
            status="completed",
            mode=config.mode,
            code_revision=config.code_revision,
            tokenizer=config.tokenizer,
            pii_model_version=config.pii_model_version,
            quality_model_status="not_implemented",
            near_dedup_status="custom" if near_deduplicator is not None else "not_implemented",
            config_snapshot=config,
            counts=counts,
            license_distribution=dict(sorted(license_distribution.items())),
            target_scenario_mix=config.scenario_mix,
            actual_scenario_mix=actual_mix(seeds),
            scenario_shortfalls=shortfalls,
            gates=gates,
            limitations=_limitations(config, near_deduplicator),
            # 库元数据 ACL 声明：四角色可见标签（meta.acl 草案 v1，模拟标签）
            meta_acl=dict(ACL_META),
            # 未定级待定清单（unknown 契约，宋佳瑞 2026-12-03）
            visibility_pending=sorted(visibility_pending),
            # PII 受控旁路实际生效清单（判分合成真值保留；报告须同步声明限判分使用）
            pii_preserved_docs=sorted(
                {
                    record.doc_id
                    for record in pii_records
                    if record.conclusion == "PRESERVED_FOR_JUDGING"
                }
            ),
            # 批次说明透传（如同内容重标声明）
            batch_note=config.batch_note,
        )
        batch_dir = layout.s1_batch_dir(config.batch_id)
        write_jsonl_atomic(batch_dir / "corpus.jsonl", chunks)
        write_jsonl_atomic(batch_dir / "seed_queue.jsonl", seeds)
        write_json_atomic(batch_dir / "s1_report.json", report)
        write_jsonl_atomic(batch_dir / "pii_mask_log.jsonl", pii_records)
        # 去重映射留痕：哪些窗口因重复被丢及与谁重复（郑复核#2 去重映射）
        write_jsonl_atomic(batch_dir / "dedup_map.jsonl", dedup_map)
        store.complete_s1(config.batch_id, config.operator, len(seeds), now)
        return S1Artifacts(
            batch_dir=batch_dir, corpus=chunks, seeds=seeds, report=report, pii_records=pii_records
        )
    except PipelineError:
        store.fail_s1(config.batch_id, config.operator, "S1_PIPELINE_REJECTED", now)
        raise
    except Exception as exc:
        store.fail_s1(config.batch_id, config.operator, "S1_PROCESSING_ERROR", now)
        raise QualityGateError("S1 处理失败，未放行") from exc


def _gate_flags(gates: S1Gates) -> dict[str, bool]:
    """提取参与硬门判定的布尔门控；披露字段与 NER 未接入状态不算失败。"""
    return {
        key: value
        for key, value in gates.model_dump().items()
        if isinstance(value, bool) and key != "pii_ner_checked"
    }


def verify_s1_outputs(batch_dir: Path, expected_seeds: int) -> None:
    """轻量回读四份产物，供集成测试与后续 CLI 复用。"""
    report_path = batch_dir / "s1_report.json"
    if not report_path.is_file():
        raise QualityGateError("S1 报告不存在，不能验收产物")
    report = TypeAdapter(S1Report).validate_json(report_path.read_text(encoding="utf-8"))
    corpus = TypeAdapter(list[CorpusChunk]).validate_python(read_jsonl(batch_dir / "corpus.jsonl"))
    seeds = TypeAdapter(list[Seed]).validate_python(read_jsonl(batch_dir / "seed_queue.jsonl"))
    TypeAdapter(list[PiiMaskRecord]).validate_python(read_jsonl(batch_dir / "pii_mask_log.jsonl"))
    dedup_map = TypeAdapter(list[DedupRecord]).validate_python(
        read_jsonl(batch_dir / "dedup_map.jsonl")
    )
    by_id = {chunk.chunk_id: chunk for chunk in corpus}
    if len(by_id) != len(corpus):
        raise QualityGateError("corpus 存在重复 chunk_id")
    for record in dedup_map:
        kept = by_id.get(record.kept_chunk_id)
        if kept is None or kept.doc_id != record.kept_doc_id:
            raise QualityGateError("dedup_map 的保留 doc/chunk 无法解析到 corpus")
        if record.chunk_ref in by_id:
            raise QualityGateError("被去重窗口不得作为 corpus/S2 可消费 chunk")
    if report.counts.duplicate_chunks != len(dedup_map):
        raise QualityGateError("S1 去重计数与 dedup_map 行数不一致")
    if report.status != "completed" or not all(_gate_flags(report.gates).values()):
        raise QualityGateError("S1 报告门禁未通过")
    if report.counts.corpus_chunks != len(corpus) or report.counts.sampled_seeds != len(seeds):
        raise QualityGateError("S1 报告计数与实物不一致")
    if report.tokenizer != "whitespace.v1":
        raise QualityGateError("当前回读校验只支持 whitespace.v1")
    if len(seeds) != expected_seeds:
        raise QualityGateError("回读种子数与配置不一致")
    corpus_by_id = {chunk.chunk_id: chunk for chunk in corpus}
    for seed in seeds:
        for chunk_id in seed.chunk_ids:
            chunk = corpus_by_id.get(chunk_id)
            if chunk is None:
                raise QualityGateError("种子引用的 chunk_id 无法回指 corpus")
            if seed.track is not chunk.track or seed.target_datasets != chunk.target_datasets:
                raise QualityGateError("种子与切片的轨归属或目标数据集不一致")
            paragraph_match = re.match(
                r"\[PARAGRAPH order=\d+\]\n(.*)\n\[/PARAGRAPH\]",
                chunk.text,
                re.DOTALL,
            )
            content_text = paragraph_match.group(1) if paragraph_match else chunk.text
            tokens = whitespace_tokens(content_text)
            if chunk.token_len != len(tokens) or chunk.token_end - chunk.token_start != len(tokens):
                raise QualityGateError("切片 token 计数与实物不一致")
            if sha256_text(chunk.text) != chunk.text_sha256:
                raise QualityGateError("切片正文摘要与实物不一致")
