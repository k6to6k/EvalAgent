"""S1 YAML 配置加载；相对路径以仓库根目录为基准，不依赖调用者 cwd。"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import ValidationError

from openkb_eval.datasets.builder.errors import BatchStateError, ConfigurationError
from openkb_eval.datasets.builder.s1_corpus.models import PipelineConfig


def load_pipeline_config(
    config_path: Path, repo_root: Path, batch_id: str | None = None
) -> PipelineConfig:
    """读取一份普通 YAML 映射，禁用 Python 对象构造与未知字段。"""
    if not config_path.is_file():
        raise ConfigurationError(f"S1 配置文件不存在：{config_path}")
    if not repo_root.is_dir():
        raise ConfigurationError("仓库根目录不存在")
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigurationError("S1 YAML 无法读取或格式错误") from exc
    if not isinstance(raw, dict):
        raise ConfigurationError("S1 YAML 顶层必须是字段映射")
    unknown = set(raw) - set(PipelineConfig.model_fields) - {"schema_version"}
    if unknown:
        raise ConfigurationError(f"S1 配置含未知字段：{', '.join(sorted(unknown))}")
    payload = dict(raw)
    payload.pop("schema_version", None)
    if batch_id is not None:
        payload["batch_id"] = batch_id
    if "data_root" in payload:
        data_root = Path(payload["data_root"])
        payload["data_root"] = data_root if data_root.is_absolute() else repo_root / data_root
    try:
        return PipelineConfig.model_validate(payload)
    except (ValidationError, BatchStateError) as exc:
        raise ConfigurationError("S1 配置字段未通过校验") from exc
