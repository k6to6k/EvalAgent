"""保险语料清洗分流：按敏感信息与质量问题分 A/B/C 三类。

A 类：干净可用，直接进入 S1 转换；
B 类：表格/NaN 等质量问题但无敏感信息，可降级使用或人工核对；
C 类：含敏感信息（手机号/身份证/银行卡），严格排除，不进入出题。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

SENSITIVE_PATTERNS = {
    "phone": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "id_card": re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
    "bank_card": re.compile(r"(?<!\d)\d{16,19}(?!\d)"),
}
QUALITY_PATTERNS = {
    "nan": re.compile(r"\bNaN\b"),
    "replacement_char": re.compile(r"�"),
}
TABLE_HEADER_SEPARATOR = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")


@dataclass
class ClassificationResult:
    path: Path
    relative_path: str
    category: str  # "A" / "B" / "C"
    issues: list[str] = field(default_factory=list)
    sensitive_hits: dict[str, int] = field(default_factory=dict)
    sha256: str = ""
    bytes_size: int = 0
    chars: int = 0


def _table_structure_issue(text: str) -> bool:
    """检查 Markdown 表格分隔行与表头列数是否一致。"""
    lines = text.splitlines()
    for i in range(len(lines) - 1):
        header = lines[i].lstrip()
        separator = lines[i + 1].lstrip()
        if not header.startswith("|") or not separator.startswith("|"):
            continue
        if i > 0 and lines[i - 1].lstrip().startswith("|"):
            continue
        if TABLE_HEADER_SEPARATOR.match(separator):
            header_cols = len([c for c in header.split("|") if c.strip()])
            separator_cols = len([c for c in separator.split("|") if c.strip()])
            if header_cols != separator_cols:
                return True
    return False


def classify_file(path: Path, base: Path) -> ClassificationResult:
    text = path.read_text(encoding="utf-8", errors="replace")
    relative = str(path.relative_to(base)).replace("\\", "/")
    sensitive_hits: dict[str, int] = {}
    issues: list[str] = []
    for name, pattern in SENSITIVE_PATTERNS.items():
        hits = len(pattern.findall(text))
        if hits:
            sensitive_hits[name] = hits
            issues.append(f"敏感信息-{name}×{hits}")
    quality_issues = []
    if QUALITY_PATTERNS["nan"].search(text):
        quality_issues.append("含NaN")
    if QUALITY_PATTERNS["replacement_char"].search(text):
        quality_issues.append("含乱码")
    if _table_structure_issue(text):
        quality_issues.append("表格结构异常")
    issues.extend(quality_issues)
    if sensitive_hits:
        category = "C"
    elif quality_issues:
        category = "B"
    else:
        category = "A"
    return ClassificationResult(
        path=path,
        relative_path=relative,
        category=category,
        issues=issues,
        sensitive_hits=sensitive_hits,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        bytes_size=path.stat().st_size,
        chars=len(text),
    )


def classify_corpus(root: Path) -> list[ClassificationResult]:
    """对语料目录全部语料文件执行分类（Markdown 与纯文本）。"""
    paths = sorted(p for p in root.rglob("*") if p.suffix.lower() in (".md", ".txt"))
    return [classify_file(path, root) for path in paths]
