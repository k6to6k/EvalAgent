"""TAT-QA 原始数据 → S1 授权 JSONL 适配器。

仅做输入格式适配，不涉及跨域配对或 QA-D2 配额判定。
TAT-QA 原始结构（NExTplusplus/TAT-QA dataset_raw，固定提交 ec12a30c2636）：
- table: {uid, table: list[list[str]]}，财务表格
- paragraphs: list[{uid, order, text}]，相关段落
- questions: list[{uid, question, answer, rel_paragraphs, ...}]，问答对

输出为 S1 的 SourceDocument 授权 JSONL，含完整 provenance 与正文 SHA256。
"""

from __future__ import annotations

import hashlib
import json
import operator
import re
from datetime import datetime
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.models import (
    SourceDocument,
    SourceKind,
    SourceProvenance,
    Track,
)

_PARAGRAPH_BLOCK = re.compile(r"\[PARAGRAPH order=(\d+)\]\n(.*?)\n\[/PARAGRAPH\]", re.DOTALL)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _extract_title(paragraphs: list[dict[str, object]]) -> str | None:
    """从 paragraphs 提取上下文摘录；取 order 最小的非空段落，超过 120 字符不当摘录用。

    注意：这是首段正文（祖堃 H02 复核④），由 ContextRef 保存 order，
    区别于原文表名，也不复制正文造成重复。
    """
    if not paragraphs:
        return None
    sorted_paras = sorted(
        [p for p in paragraphs if isinstance(p, dict)],
        key=operator.itemgetter("order"),
    )
    for para in sorted_paras:
        text = str(para.get("text", "")).strip()
        if text and len(text) <= 120:
            return text
    return None


def _extract_title_order(paragraphs: list[dict[str, object]]) -> int | None:
    """返回上下文摘录所在段落的 order，便于溯源（与 _extract_title 取同一段）。"""
    if not paragraphs:
        return None
    sorted_paras = sorted(
        [p for p in paragraphs if isinstance(p, dict)],
        key=operator.itemgetter("order"),
    )
    for para in sorted_paras:
        text = str(para.get("text", "")).strip()
        if text and len(text) <= 120:
            order = para.get("order")
            return int(order) if isinstance(order, int) else None
    return None


def _extract_unit_from_table(table: list[list[str]]) -> str | None:
    """只返回表内唯一的数量刻度；冲突时返回 None，禁止压成单一单位。

    混合金额与百分比可保留已明确的数量刻度； million/billion/thousand
    同时出现则表示行/区块刻度不同，交由 Scale: mixed 披露。
    """
    if not table:
        return None
    cells = [str(cell).strip().lower() for row in table for cell in row]
    header_text = " ".join(cells)
    quantity_units = {unit for unit in ("billion", "million", "thousand") if unit in header_text}
    if any(marker in cell for cell in cells for marker in ("$’000", "$'000", "$000", "’000")):
        quantity_units.add("thousand")
    if len(quantity_units) > 1:
        return None
    if quantity_units:
        return next(iter(quantity_units))
    has_percent = any("%" in cell or "percent" in cell for cell in cells)
    if has_percent:
        return "percent"
    return None


def _table_has_mixed_units(table: list[list[str]], questions: list[dict[str, object]]) -> bool:
    """表内数量刻度或题目 scale 有冲突时，必须明确披露 mixed。"""
    if not table:
        return False
    cells = [str(cell).strip().lower() for row in table for cell in row]
    text = " ".join(cells)
    quantity_units = {unit for unit in ("billion", "million", "thousand") if unit in text}
    if any(marker in cell for cell in cells for marker in ("$’000", "$'000", "$000", "’000")):
        quantity_units.add("thousand")
    return len(quantity_units) > 1 or len(_extract_scales(questions)) > 1


def _extract_scales(questions: list[dict[str, object]]) -> list[str]:
    """保留题目实际出现的 scale 种类；与表级单位分开。"""
    scales = {
        scale.strip()
        for question in questions
        if isinstance(question, dict)
        and isinstance((scale := question.get("scale")), str)
        and scale.strip()
        and scale.strip().lower() != "none"
    }
    return sorted(scales)


def _extract_years(table: list[list[str]]) -> list[str]:
    """从表头行提取全部四位年份，按列去重保持顺序（祖堃 H02 复核⑤）。"""
    if not table:
        return []
    years: list[str] = []
    for cell in table[0]:
        cell_str = str(cell).strip()
        if cell_str.isdigit() and len(cell_str) == 4 and cell_str not in years:
            years.append(cell_str)
    return years


def _extract_notes(paragraphs: list[dict[str, object]]) -> str | None:
    """提取真正的附注句；普通正文中的交叉引用和 NOTE 标题不算附注。"""
    if not paragraphs:
        return None
    note_keywords = ("note that", "see note", "notes to", "附注")
    for para in paragraphs:
        if not isinstance(para, dict):
            continue
        text = str(para.get("text", "")).strip()
        lowered = text.lower()
        if lowered.startswith("note ") or lowered.startswith("notes:"):
            continue
        if any(keyword in lowered for keyword in note_keywords):
            return text
    return None


def _extract_note_orders(paragraphs: list[dict[str, object]]) -> set[int]:
    """返回被提取为 Note 的 order；供 Context 跳过，避免双重引用。"""
    notes = _extract_notes(paragraphs)
    if notes is None:
        return set()
    return {
        order
        for para in paragraphs
        if isinstance(para, dict)
        and isinstance((order := para.get("order")), int)
        and str(para.get("text", "")).strip() == notes
    }


def _paragraph_to_text(order: int, text: str) -> str:
    """保留官方段落 order；切分器据此禁止窗口跨段。"""
    return f"[PARAGRAPH order={order}]\n{text}\n[/PARAGRAPH]"


def table_to_text(table: list[list[str]]) -> str:
    """将 TAT-QA 表格转为 Markdown 表格文本，保留表头与行列关系。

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


def context_to_text(context: dict[str, object]) -> str:
    """将 TAT-QA context（table + paragraphs）合并为完整文档文本。

    元数据（标题、单位、年份、附注）随表格进入检索正文，不单独放 provenance。
    """
    table = context.get("table") or {}
    paragraphs = context.get("paragraphs") or []
    questions = context.get("questions") or []

    parts: list[str] = []
    # 只有存在表格时才提取元数据（上下文摘录、单位、年份），避免无表格时臆造元数据
    table_data = table.get("table") if isinstance(table, dict) else []
    has_table = isinstance(table_data, list) and len(table_data) > 0
    if has_table:
        note_orders = _extract_note_orders(paragraphs if isinstance(paragraphs, list) else [])
        title_paragraphs = (
            [
                para
                for para in paragraphs
                if isinstance(para, dict) and para.get("order") not in note_orders
            ]
            if isinstance(paragraphs, list)
            else []
        )
        title = _extract_title(title_paragraphs)
        if title:
            order = _extract_title_order(title_paragraphs)
            # 只保存来源坐标；官方正文由对应 PARAGRAPH 唯一保留一次。
            parts.append(f"ContextRef: paragraph order={order}")
        # 表级单位只认原表依据；不再用某道题的 scale 反推整表单位。
        unit = _extract_unit_from_table(table_data if isinstance(table_data, list) else [])
        if unit:
            parts.append(f"Unit: {unit}")
        if _table_has_mixed_units(
            table_data if isinstance(table_data, list) else [],
            questions if isinstance(questions, list) else [],
        ):
            parts.append("Scale: mixed")
        years = _extract_years(table_data if isinstance(table_data, list) else [])
        if years:
            parts.append(f"Years: {', '.join(years)}")

    # 表格转文本
    if isinstance(table_data, list):
        table_text = table_to_text(table_data)
        if table_text:
            parts.append(table_text)

    # 附注只保存来源坐标；官方正文由对应 PARAGRAPH 唯一保留一次。
    notes = _extract_notes(paragraphs if isinstance(paragraphs, list) else [])
    if notes:
        note_orders = _extract_note_orders(paragraphs if isinstance(paragraphs, list) else [])
        parts.append(f"NoteRef: paragraph order={','.join(map(str, sorted(note_orders)))}")

    # Context/Note 是官方段落的带标记副本，不是第二份正文。
    # 所有段落都保留 order，S1 据此独立切片，禁止窗口跨段。
    if isinstance(paragraphs, list):
        sorted_paras = sorted(
            [p for p in paragraphs if isinstance(p, dict)],
            key=operator.itemgetter("order"),
        )
        for para in sorted_paras:
            text = para.get("text", "").strip()
            order = para.get("order")
            if text and isinstance(order, int):
                parts.append(_paragraph_to_text(order, text))

    # 只有元数据没有实际内容时，返回空（避免空输入被误判为有内容）
    result = "\n".join(parts)
    if not result.strip():
        return ""
    # 如果只有元数据坐标，没有实际表格或正文内容，也返回空
    content_lines = [
        line
        for line in parts
        if not line.startswith(("ContextRef:", "Unit:", "Scale:", "Years:", "NoteRef:"))
    ]
    if not content_lines:
        return ""
    return result


def _extract_domain(table_uid: str) -> str:
    """从 table uid 提取子域标识（取前 8 位作为域标签）。"""
    return table_uid.split("-")[0].lower() if "-" in table_uid else table_uid.lower()


def convert_context(context: dict[str, object], *, snapshot_at: datetime) -> SourceDocument:
    """将单个 TAT-QA context 转为 S1 SourceDocument。"""
    table = context.get("table")
    if not isinstance(table, dict):
        raise ValueError("TAT-QA context 缺少 table 字段")
    table_uid = str(table.get("uid") or "").strip()
    if not table_uid:
        raise ValueError("TAT-QA context 缺少 table.uid")
    text = context_to_text(context)
    if not text.strip():
        raise ValueError(f"TAT-QA context 正文为空：{table_uid}")
    provenance = SourceProvenance(
        kind=SourceKind.TATQA_NATIVE,
        # 官方权威源 NExTplusplus/TAT-QA，固定提交 ec12a30c2636（旧 next-tat 链接已 404）。
        source_url=f"https://github.com/NExTplusplus/TAT-QA/blob/ec12a30c26365ff05face6ffc431aaff9cb67c91/dataset_raw/tatqa_dataset_train.json#{table_uid}",
        license="CC-BY-4.0",
        license_verified=True,
        snapshot_at=snapshot_at,
        authorization_ref="TAT-QA official repository README License section (CC BY 4.0): https://github.com/NExTplusplus/TAT-QA",
        classification="public",
        content_sha256=_sha256_text(text),
        source_dataset="TAT-QA",
        native_id=table_uid,
    )
    return SourceDocument(
        doc_id=f"tatqa-{table_uid}",
        text=text,
        domain=_extract_domain(table_uid),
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
    """读取 TAT-QA train.json，转换前 limit 个 context 为 S1 授权 JSONL。"""
    if not source_path.is_file():
        raise FileNotFoundError(f"TAT-QA 源文件不存在：{source_path}")
    with source_path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError("TAT-QA 源文件顶层应为数组")
    if snapshot_at is None:
        snapshot_at = datetime.fromisoformat("2026-10-30T00:00:00+00:00")
    documents: list[SourceDocument] = []
    for context in data[:limit]:
        documents.append(convert_context(context, snapshot_at=snapshot_at))
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with dest_path.open("w", encoding="utf-8") as handle:
        for doc in documents:
            handle.write(json.dumps(doc.model_dump(mode="json"), ensure_ascii=False) + "\n")
    return documents
