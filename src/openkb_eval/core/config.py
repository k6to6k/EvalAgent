"""配置加载：文件（YAML）+ 环境变量两级覆盖，环境变量优先。

约定（EC-05）：
  * 令牌只从环境变量读，不写进仓库、不写进报告；
  * 命令行显式参数 > 环境变量 > 配置文件 > 默认值；
  * 未知键不报错，保留在 `extra` 里，便于适配器透传。
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ENV_PREFIX = "OPENKB_EVAL_"


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    """评测器配置。`token` 不参与 repr，避免日志泄漏。"""

    base_url: str = "http://127.0.0.1:8100"
    kb: str = ""
    token: str = field(default="", repr=False)
    probe_version: str = "1.0.0"
    timeout_ms: int = 30000
    report_dir: str = "eval"
    runs_dir: str = "eval/runs"
    bench_dir: str = "benchmarks"
    redact: bool = False
    judge_base_url: str = ""
    judge_model: str = ""
    judge_api_key: str = field(default="", repr=False)
    extra: dict[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------ 构造
    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> Config:
        data = dict(data or {})
        known = {
            "base_url", "kb", "token", "probe_version", "timeout_ms",
            "report_dir", "runs_dir", "bench_dir", "redact",
            "judge_base_url", "judge_model", "judge_api_key",
        }
        kwargs: dict[str, Any] = {}
        for key in known:
            if key in data and data[key] is not None:
                kwargs[key] = data[key]
        if "timeout_ms" in kwargs:
            kwargs["timeout_ms"] = int(kwargs["timeout_ms"])
        if "redact" in kwargs:
            kwargs["redact"] = _as_bool(kwargs["redact"])
        extra = {k: v for k, v in data.items() if k not in known}
        return cls(**kwargs, extra=extra)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Config:
        env = os.environ if environ is None else environ
        data = {
            key: env[ENV_PREFIX + key.upper()]
            for key in (
                "base_url", "kb", "token", "probe_version", "timeout_ms",
                "report_dir", "runs_dir", "bench_dir", "redact",
                "judge_base_url", "judge_model", "judge_api_key",
            )
            if ENV_PREFIX + key.upper() in env
        }
        return cls.from_mapping(data)

    # ------------------------------------------------------------ 合并
    def merge(self, overrides: Mapping[str, Any] | None) -> Config:
        """返回新配置；`overrides` 中非 None 的键覆盖当前值。"""
        data = {**self.__dict__, **{k: v for k, v in (overrides or {}).items() if v is not None}}
        return Config.from_mapping(data)

    def to_dict(self) -> dict[str, Any]:
        out = {k: v for k, v in self.__dict__.items() if k not in {"token", "judge_api_key"}}
        out["token"] = "***" if self.token else ""
        out["judge_api_key"] = "***" if self.judge_api_key else ""
        return out


def load_config(
    path: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> Config:
    """按「默认 → 文件 → 环境变量 → 显式覆盖」的顺序合并配置。"""
    file_data: dict[str, Any] = {}
    if path:
        p = Path(path)
        if p.is_file():
            import yaml  # 延迟导入：只用默认值时不依赖 PyYAML

            loaded = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                raise ValueError(f"配置文件必须是映射：{p}")
            file_data = loaded
    cfg = Config.from_mapping(file_data)
    cfg = cfg.merge(Config.from_env(environ).__dict__)
    return cfg.merge(overrides)
