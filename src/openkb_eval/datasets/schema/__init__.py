"""评测集 JSON Schema（骨架）。

规划：12 类数据集各一份 schema，覆盖题面、gold、qrels、语料指纹、许可字段。
当前校验由 `datasets/validator.py` 手写完成（schema/可达/防泄漏/去重四道），
schema 文件落地后再切换到统一校验。

状态：0.1.0 未实现。
"""
from __future__ import annotations

from pathlib import Path

SCHEMA_DIR = Path(__file__).parent


def load(name: str) -> dict:
    """按名字加载 schema（如 `retrieval` / `qa` / `security`）。"""
    raise NotImplementedError("datasets.schema.load 尚未实现，见 ROADMAP.md")


def validate(document: dict, name: str) -> list[str]:
    """返回错误列表；空列表表示通过。"""
    raise NotImplementedError("datasets.schema.validate 尚未实现，见 ROADMAP.md")
