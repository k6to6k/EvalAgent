"""S1 种子限定范围自动初筛；失败即拒收，不替代正文和人工复核。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from openkb_eval.datasets.builder.s1_corpus.models import CorpusChunk, DedupRecord, Seed

_BATCH = "__batch__"
_EXCLUSION_DECISION = re.compile(r"不放行|标记为\s*excluded|\bexcluded\b", re.IGNORECASE)


@dataclass
class SeedIssue:
    """一条复核问题。"""

    seed_id: str
    issue_type: str
    detail: str


def _load_jsonl(
    path: Path, *, allow_empty: bool = False
) -> tuple[list[dict[str, object]], list[SeedIssue]]:
    if not path.is_file():
        return [], [SeedIssue(_BATCH, "missing_input", f"必需文件不存在：{path.name}")]
    if path.stat().st_size == 0:
        if allow_empty:
            return [], []
        return [], [SeedIssue(_BATCH, "empty_input", f"必需文件为空：{path.name}")]
    records: list[dict[str, object]] = []
    issues: list[SeedIssue] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            issues.append(
                SeedIssue(_BATCH, "invalid_json", f"{path.name}:{line_number} 非法 JSON：{exc.msg}")
            )
            continue
        if not isinstance(record, dict):
            issues.append(
                SeedIssue(_BATCH, "invalid_record", f"{path.name}:{line_number} 应为 JSON 对象")
            )
            continue
        records.append(record)
    if not records and not issues and not allow_empty:
        issues.append(SeedIssue(_BATCH, "empty_input", f"必需文件无有效记录：{path.name}"))
    return records, issues


def _parse_exclusions(path: Path) -> tuple[set[str], list[SeedIssue]]:
    """只接受 doc_id 与排除决定同属一条记录的结构，禁止跨记录猜测。"""
    if not path.is_file():
        return set(), []
    excluded: set[str] = set()
    decisions = 0
    rows = [
        [cell.strip().strip("*` ") for cell in line.strip().strip("|").split("|")]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip().strip("|").strip()
    ]
    # 只有同时含 doc_id 和排除决定两列的才是横向表头。
    if "doc_id" in rows[0] and "排除决定" in rows[0]:
        doc_index = rows[0].index("doc_id")
        decision_index = rows[0].index("排除决定")
        for data_row in rows[1:]:
            if all(re.fullmatch(r":?-+:?", cell) for cell in data_row if cell):
                continue
            if len(data_row) <= max(doc_index, decision_index):
                continue
            candidate = data_row[doc_index].strip().strip("*` ")
            if re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.:-]{2,255}", candidate
            ) and _EXCLUSION_DECISION.search(data_row[decision_index]):
                excluded.add(candidate)
                decisions += 1
    for index, cells in enumerate(rows):
        cells = [cell for cell in cells if cell]
        lowered = [cell.lower().replace(" ", "_") for cell in cells]
        if "doc_id" not in lowered or "排除决定" in lowered:
            continue
        doc_index = lowered.index("doc_id")
        if doc_index + 1 >= len(cells):
            continue
        candidate = cells[doc_index + 1]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{2,255}", candidate):
            continue
        # 竖向记录：允许“排除原因”等字段夹在 doc_id 与决定之间，
        # 但遇到下一个 doc_id 或新章节立即结束当前记录。
        record_rows: list[list[str]] = []
        for row_offset, following in enumerate(rows[index:]):
            if row_offset == 0:
                record_rows.append(following)
                continue
            following_lowered = [cell.lower().replace(" ", "_") for cell in following if cell]
            if "doc_id" in following_lowered or any(
                cell.startswith("#") for cell in following if cell
            ):
                break
            record_rows.append(following)
        for record in record_rows:
            record_lowered = [cell.lower().replace(" ", "_") for cell in record if cell]
            if "排除决定" in record_lowered:
                decision_text = " ".join(record[record_lowered.index("排除决定") + 1 :])
                if _EXCLUSION_DECISION.search(decision_text):
                    excluded.add(candidate)
                    decisions += 1
                break
    all_text = path.read_text(encoding="utf-8")
    has_decision = bool(_EXCLUSION_DECISION.search(all_text))
    if has_decision and decisions == 0:
        return set(), [
            SeedIssue(
                _BATCH,
                "exclusion_unresolved",
                "排除决定与 doc_id 无法绑定到同一记录，拒绝按猜测放行",
            )
        ]
    return excluded, []


def verify_batch(batch_dir: Path) -> list[SeedIssue]:
    """执行限定自动初筛；任何输入或解析异常都返回失败项。"""
    corpus_rows, corpus_issues = _load_jsonl(batch_dir / "corpus.jsonl")
    seed_rows, seed_issues = _load_jsonl(batch_dir / "seed_queue.jsonl")
    issues = [*corpus_issues, *seed_issues]
    try:
        corpus = [CorpusChunk.model_validate(row) for row in corpus_rows]
        seeds = [Seed.model_validate(row) for row in seed_rows]
    except (ValidationError, ValueError, TypeError) as exc:
        issues.append(SeedIssue(_BATCH, "schema_invalid", f"corpus/seed Schema 校验失败：{exc}"))
        return issues
    if not corpus:
        issues.append(SeedIssue(_BATCH, "empty_corpus", "corpus 无有效切片"))
    if not seeds:
        issues.append(SeedIssue(_BATCH, "empty_seed_queue", "seed_queue 无有效种子"))
    by_id = {chunk.chunk_id: chunk for chunk in corpus}
    if len(by_id) != len(corpus):
        issues.append(SeedIssue(_BATCH, "duplicate_chunk_id", "corpus 存在重复 chunk_id"))
    doc_has_table = {chunk.doc_id for chunk in corpus if "[TABLE_START]" in chunk.text}
    excluded, exclusion_issues = _parse_exclusions(batch_dir / "EXCLUSION_AND_DEDUP.md")
    issues.extend(exclusion_issues)
    for seed in seeds:
        for chunk_id in seed.chunk_ids:
            if chunk_id not in by_id:
                issues.append(
                    SeedIssue(seed.seed_id, "missing_chunk", f"引用的 chunk 不存在：{chunk_id}")
                )
        for doc_id in {by_id[cid].doc_id for cid in seed.chunk_ids if cid in by_id}:
            if doc_id in doc_has_table and not any(
                "[TABLE_START]" in by_id[cid].text
                for cid in seed.chunk_ids
                if cid in by_id and by_id[cid].doc_id == doc_id
            ):
                issues.append(
                    SeedIssue(
                        seed.seed_id, "table_not_in_seed", f"文档 {doc_id} 有表格块但未进 seed"
                    )
                )
        for chunk_id in seed.chunk_ids:
            if chunk_id not in by_id:
                continue
            chunk = by_id[chunk_id]
            provenance = chunk.provenance
            if provenance.classification == "synthetic" and provenance.kind.name in {
                "BEIR",
                "FINQA_NATIVE",
                "TATQA_NATIVE",
            }:
                issues.append(
                    SeedIssue(
                        seed.seed_id, "source_mislabeled", f"合成样例被标为原生来源：{chunk_id}"
                    )
                )
            if chunk.doc_id in excluded:
                issues.append(
                    SeedIssue(
                        seed.seed_id, "excluded_doc_in_seed", f"被排除文档进入种子：{chunk.doc_id}"
                    )
                )
    dedup_path = batch_dir / "dedup_map.jsonl"
    dedup_rows: list[dict[str, object]] = []
    if not dedup_path.is_file():
        issues.append(
            SeedIssue(
                _BATCH,
                "missing_dedup_map",
                "缺少必需的 dedup_map.jsonl；零去重批次也应保留空文件",
            )
        )
    else:
        dedup_rows, dedup_issues = _load_jsonl(dedup_path, allow_empty=True)
        issues.extend(dedup_issues)
    report_path = batch_dir / "s1_report.json"
    if not report_path.is_file():
        issues.append(SeedIssue(_BATCH, "missing_report", "缺少必需的 s1_report.json"))
    else:
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
            duplicate_chunks = report["counts"]["duplicate_chunks"]
            if duplicate_chunks != len(dedup_rows):
                issues.append(
                    SeedIssue(
                        _BATCH,
                        "dedup_count_mismatch",
                        "报告 duplicate_chunks 与 dedup_map 行数不一致",
                    )
                )
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            issues.append(SeedIssue(_BATCH, "report_invalid", f"s1_report 无法校验去重计数：{exc}"))
    if dedup_path.is_file():
        try:
            dedup_map = [DedupRecord.model_validate(row) for row in dedup_rows]
        except (ValidationError, ValueError, TypeError) as exc:
            issues.append(
                SeedIssue(
                    _BATCH,
                    "dedup_schema_invalid",
                    f"dedup_map 须含可解析 kept_doc_id/kept_chunk_id：{exc}",
                )
            )
            return issues
        for record in dedup_map:
            kept = by_id.get(record.kept_chunk_id)
            if kept is None or kept.doc_id != record.kept_doc_id:
                issues.append(
                    SeedIssue(
                        _BATCH, "dedup_target_missing", f"保留端无法解析：{record.kept_chunk_id}"
                    )
                )
            if record.chunk_ref in by_id:
                issues.append(
                    SeedIssue(
                        _BATCH,
                        "dedup_dropped_consumable",
                        f"被去重窗口不得进入 corpus：{record.chunk_ref}",
                    )
                )
    return issues


def format_issues(issues: list[SeedIssue]) -> str:
    """明确 PASS 的覆盖边界，避免被理解为业务放行。"""
    if not issues:
        return "PASS：限定自动初筛通过（引用/表格/来源/排除项/去重映射）；不替代正文与人工复核"
    lines = [f"FAIL：发现 {len(issues)} 个问题", ""]
    for issue in issues:
        lines.append(f"- [{issue.issue_type}] {issue.seed_id}：{issue.detail}")
    return "\n".join(lines)
