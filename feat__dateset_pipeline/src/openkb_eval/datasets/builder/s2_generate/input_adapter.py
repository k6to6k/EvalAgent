"""S1 → S2 固定输入接口：seed_queue.jsonl 逐行读取 + corpus.jsonl 精确关联。

读取约定（需求 83858【一】）：
1. 逐行读取 seed_queue.jsonl，以 seed_id 标识任务并检查批内唯一；
2. 仅通过 chunk_ids 在 corpus.jsonl 内精确匹配关联，取得正文、doc_id、domain、
   track、scenario 及实际 provenance 字段；禁止通过拆分 chunk_id 猜测 doc_id；
3. 支持多 chunk 并保留输入顺序；多 chunk 不自动判为多跳，也不把全部输入文档
   自动写入 gold（gold 选择是生成阶段职责，本模块只提供证据池）；
4. 检查 JSON 格式、重复 ID、缺失引用、空正文、目标数据集与轨归属等；
   溯源信息原样保留，缺失或矛盾不得补造；
5. “不适用本次 QA-D1 的合法种子”（如 target 仅含 QA-D2）记为跳过，不算数据错误；
6. 无 quotas.yaml 也可联调：显式提供 dataset_id 与 max_seeds；quota_configured
   标记正式配额检查是否已配置；max_seeds 是输入规模上限，不是候选产出配额；
7. scenario 未知值显式报错（SCENARIO_UNKNOWN），不静默兜底；未确认映射集中
   见 s1_contract.PENDING_SCENARIO_LABELS。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from openkb_eval.datasets.builder.s2_generate.check_report import (
    BatchCheckSummary,
    SeedCheckRecord,
)
from openkb_eval.datasets.builder.s2_generate.s1_contract import (
    KNOWN_S1_SCENARIOS,
    PRIVATE_DATASET_IDS,
    PROVENANCE_REQUIRED_FIELDS,
    S1ChunkRecord,
    S1SeedRecord,
    Track,
)

SEED_QUEUE_FILENAME = "seed_queue.jsonl"
CORPUS_FILENAME = "corpus.jsonl"
DEFAULT_MAX_SEEDS = 10  # 联调初始规模（需求 83858【一】6）
QUOTA_NOT_CONFIGURED_NOTE = (
    "正式配额检查未配置（无 quotas.yaml）；max_seeds 仅限联调输入规模，不是候选产出配额"
)


class InputErrorCode(str, Enum):
    """S1/S2 联调输入检查错误码。"""

    JSON_PARSE = "JSON_PARSE"
    MISSING_FIELD = "MISSING_FIELD"
    INVALID_FIELD = "INVALID_FIELD"
    DUPLICATE_SEED_ID = "DUPLICATE_SEED_ID"
    DUPLICATE_CHUNK_REF = "DUPLICATE_CHUNK_REF"
    MISSING_CHUNK_REF = "MISSING_CHUNK_REF"
    CORPUS_DUPLICATE_CHUNK_ID = "CORPUS_DUPLICATE_CHUNK_ID"
    EMPTY_TEXT = "EMPTY_TEXT"
    MISSING_PROVENANCE = "MISSING_PROVENANCE"
    TRACK_CONFLICT = "TRACK_CONFLICT"
    SCENARIO_UNKNOWN = "SCENARIO_UNKNOWN"


class SkipReason(str, Enum):
    """合法种子但不适用本次 dataset_id 的跳过原因。"""

    INAPPLICABLE_TARGET = "INAPPLICABLE_TARGET"


@dataclass
class SeedContext:
    """一个通过检查的种子的完整上下文（交给后续生成的唯一载体）。"""

    seed: S1SeedRecord
    chunks: list[S1ChunkRecord]  # 保留输入顺序
    doc_ids: list[str]  # 按首次出现去重、保序
    doc_texts: dict[str, str] = field(default_factory=dict)  # doc_id → 按序拼接正文
    evidence_doc_ids: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not self.doc_texts:
            texts: dict[str, str] = {}
            for chunk in self.chunks:
                texts.setdefault(chunk.doc_id, "")
                texts[chunk.doc_id] += chunk.text
            self.doc_texts = texts
        if not self.evidence_doc_ids:
            # 默认证据池 = 本次输入的全部文档；生成方可收窄（with_evidence）
            self.evidence_doc_ids = frozenset(self.doc_ids)

    def with_evidence(self, doc_ids: list[str]) -> SeedContext:
        """收窄证据集合：gold 只能引用“确实存在且被选为证据”的文档。"""
        unknown = sorted(set(doc_ids) - set(self.doc_ids))
        if unknown:
            raise ValueError(f"证据文档不在本次输入中：{unknown}")
        return SeedContext(
            seed=self.seed,
            chunks=self.chunks,
            doc_ids=self.doc_ids,
            doc_texts=self.doc_texts,
            evidence_doc_ids=frozenset(doc_ids),
        )


@dataclass
class S2InputCheckOutcome:
    """一次批次输入检查的全部结果。"""

    records: list[SeedCheckRecord]
    summary: BatchCheckSummary
    selected: list[SeedContext]  # 仅通过检查（且未超 max_seeds）的输入


class S1BatchReader:
    """读取一个 S1 批次目录并完成 S2 侧输入检查。

    batch_dir 结构（镜像 feat/dateset_pipeline_S1 的 data/corpus_pool/<batch_id>/）：
      seed_queue.jsonl / corpus.jsonl / s1_report.json / pii_mask_log.jsonl
    本模块只消费前两者；不读取也不修改 s1_report.json 与既有批次产物。
    """

    def __init__(
        self,
        batch_dir: Path,
        dataset_id: str = "QA-D1",
        max_seeds: int = DEFAULT_MAX_SEEDS,
        quota_configured: bool = False,
        checked_at: datetime | None = None,
        batch_id: str | None = None,
    ) -> None:
        if max_seeds <= 0:
            raise ValueError("max_seeds 必须为正整数")
        self.batch_dir = Path(batch_dir)
        self.dataset_id = dataset_id
        self.max_seeds = max_seeds
        self.quota_configured = quota_configured
        self.checked_at = checked_at or datetime.now(tz=timezone.utc)
        self.batch_id = batch_id or self.batch_dir.name

    # ------------------------------------------------------------------
    # corpus 加载（含 corpus 级检查）
    # ------------------------------------------------------------------

    def load_corpus(
        self, records: list[SeedCheckRecord]
    ) -> tuple[dict[str, S1ChunkRecord], set[str]]:
        """返回 (chunk_id → chunk 映射, 存在重复的 chunk_id 集合)。"""
        corpus_path = self.batch_dir / CORPUS_FILENAME
        corpus: dict[str, S1ChunkRecord] = {}
        duplicated: set[str] = set()
        with corpus_path.open(encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                    if not isinstance(raw, dict):
                        raise ValueError("corpus 行不是 JSON 对象")
                except (json.JSONDecodeError, ValueError) as exc:
                    records.append(
                        self._record(
                            CORPUS_FILENAME,
                            line_no,
                            "error",
                            InputErrorCode.JSON_PARSE,
                            message=f"corpus.jsonl 第 {line_no} 行解析失败：{exc}",
                        )
                    )
                    continue
                chunk_id = raw.get("chunk_id")
                if not isinstance(chunk_id, str) or not chunk_id.strip():
                    records.append(
                        self._record(
                            CORPUS_FILENAME,
                            line_no,
                            "error",
                            InputErrorCode.MISSING_FIELD,
                            field="chunk_id",
                            message="corpus.jsonl 行缺少 chunk_id",
                        )
                    )
                    continue
                if chunk_id in corpus:
                    duplicated.add(chunk_id)
                    records.append(
                        self._record(
                            CORPUS_FILENAME,
                            line_no,
                            "error",
                            InputErrorCode.CORPUS_DUPLICATE_CHUNK_ID,
                            chunk_id=chunk_id,
                            message=f"corpus.jsonl 内 chunk_id 重复：{chunk_id}（保留首次出现）",
                        )
                    )
                    continue
                try:
                    corpus[chunk_id] = S1ChunkRecord.model_validate(raw)
                except ValidationError as exc:
                    records.append(
                        self._record(
                            CORPUS_FILENAME,
                            line_no,
                            "error",
                            InputErrorCode.INVALID_FIELD,
                            chunk_id=chunk_id,
                            message=f"corpus 行不符合临时契约：{exc.error_count()} 处",
                        )
                    )
        return corpus, duplicated

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------

    def check(self) -> S2InputCheckOutcome:
        records: list[SeedCheckRecord] = []
        corpus, duplicated_chunks = self.load_corpus(records)

        seed_path = self.batch_dir / SEED_QUEUE_FILENAME
        seen_seed_ids: set[str] = set()
        contexts: list[SeedContext] = []
        scanned = 0
        applicable = 0
        skipped = 0
        seed_errors = 0
        skip_reason_counts: dict[str, int] = {}
        error_code_counts: dict[str, int] = {}

        def count_error(code: InputErrorCode) -> None:
            nonlocal seed_errors
            seed_errors += 1
            error_code_counts[code.value] = error_code_counts.get(code.value, 0) + 1

        with seed_path.open(encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                scanned += 1
                try:
                    raw = json.loads(line)
                    if not isinstance(raw, dict):
                        raise ValueError("种子行不是 JSON 对象")
                except (json.JSONDecodeError, ValueError) as exc:
                    records.append(
                        self._record(
                            SEED_QUEUE_FILENAME,
                            line_no,
                            "error",
                            InputErrorCode.JSON_PARSE,
                            message=f"JSON 解析失败：{exc}",
                        )
                    )
                    count_error(InputErrorCode.JSON_PARSE)
                    continue

                seed_id = raw.get("seed_id")
                if not isinstance(seed_id, str) or not seed_id.strip():
                    records.append(
                        self._record(
                            SEED_QUEUE_FILENAME,
                            line_no,
                            "error",
                            InputErrorCode.MISSING_FIELD,
                            field="seed_id",
                            message="缺少 seed_id，无法标识任务（保留文件名与行号定位）",
                        )
                    )
                    count_error(InputErrorCode.MISSING_FIELD)
                    continue

                chunk_ids = raw.get("chunk_ids")
                if not isinstance(chunk_ids, list) or not chunk_ids:
                    records.append(
                        self._record(
                            SEED_QUEUE_FILENAME,
                            line_no,
                            "error",
                            InputErrorCode.MISSING_FIELD,
                            seed_id=seed_id,
                            field="chunk_ids",
                            message="缺少 chunk_ids（至少一个）",
                        )
                    )
                    count_error(InputErrorCode.MISSING_FIELD)
                    continue

                target = raw.get("target_datasets")
                if isinstance(target, list) and self.dataset_id not in target:
                    # 合法种子但不适用本次 dataset_id → 跳过（非数据错误）
                    reason = SkipReason.INAPPLICABLE_TARGET.value
                    records.append(
                        self._record(
                            SEED_QUEUE_FILENAME,
                            line_no,
                            "skip",
                            reason,
                            seed_id=seed_id,
                            field="target_datasets",
                            message=f"目标数据集 {target} 不含 {self.dataset_id}",
                        )
                    )
                    skipped += 1
                    skip_reason_counts[reason] = skip_reason_counts.get(reason, 0) + 1
                    continue

                # 口径：结构可解析且目标含本次 dataset_id（含后续出错者）即计入 applicable
                applicable += 1

                if seed_id in seen_seed_ids:
                    records.append(
                        self._record(
                            SEED_QUEUE_FILENAME,
                            line_no,
                            "error",
                            InputErrorCode.DUPLICATE_SEED_ID,
                            seed_id=seed_id,
                            field="seed_id",
                            message=f"seed_id 批内重复：{seed_id}",
                        )
                    )
                    count_error(InputErrorCode.DUPLICATE_SEED_ID)
                    continue
                seen_seed_ids.add(seed_id)

                context = self._check_seed(
                    line_no=line_no,
                    seed_id=seed_id,
                    raw=raw,
                    chunk_ids=chunk_ids,
                    corpus=corpus,
                    duplicated_chunks=duplicated_chunks,
                    records=records,
                    count_error=count_error,
                )
                if context is not None:
                    contexts.append(context)

        corpus_errors = sum(1 for r in records if r.status == "error" and r.seed_id is None)
        valid = len(contexts)
        selected = contexts[: self.max_seeds]
        complete = seed_errors == 0 and corpus_errors == 0

        summary = BatchCheckSummary(
            batch_id=self.batch_id,
            dataset_id=self.dataset_id,
            checked_at=self.checked_at,
            scanned=scanned,
            applicable=applicable,
            skipped=skipped,
            error=seed_errors + corpus_errors,
            valid=valid,
            selected=len(selected),
            max_seeds=self.max_seeds,
            quota={
                "configured": self.quota_configured,
                "status": "configured" if self.quota_configured else "not_configured",
                "note": None if self.quota_configured else QUOTA_NOT_CONFIGURED_NOTE,
            },
            error_code_counts=dict(sorted(error_code_counts.items())),
            skip_reason_counts=dict(sorted(skip_reason_counts.items())),
            complete=complete,
        )
        return S2InputCheckOutcome(records=records, summary=summary, selected=selected)

    # ------------------------------------------------------------------
    # 单种子检查（结构 → 契约 → join → 质量）
    # ------------------------------------------------------------------

    def _check_seed(
        self,
        line_no: int,
        seed_id: str,
        raw: dict[str, object],
        chunk_ids: list[str],
        corpus: dict[str, S1ChunkRecord],
        duplicated_chunks: set[str],
        records: list[SeedCheckRecord],
        count_error: Callable[[InputErrorCode], None],
    ) -> SeedContext | None:
        def fail(
            code: InputErrorCode,
            message: str,
            chunk_id: str | None = None,
            field_name: str | None = None,
        ) -> None:
            records.append(
                self._record(
                    SEED_QUEUE_FILENAME,
                    line_no,
                    "error",
                    code,
                    seed_id=seed_id,
                    chunk_id=chunk_id,
                    field=field_name,
                    message=message,
                )
            )
            count_error(code)

        try:
            seed = S1SeedRecord.model_validate(raw)
        except ValidationError as exc:
            fail(InputErrorCode.INVALID_FIELD, f"种子结构不符合临时契约：{exc.error_count()} 处")
            return None

        if len(set(chunk_ids)) != len(chunk_ids):
            dupes = sorted({c for c in chunk_ids if chunk_ids.count(c) > 1})
            fail(
                InputErrorCode.DUPLICATE_CHUNK_REF,
                f"chunk_ids 内重复：{dupes}",
                field_name="chunk_ids",
            )
            return None

        # 轨归属：公开轨不得直出私有轨数据集（QA-D1 为 PRIVATE）
        if seed.track is Track.PUBLIC and self.dataset_id in PRIVATE_DATASET_IDS:
            fail(
                InputErrorCode.TRACK_CONFLICT,
                f"PUBLIC 来源不得直接生成私有轨 {self.dataset_id}",
                field_name="track",
            )
            return None

        if seed.scenario not in KNOWN_S1_SCENARIOS:
            fail(
                InputErrorCode.SCENARIO_UNKNOWN,
                f"scenario 未知值：{seed.scenario!r}；已知 {sorted(KNOWN_S1_SCENARIOS)}",
                field_name="scenario",
            )
            return None

        # join：仅精确匹配，不拆分 chunk_id 猜测 doc_id
        joined: list[S1ChunkRecord] = []
        for chunk_id in chunk_ids:
            if chunk_id in duplicated_chunks:
                fail(
                    InputErrorCode.MISSING_CHUNK_REF,
                    f"chunk_id 在 corpus 内重复，引用歧义：{chunk_id}",
                    chunk_id=chunk_id,
                )
                return None
            chunk = corpus.get(chunk_id)
            if chunk is None:
                fail(
                    InputErrorCode.MISSING_CHUNK_REF,
                    f"chunk 未在 corpus.jsonl 找到：{chunk_id}",
                    chunk_id=chunk_id,
                )
                return None
            joined.append(chunk)

        for chunk in joined:
            if not chunk.text.strip():
                fail(
                    InputErrorCode.EMPTY_TEXT,
                    f"正文为空：{chunk.chunk_id}",
                    chunk_id=chunk.chunk_id,
                )
                return None
            if not self._provenance_ok(chunk):
                fail(
                    InputErrorCode.MISSING_PROVENANCE,
                    f"来源追溯字段缺失或为空：{chunk.chunk_id}",
                    chunk_id=chunk.chunk_id,
                )
                return None
            if chunk.track is not seed.track:
                fail(
                    InputErrorCode.TRACK_CONFLICT,
                    f"seed.track={seed.track.value} 与 chunk.track={chunk.track.value}"
                    f" 不一致（{chunk.chunk_id}）",
                    chunk_id=chunk.chunk_id,
                )
                return None

        doc_ids: list[str] = []
        for chunk in joined:
            if chunk.doc_id not in doc_ids:
                doc_ids.append(chunk.doc_id)
        records.append(
            self._record(
                SEED_QUEUE_FILENAME,
                line_no,
                "ok",
                None,
                seed_id=seed_id,
                message=f"通过检查；证据池文档 {len(doc_ids)} 篇",
            )
        )
        return SeedContext(seed=seed, chunks=joined, doc_ids=doc_ids)

    @staticmethod
    def _provenance_ok(chunk: S1ChunkRecord) -> bool:
        prov = chunk.provenance
        for name in PROVENANCE_REQUIRED_FIELDS:
            value = getattr(prov, name, None)
            if value is None or (isinstance(value, str) and not value.strip()):
                return False
        return prov.license_verified is not None

    def _record(
        self,
        source_file: str,
        line_no: int,
        status: Literal["ok", "skip", "error"],
        code: object,
        seed_id: str | None = None,
        chunk_id: str | None = None,
        field: str | None = None,
        message: str = "",
    ) -> SeedCheckRecord:
        code_value: str | None
        if isinstance(code, InputErrorCode):
            code_value = code.value
        elif isinstance(code, str):
            code_value = code
        else:
            code_value = None
        return SeedCheckRecord(
            batch_id=self.batch_id,
            seed_id=seed_id,
            chunk_id=chunk_id,
            status=status,
            code=code_value,
            field=field,
            message=message,
            source_file=f"{self.batch_dir.name}/{source_file}",
            line_no=line_no,
        )


__all__ = [
    "CORPUS_FILENAME",
    "DEFAULT_MAX_SEEDS",
    "InputErrorCode",
    "QUOTA_NOT_CONFIGURED_NOTE",
    "S1BatchReader",
    "S2InputCheckOutcome",
    "SEED_QUEUE_FILENAME",
    "SeedContext",
    "SkipReason",
]
