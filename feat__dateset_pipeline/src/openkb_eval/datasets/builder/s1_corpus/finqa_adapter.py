"""FinQA 原始数据 → S1 授权 JSONL 适配器。

仅做输入格式适配，不涉及跨域配对或 QA-D2 配额判定。
FinQA 原始结构（czyssrs/FinQA dataset/train.json）：
- pre_text / post_text: list[str]，表格前后的财报段落
- table: list[list[str]]，财务表格
- qa.gold_inds: dict[str, str]，支撑事实（text_N / table_N）
- id: 报告标识，如 ADI/2009/page_49.pdf-1

输出为 S1 的 SourceDocument 授权 JSONL，含完整 provenance 与正文 SHA256。
表格整体保留不拆分，添加 [TABLE_START]/[TABLE_END] 标记便于还原。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.models import (
    SourceDocument,
    SourceKind,
    SourceProvenance,
    Track,
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _extract_title(pre_text: list[str]) -> str | None:
    """从 pre_text 最后一段提取上下文摘录；超过 120 字符不当摘录用。

    注意：这不是原始表名，而是紧邻表格的正文片段（祖堃 H02 复核④），
    输出时以 `Context(pre_text[-1]):` 标注，区别于原文表头。
    """
    if not pre_text:
        return None
    candidate = pre_text[-1].strip()
    if not candidate or len(candidate) > 120:
        return None
    return candidate


def _extract_unit(qa: dict[str, object]) -> str | None:
    """从 qa.scale 提取单位；没有就不返回（不臆造单位）。"""
    scale = qa.get("scale")
    if isinstance(scale, str) and scale and scale != "None":
        return scale
    return None


def _extract_unit_from_table(table: list[list[str]]) -> str | None:
    """从原表头提取报表单位（如 "$ in millions" / "%"），与答案 scale 区分（郑复核④）。"""
    if not table:
        return None
    header_text = " ".join(str(cell) for row in table[:2] for cell in row).lower()
    if "million" in header_text:
        return "million"
    if "billion" in header_text:
        return "billion"
    if "percent" in header_text or "%" in header_text:
        return "percent"
    return None


def _extract_years(table: list[list[str]]) -> list[str]:
    """从表头行提取全部四位年份，按列去重保持顺序。

    祖堃 H02 复核⑤：跨年表不能只标单一年份，返回全部年份。
    """
    if not table:
        return []
    years: list[str] = []
    for cell in table[0]:
        cell_str = str(cell).strip()
        if cell_str.isdigit() and len(cell_str) == 4 and cell_str not in years:
            years.append(cell_str)
    return years


def _extract_year(table: list[list[str]], entry_id: str) -> str | None:
    """从表头行提取年份；没有就从 id 提取（报告期年份，非表格逐列年份）。"""
    years = _extract_years(table)
    if years:
        return years[0]
    parts = entry_id.split("/")
    if len(parts) >= 2 and parts[1].isdigit() and len(parts[1]) == 4:
        return parts[1]
    return None


def _extract_notes(post_text: list[str]) -> str | None:
    """从 post_text 提取明确含附注标记的句子；没有就不返回。"""
    if not post_text:
        return None
    note_keywords = ("note that", "see note", "note 2", "notes to", "附注")
    for text in post_text:
        text_str = str(text).strip()
        lowered = text_str.lower()
        if any(keyword in lowered for keyword in note_keywords):
            return text_str
    return None


def table_to_text(table: list[list[str]]) -> str:
    """将 FinQA 表格转为 Markdown 表格文本，保留表头与行列关系。

    表格整体保留，不拆分；添加 [TABLE_START]/[TABLE_END] 标记，
    便于后续切片时识别表格边界，避免表头与数据行分离。
    """
    if not table:
        return ""
    lines: list[str] = ["[TABLE_START]"]
    for index, row in enumerate(table):
        cells = [str(cell).strip() for cell in row]
        lines.append("| " + " | ".join(cells) + " |")
        if index == 0:
            lines.append("| " + " | ".join("---" for _ in cells) + " |")
    lines.append("[TABLE_END]")
    return "\n".join(lines)


def entry_to_text(entry: dict[str, object]) -> str:
    """将 FinQA entry 合并为完整文档文本（pre_text + table + post_text）。

    表格整体保留，添加 [TABLE_START]/[TABLE_END] 标记。
    元数据（标题、单位、年份、附注）随表格进入检索正文，不单独放 provenance。
    """
    pre_text = entry.get("pre_text") or []
    post_text = entry.get("post_text") or []
    table = entry.get("table") or []
    qa = entry.get("qa") or {}
    entry_id = str(entry.get("id") or "")

    parts: list[str] = []
    # 若有表格且会取 pre_text[-1] 作 Context 元数据，则正文拼接跳过该段，避免重复（祖堃复核 SEED-000001 同类问题）
    table_present = isinstance(table, list) and len(table) > 0
    context_candidate = _extract_title(pre_text if isinstance(pre_text, list) else []) if table_present else None
    if isinstance(pre_text, list):
        for p in pre_text:
            text = str(p).strip()
            if text and text != context_candidate:
                parts.append(text)

    # 只有存在表格时才提取元数据（上下文摘录、单位、年份），避免无表格时臆造元数据
    has_table = isinstance(table, list) and len(table) > 0
    if has_table:
        title = _extract_title(pre_text if isinstance(pre_text, list) else [])
        if title:
            parts.append(f"Context(pre_text[-1]): {title}")
        # 单位优先取原表头（报表单位），其次取答案 scale；区分原表单位与答案 scale（郑复核④）
        unit = _extract_unit_from_table(table if isinstance(table, list) else [])
        if unit is None:
            unit = _extract_unit(qa if isinstance(qa, dict) else {})
        if unit:
            parts.append(f"Unit: {unit}")
        years = _extract_years(table if isinstance(table, list) else [])
        if years:
            parts.append(f"Years: {', '.join(years)}")
        else:
            year = _extract_year(table if isinstance(table, list) else [], entry_id)
            if year:
                parts.append(f"ReportYear: {year}")

    table_text = table_to_text(table) if isinstance(table, list) else ""
    if table_text:
        parts.append(table_text)

    # 附注放在表格后，与表格分开
    notes = _extract_notes(post_text if isinstance(post_text, list) else [])
    if notes:
        parts.append(f"Note: {notes}")

    if isinstance(post_text, list):
        # 跳过已被 Note 元数据取用的段落，避免重复（郑复核③）
        note_text = _extract_notes(post_text)
        for p in post_text:
            text = str(p).strip()
            if text and text != note_text:
                parts.append(text)

    # 只有元数据没有实际内容时，返回空（避免空输入被误判为有内容）
    result = "\n".join(parts)
    if not result.strip():
        return ""
    # 如果只有元数据行（Context/Unit/Years/ReportYear/Note），没有实际表格或正文内容，也返回空
    content_lines = [
        line
        for line in parts
        if not line.startswith(("Context(", "Unit:", "Years:", "ReportYear:", "Note:"))
    ]
    if not content_lines:
        return ""
    return result


def _extract_domain(entry_id: str) -> str:
    """从 FinQA id 提取公司/行业子域标识（如 ADI/2009/... → adi）。"""
    return entry_id.split("/")[0].lower() if "/" in entry_id else "unknown"


def convert_entry(entry: dict[str, object], *, snapshot_at: datetime) -> SourceDocument:
    """将单条 FinQA entry 转为 S1 SourceDocument。"""
    entry_id = str(entry.get("id") or "").strip()
    if not entry_id:
        raise ValueError("FinQA entry 缺少 id")
    text = entry_to_text(entry)
    if not text.strip():
        raise ValueError(f"FinQA entry 正文为空：{entry_id}")
    # 许可勘误（2026-11-02）：FinQA 官方仓库 LICENSE 为 MIT，非 CC BY 4.0。
    # 证据：benchmarks/finqa_raw/LICENSE_EVIDENCE.md。
    provenance = SourceProvenance(
        kind=SourceKind.FINQA_NATIVE,
        source_url=f"https://github.com/czyssrs/FinQA/blob/main/dataset/train.json#{entry_id}",
        license="MIT",
        license_verified=True,
        snapshot_at=snapshot_at,
        authorization_ref="FinQA official GitHub repository LICENSE (MIT): https://github.com/czyssrs/FinQA/blob/main/LICENSE",
        classification="public",
        content_sha256=_sha256_text(text),
        source_dataset="FinQA",
        native_id=entry_id,
    )
    return SourceDocument(
        doc_id=f"finqa-{entry_id.replace('/', '-')}",
        text=text,
        domain=_extract_domain(entry_id),
        lang="en",
        track=Track.PUBLIC,
        scenario="cross_domain",
        target_datasets=["QA-D2"],
        entity_list=[],
        provenance=provenance,
    )


def convert_file(
    source_path: Path,
    dest_path: Path,
    *,
    limit: int = 50,
    snapshot_at: datetime | None = None,
) -> list[SourceDocument]:
    """读取 FinQA train.json，转换前 limit 条为 S1 授权 JSONL。"""
    if not source_path.is_file():
        raise FileNotFoundError(f"FinQA 源文件不存在：{source_path}")
    with source_path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError("FinQA 源文件顶层应为数组")
    if snapshot_at is None:
        snapshot_at = datetime.fromisoformat("2026-10-30T00:00:00+00:00")
    documents: list[SourceDocument] = []
    for entry in data[:limit]:
        documents.append(convert_entry(entry, snapshot_at=snapshot_at))
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with dest_path.open("w", encoding="utf-8") as handle:
        for doc in documents:
            handle.write(json.dumps(doc.model_dump(mode="json"), ensure_ascii=False) + "\n")
    return documents
