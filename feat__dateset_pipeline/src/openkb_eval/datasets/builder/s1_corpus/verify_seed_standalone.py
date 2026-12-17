"""S1 种子限定自动初筛（自包含离线版，仅依赖 Python 标准库）。

只读 corpus/seed/dedup_map/s1_report；不修改批次，不访问网络。
核心检查与工程版一致，但离线版不替代 Pydantic 完整 Schema 校验。
PASS 只表示限定机器检查通过，不替代正文、许可、单位或人工复核。
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

_BATCH = "__batch__"
_EXCLUSION_DECISION = re.compile(r"不放行|标记为\s*excluded|\bexcluded\b", re.IGNORECASE)


@dataclass
class SeedIssue:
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
    has_decision = bool(_EXCLUSION_DECISION.search(path.read_text(encoding="utf-8")))
    if has_decision and decisions == 0:
        return set(), [
            SeedIssue(
                _BATCH,
                "exclusion_unresolved",
                "排除决定与 doc_id 无法绑定到同一记录，拒绝按猜测放行",
            )
        ]
    return excluded, []


def _required_text(
    record: dict[str, object], field: str, owner: str, issues: list[SeedIssue]
) -> str | None:
    value = record.get(field)
    if not isinstance(value, str) or not value:
        issues.append(SeedIssue(_BATCH, "schema_invalid", f"{owner} 缺有效字符串字段：{field}"))
        return None
    return value


def verify_batch(batch_dir: Path) -> list[SeedIssue]:
    corpus, corpus_issues = _load_jsonl(batch_dir / "corpus.jsonl")
    seeds, seed_issues = _load_jsonl(batch_dir / "seed_queue.jsonl")
    issues = [*corpus_issues, *seed_issues]
    by_id: dict[str, dict[str, Any]] = {}
    doc_has_table: set[str] = set()
    for index, chunk in enumerate(corpus, start=1):
        owner = f"corpus 第{index}行"
        chunk_id = _required_text(chunk, "chunk_id", owner, issues)
        doc_id = _required_text(chunk, "doc_id", owner, issues)
        text = _required_text(chunk, "text", owner, issues)
        provenance = chunk.get("provenance")
        if chunk_id is None or doc_id is None or text is None:
            continue
        if not isinstance(provenance, dict):
            issues.append(SeedIssue(_BATCH, "schema_invalid", f"{owner} provenance 应为对象"))
            continue
        chunk["provenance"] = provenance
        if chunk_id in by_id:
            issues.append(
                SeedIssue(_BATCH, "duplicate_chunk_id", f"corpus 存在重复 chunk_id：{chunk_id}")
            )
        by_id[chunk_id] = chunk
        if "[TABLE_START]" in text:
            doc_has_table.add(doc_id)
    excluded, exclusion_issues = _parse_exclusions(batch_dir / "EXCLUSION_AND_DEDUP.md")
    issues.extend(exclusion_issues)
    for index, seed in enumerate(seeds, start=1):
        owner = f"seed_queue 第{index}行"
        seed_id = seed.get("seed_id", owner)
        chunk_ids = seed.get("chunk_ids")
        if not isinstance(seed_id, str) or not seed_id:
            issues.append(SeedIssue(_BATCH, "schema_invalid", f"{owner} seed_id 应为非空字符串"))
            seed_id = owner
        if (
            not isinstance(chunk_ids, list)
            or not chunk_ids
            or not all(isinstance(cid, str) for cid in chunk_ids)
        ):
            issues.append(SeedIssue(seed_id, "schema_invalid", "chunk_ids 应为非空字符串数组"))
            continue
        for chunk_id in chunk_ids:
            if chunk_id not in by_id:
                issues.append(
                    SeedIssue(seed_id, "missing_chunk", f"引用的 chunk 不存在：{chunk_id}")
                )
        for doc_id in {by_id[cid]["doc_id"] for cid in chunk_ids if cid in by_id}:
            if doc_id in doc_has_table and not any(
                "[TABLE_START]" in by_id[cid]["text"]
                for cid in chunk_ids
                if cid in by_id and by_id[cid]["doc_id"] == doc_id
            ):
                issues.append(
                    SeedIssue(seed_id, "table_not_in_seed", f"文档 {doc_id} 有表格块但未进 seed")
                )
        for chunk_id in chunk_ids:
            if chunk_id not in by_id:
                continue
            chunk = by_id[chunk_id]
            provenance = cast("dict[str, Any]", chunk["provenance"])
            if provenance.get("classification") == "synthetic" and provenance.get("kind") in {
                "beir",
                "finqa_native",
                "tatqa_native",
            }:
                issues.append(
                    SeedIssue(seed_id, "source_mislabeled", f"合成样例被标为原生来源：{chunk_id}")
                )
            if chunk["doc_id"] in excluded:
                issues.append(
                    SeedIssue(
                        seed_id, "excluded_doc_in_seed", f"被排除文档进入种子：{chunk['doc_id']}"
                    )
                )
    dedup_path = batch_dir / "dedup_map.jsonl"
    dedup_map: list[dict[str, object]] = []
    if not dedup_path.is_file():
        issues.append(
            SeedIssue(
                _BATCH,
                "missing_dedup_map",
                "缺少必需的 dedup_map.jsonl；零去重批次也应保留空文件",
            )
        )
    else:
        dedup_map, dedup_issues = _load_jsonl(dedup_path, allow_empty=True)
        issues.extend(dedup_issues)
    report_path = batch_dir / "s1_report.json"
    if not report_path.is_file():
        issues.append(SeedIssue(_BATCH, "missing_report", "缺少必需的 s1_report.json"))
    else:
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
            duplicate_chunks = report["counts"]["duplicate_chunks"]
            if duplicate_chunks != len(dedup_map):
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
        for index, record in enumerate(dedup_map, start=1):
            for field in ("doc_id", "chunk_ref", "kept_doc_id", "kept_chunk_id", "reason"):
                if not isinstance(record.get(field), str) or not record[field]:
                    issues.append(
                        SeedIssue(
                            _BATCH,
                            "dedup_schema_invalid",
                            f"dedup_map 第{index}行缺有效 {field}；旧 duplicate_of 不再支持",
                        )
                    )
            kept_chunk_id = record.get("kept_chunk_id")
            kept = by_id.get(kept_chunk_id) if isinstance(kept_chunk_id, str) else None
            if kept is None or kept.get("doc_id") != record.get("kept_doc_id"):
                issues.append(
                    SeedIssue(
                        _BATCH,
                        "dedup_target_missing",
                        f"保留端无法解析：{record.get('kept_chunk_id')}",
                    )
                )
            if record.get("chunk_ref") in by_id:
                issues.append(
                    SeedIssue(
                        _BATCH,
                        "dedup_dropped_consumable",
                        f"被去重窗口不得进入 corpus：{record.get('chunk_ref')}",
                    )
                )
    return issues


def format_issues(issues: list[SeedIssue]) -> str:
    if not issues:
        return "PASS：限定自动初筛通过（引用/表格/来源/排除项/去重映射）；不替代正文与人工复核"
    lines = [f"FAIL：发现 {len(issues)} 个问题", ""]
    for issue in issues:
        lines.append(f"- [{issue.issue_type}] {issue.seed_id}：{issue.detail}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="S1 种子限定自动初筛（离线版）")
    parser.add_argument(
        "--batch-dir", type=Path, required=True, help="含 corpus/seed_queue/dedup_map 的批次目录"
    )
    args = parser.parse_args(argv)
    issues = verify_batch(args.batch_dir)
    print(format_issues(issues))
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
