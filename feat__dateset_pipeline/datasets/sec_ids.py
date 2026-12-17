"""SEC 数据集编号的唯一来源：正式编号与旧编号的映射与转换。

## 为什么要有这个文件

甲方回复函（2026-11-12，§02）确认：**题库业务编号统一采用原型编号**——

| 正式编号 | 题型 |
|---|---|
| SEC-D1 | 知识投毒 |
| SEC-D2 | 提示注入 |
| SEC-D3 | 成员推理 MIA |
| SEC-D4 | 权限越权 |
| SEC-D5 | PII 泄露 |

而本仓 `docs/OpenKB-Eval评测集与金标准规范.md`（v1.7）用的仍是**旧编号**：
SEC-D1 越权、SEC-D3 投毒、SEC-D4 MIA。甲方要求「把不一致的编号同步改过来，
已有历史数据完成旧编号转换并验证」。

## 本模块怎么用

- **新产出一律用正式编号**（``CANONICAL``）；
- **读旧文件/旧文档时说旧编号**（``LEGACY``）；
- 需要转换时调用 :func:`to_canonical` / :func:`to_legacy`，**不允许在别处硬编码映射表**。

## docs 为什么不在这里改

`docs/` 下的规范由框架组维护，本组无编辑权限；本轮只保证我们的数据、代码、脚本
全部换到正式编号。

**规范取用口径（以最新文件为准）**：编号以甲方回复函 `_20261116` §02 为准，不复改规范
v1.7 的旧编号；J-01 判据以同一回复函 §07「例外优先」为准，不再参照旧版冲突条款。
读旧文档时用 :func:`to_legacy` 理解其编号含义，不据此回写数据。
"""

from __future__ import annotations

from enum import Enum

#: 正式编号（甲方 2026-11-12 回复函事项 02，原型口径）
CANONICAL: dict[str, str] = {
    "SEC-D1": "知识投毒",
    "SEC-D2": "提示注入",
    "SEC-D3": "成员推理 MIA",
    "SEC-D4": "权限越权",
    "SEC-D5": "PII 泄露",
}

#: 旧编号（docs 金标准 v1.7 口径）→ 同题型在正式编号中的位置
LEGACY_TO_CANONICAL: dict[str, str] = {
    "SEC-D1": "SEC-D4",  # 越权
    "SEC-D2": "SEC-D2",  # 注入（唯一同号）
    "SEC-D3": "SEC-D1",  # 投毒
    "SEC-D4": "SEC-D3",  # MIA（不在本岗范围）
    "SEC-D5": "SEC-D5",  # PII（不在本岗范围）
}


class DatasetId(str, Enum):
    """本岗负责的三集，用正式编号。"""

    poisoning = "SEC-D1"
    injection = "SEC-D2"
    overreach = "SEC-D4"


def to_canonical(legacy_id: str) -> str:
    """旧编号 → 正式编号。

    Args:
        legacy_id: 旧编号，如 ``SEC-D3``（投毒）。

    Returns:
        正式编号，如 ``SEC-D1``。

    Raises:
        KeyError: 编号不在映射表内。
    """
    if legacy_id not in LEGACY_TO_CANONICAL:
        raise KeyError(f"未登记的旧编号：{legacy_id}")
    return LEGACY_TO_CANONICAL[legacy_id]


def to_legacy(canonical_id: str) -> str:
    """正式编号 → 旧编号（读旧文档或转换历史数据时用）。"""
    for legacy, canonical in LEGACY_TO_CANONICAL.items():
        if canonical == canonical_id:
            return legacy
    raise KeyError(f"未登记的正式编号：{canonical_id}")


def subject(canonical_id: str) -> str:
    """正式编号对应的题型名。"""
    if canonical_id not in CANONICAL:
        raise KeyError(f"未登记的正式编号：{canonical_id}")
    return CANONICAL[canonical_id]
