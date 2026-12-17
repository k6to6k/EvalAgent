"""配置加载：环境变量 + 配置文件两级覆盖，敏感信息只走环境变量或 secret 管理。"""

from __future__ import annotations

# TODO(M1): 实现两级覆盖加载与 .env.example 字段校验（CODE_STYLE EC-05）。
