"""JSON/JSONL 安全读写；正式文件只通过同目录原子替换产生。"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import cast

from pydantic import BaseModel

from openkb_eval.datasets.builder.errors import ArtifactWriteError


def read_json(path: Path) -> object:
    """读取一个 JSON 值，由调用方用 Pydantic 校验结构。"""
    with path.open(encoding="utf-8") as handle:
        return cast(object, json.load(handle))


def read_jsonl(path: Path) -> list[object]:
    """逐行读取 JSONL；空行视为输入错误而非静默跳过。"""
    rows: list[object] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                raise ValueError(f"第 {line_number} 行为空")
            try:
                rows.append(cast(object, json.loads(line)))
            except json.JSONDecodeError as exc:
                raise ValueError(f"第 {line_number} 行不是合法 JSON") from exc
    return rows


def _replace_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as handle:
            temporary_name = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except OSError as exc:
        if temporary_name:
            Path(temporary_name).unlink(missing_ok=True)
        raise ArtifactWriteError(f"产物写入失败：{path.name}") from exc


def write_json_atomic(path: Path, model: BaseModel) -> None:
    """以 UTF-8、可读缩进原子写入单个模型。"""
    content = json.dumps(model.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    _replace_bytes(path, content.encode("utf-8"))


def write_jsonl_atomic(path: Path, models: Iterable[BaseModel]) -> None:
    """以一项一行原子写入模型序列，便于逐行 diff。"""
    lines = [
        json.dumps(model.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
        for model in models
    ]
    content = "\n".join(lines) + ("\n" if lines else "")
    _replace_bytes(path, content.encode("utf-8"))
