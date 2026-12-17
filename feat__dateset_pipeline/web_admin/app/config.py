"""应用配置（pydantic-settings）。

环境变量前缀 OPENKB_WEB_，例如 OPENKB_WEB_DATABASE_URL。
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

API_PREFIX = "/api/v1"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OPENKB_WEB_", env_file=".env", extra="ignore")

    app_name: str = Field(default="OpenKB-Eval Web Admin")
    api_prefix: str = Field(default=API_PREFIX)
    database_url: str = Field(
        default="sqlite+aiosqlite:///./openkb_web.db",
        description="开发期 SQLite 默认；生产切 postgresql+asyncpg://",
    )
    db_echo: bool = Field(default=False)
    cors_origins: str = Field(default="*", description="逗号分隔，生产收紧")
    batch_annotate_limit: int = Field(default=200, description="批量标注单次上限（说明书 §7.5）")
    swap_ratio_monthly_cap: float = Field(default=0.2, description="换血比例月度上限（说明书 §7.7）")
    pipeline_root: str = Field(default="", description="受控批次工作目录；只接受其下的 plan/policy 文件")
    evidence_dir: str = Field(default="", description="独立受控证据目录；由部署方配置")
    quotas_file: str = Field(default="", description="独立正式配额 JSON；由部署方配置")
    ledger_path: str = Field(default="", description="正式 S5 SQLite 台账；未配置时只展示管理库")
    gate_workdir: str = Field(default="", description="S5 回执与冻结工件工作目录")
    trust_file: str = Field(default="", description="独立生产信任配置；敏感密钥不入库")
    release_dir: str = Field(default="", description="S5 正式发布目录")
    delivery_enabled: bool = Field(default=False, description="是否允许 HTTP 发起正式交付；仍需 S5 完整签核")


@lru_cache
def get_settings() -> Settings:
    return Settings()
