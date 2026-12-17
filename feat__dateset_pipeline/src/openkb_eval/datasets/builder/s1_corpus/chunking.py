"""可替换的切片、指纹与近重复接口；首批只实现精确去重。

表格感知切片：正文中若含 [TABLE_START]/[TABLE_END] 标记，
表格整体作为一个切片，不参与滑窗拆分，避免表头与数据行分离。
"""

from __future__ import annotations

import hashlib
import re
from typing import Protocol

from openkb_eval.datasets.builder.errors import ConfigurationError

TABLE_START = "[TABLE_START]"
TABLE_END = "[TABLE_END]"
_TABLE_BLOCK = re.compile(
    re.escape(TABLE_START) + r".*?" + re.escape(TABLE_END),
    re.DOTALL,
)
_PARAGRAPH_BLOCK = re.compile(r"\[PARAGRAPH order=\d+\]\n.*?\n\[/PARAGRAPH\]", re.DOTALL)


def sha256_text(text: str) -> str:
    """正文 UTF-8 字节的 SHA256。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class NearDeduplicator(Protocol):
    """近重复检测扩展点；xxhash 等精确指纹不满足这个语义。"""

    def is_near_duplicate(self, text: str, previous_texts: list[str]) -> bool:
        """判断文本是否与此前切片近似重复。"""
        ...


def whitespace_tokens(text: str) -> list[str]:
    """显式 whitespace.v1 分词；只用于样例，不宣称适合中文生产。"""
    return text.split()


def sliding_windows(tokens: list[str], size: int, overlap: int) -> list[tuple[int, int]]:
    """生成 token 闭开区间，末片不足 size 时保留一个有效短窗。

    修复：末片即使 end-start <= overlap 也保留（原来直接 break 会吞掉文档尾部词）。
    只当末片完全为空（end == start）或与上一片完全重合时才停止。
    """
    if size <= 0 or overlap < 0 or overlap >= size:
        raise ConfigurationError("切片窗口必须满足 size > 0 且 0 <= overlap < size")
    if not tokens:
        return []
    windows: list[tuple[int, int]] = []
    step = size - overlap
    for start in range(0, len(tokens), step):
        end = min(start + size, len(tokens))
        # 末片与上一片完全重合（end - start <= overlap 且非首片）时停止；
        # 否则即使末片短于 overlap 也保留，避免尾部词被吞。
        if end - start <= overlap and windows and end == len(tokens):
            # 若末片完全包含于上一片（重合），则跳过；否则保留为短窗。
            prev_start, prev_end = windows[-1]
            if start < prev_end:
                break
        windows.append((start, end))
        if end == len(tokens):
            break
    return windows


def split_table_blocks(text: str) -> list[tuple[str, bool]]:
    """按表格/官方段落边界拆分，窗口不得跨官方 paragraphs[].order。

    带 PARAGRAPH 标记的块与普通文本一样交给滑窗，但每个块独立切分；
    表格仍以 is_table=True 整体保留。没有标记的 FinQA/合成输入行为不变。
    """
    segments: list[tuple[str, bool]] = []
    cursor = 0
    boundaries = sorted(
        [*_TABLE_BLOCK.finditer(text), *_PARAGRAPH_BLOCK.finditer(text)],
        key=lambda match: match.start(),
    )
    for match in boundaries:
        before = text[cursor : match.start()].strip()
        if before:
            segments.append((before, False))
        segments.append((match.group(0).strip(), match.re is _TABLE_BLOCK))
        cursor = match.end()
    tail = text[cursor:].strip()
    if tail:
        segments.append((tail, False))
    if not segments:
        stripped = text.strip()
        if stripped:
            segments.append((stripped, False))
    return segments


def merge_table_context(
    segments: list[tuple[str, bool]],
    *,
    max_context_tokens: int = 32,
) -> list[tuple[str, bool]]:
    """把表格块前后的短引导段/紧随段并入表格块，作为表格关联上下文。

    祖堃复核 SEED-000002：表格的引导段与紧随正文段若过短，
    会被独立质量门误杀，导致表格失去上下文（只消费表格、全文覆盖不足）。
    这里将 token 数 ≤ max_context_tokens 的相邻非表格段并入表格块；
    较长的正文段仍独立滑窗，不改变长文档的切片行为。
    """
    merged: list[tuple[str, bool]] = []
    i = 0
    while i < len(segments):
        text, is_table = segments[i]
        if not is_table:
            merged.append((text, False))
            i += 1
            continue
        # 表格块：尝试并入前驱短引导段与后继短紧随段
        prefix = ""
        suffix = ""
        # 短引导/紧随段可并入表格；有官方 order 的完整段落独立保留，
        # 防止被并入表格后丢失段落边界或形成另一份正文副本。
        if merged and not merged[-1][1] and not merged[-1][0].startswith("[PARAGRAPH order="):
            prev_text, _ = merged[-1]
            if len(whitespace_tokens(prev_text)) <= max_context_tokens:
                prefix = merged.pop()[0]
        if (
            i + 1 < len(segments)
            and not segments[i + 1][1]
            and not segments[i + 1][0].startswith("[PARAGRAPH order=")
        ):
            next_text = segments[i + 1][0]
            if len(whitespace_tokens(next_text)) <= max_context_tokens:
                suffix = next_text
                i += 1
        combined = "\n".join(part for part in (prefix, text, suffix) if part)
        merged.append((combined, True))
        i += 1
    return merged
