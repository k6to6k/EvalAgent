"""评测集版本化：semver 解析、兼容性判断与 changelog 校验。

规则：破坏性变更（删题、改 gold、改口径）必须升 major；加题升 minor；
只改文档或修正错别字升 patch。数据集目录里的 `manifest.json` 记 `version`，
发布前用 `require_changelog` 确认对应版本在 `CHANGELOG.md` 里有条目。
"""
from __future__ import annotations

import re
from pathlib import Path

_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def parse(version: str) -> tuple[int, int, int]:
    m = _SEMVER.match(str(version).strip())
    if not m:
        raise ValueError(f"不是合法的 semver：{version!r}（要求 X.Y.Z）")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def format(parts: tuple[int, int, int]) -> str:
    return ".".join(str(int(p)) for p in parts)


def bump(version: str, part: str = "patch") -> str:
    major, minor, patch = parse(version)
    if part == "major":
        return format((major + 1, 0, 0))
    if part == "minor":
        return format((major, minor + 1, 0))
    if part == "patch":
        return format((major, minor, patch + 1))
    raise ValueError(f"未知的版本段：{part!r}（major/minor/patch）")


def is_compatible(old: str, new: str) -> bool:
    """同一 major 视为可比；跨 major 的指标不能直接对比。"""
    return parse(old)[0] == parse(new)[0]


def require_changelog(changelog: str | Path, version: str) -> bool:
    """`CHANGELOG.md` 中是否有该版本的标题（如 `## [1.2.0]`）。"""
    p = Path(changelog)
    if not p.is_file():
        raise FileNotFoundError(f"找不到 changelog：{p}")
    text = p.read_text(encoding="utf-8")
    return re.search(rf"^##\s*\[?{re.escape(version)}\]?", text, flags=re.MULTILINE) is not None
