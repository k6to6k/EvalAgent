"""S5 隔离仓单向复制：releases → quarantine。

设计口径（技术方案 v1.2 §7.3）：
- 单向：只从 releases 复制到 quarantine，绝不回写生产目录；
- 只读：quarantine 供 S6 发布链路只读使用，复制后不可变；
- 完整性：逐文件 SHA256 复核，不一致即失败；
- 审计：每次复制生成独立审计记录，含来源、目标、文件清单、哈希、时间；
- 幂等：同一批次重复复制不产生额外目录，但会重新校验并记录。

当前 releases 目录为占位（S5 打包器未实现），本模块提供通用复制能力，
不依赖具体打包格式，只要求源目录存在且为目录。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from openkb_eval.datasets.builder.errors import ArtifactWriteError, ConfigurationError


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _collect_files(source_dir: Path) -> list[Path]:
    """递归收集源目录内全部文件（排除隐藏目录与 __pycache__）。"""
    if not source_dir.is_dir():
        raise ConfigurationError(f"源目录不存在或不是目录：{source_dir}")
    files: list[Path] = []
    for path in sorted(source_dir.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and not any(
            part.startswith(".") for part in path.relative_to(source_dir).parts
        ):
            files.append(path)
    return files


def _write_audit_record(
    audit_dir: Path,
    *,
    source_dir: Path,
    dest_dir: Path,
    files: list[Path],
    operator: str,
) -> Path:
    """生成独立审计记录（JSON），含来源、目标、逐文件哈希、时间。"""
    record = {
        "schema_version": "1.0",
        "operation": "quarantine_copy",
        "source_dir": str(source_dir),
        "dest_dir": str(dest_dir),
        "copied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "operator": operator,
        "file_count": len(files),
        "files": [
            {
                "path": str(path.relative_to(source_dir)),
                "sha256": _sha256_file(path),
                "bytes": path.stat().st_size,
            }
            for path in files
        ],
    }
    audit_dir.mkdir(parents=True, exist_ok=True)
    audit_path = audit_dir / f"quarantine_audit_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    audit_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return audit_path


def copy_to_quarantine(
    source_dir: Path,
    quarantine_root: Path,
    *,
    operator: str,
    allow_overwrite: bool = False,
) -> Path:
    """将 source_dir 单向复制到 quarantine_root/{source_dir.name}/，并做完整性校验。

    返回隔离目录路径。失败抛 ArtifactWriteError 或 ConfigurationError。
    """
    if not operator.strip():
        raise ConfigurationError("operator 不能为空")
    files = _collect_files(source_dir)
    if not files:
        raise ConfigurationError(f"源目录为空，无可复制内容：{source_dir}")

    dest_dir = quarantine_root / source_dir.name
    if dest_dir.exists():
        if not allow_overwrite:
            raise ArtifactWriteError(f"隔离目录已存在，拒绝覆盖：{dest_dir}（如需重复制请显式允许）")
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    # 复制并逐文件复核
    for source_file in files:
        relative = source_file.relative_to(source_dir)
        dest_file = dest_dir / relative
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_file, dest_file)
        if _sha256_file(source_file) != _sha256_file(dest_file):
            raise ArtifactWriteError(f"复制后哈希不一致：{relative}")

    # 生成审计记录（放在隔离目录同级，不污染只读副本）
    audit_dir = quarantine_root / "_audit"
    _write_audit_record(
        audit_dir,
        source_dir=source_dir,
        dest_dir=dest_dir,
        files=files,
        operator=operator,
    )
    return dest_dir


def verify_quarantine(source_dir: Path, quarantine_dir: Path) -> list[str]:
    """复核隔离目录与源目录逐文件 SHA256；返回不符项列表（空即一致）。"""
    source_files = _collect_files(source_dir)
    mismatches: list[str] = []
    for source_file in source_files:
        relative = source_file.relative_to(source_dir)
        dest_file = quarantine_dir / relative
        if not dest_file.is_file():
            mismatches.append(f"缺失文件：{relative}")
            continue
        if _sha256_file(source_file) != _sha256_file(dest_file):
            mismatches.append(f"哈希不符：{relative}")
    return mismatches
