"""S2 模型配置解析（需求 85816）：模型接入可替换，不绑定具体模型。

两种配置口径：
- **默认（扁平）**：`OPENKB_S2_LLM_PROFILE` 未设置时，沿用既有扁平变量
  `OPENKB_S2_LLM_*`（BASE_URL/API_KEY/MODEL/TIMEOUT_SECONDS/预算六项等），
  完全向后兼容，现有运行不受影响。
- **Profile（按模型独立配置）**：设置 `OPENKB_S2_LLM_PROFILE=<name>` 后，
  一律读取 `OPENKB_S2_LLM__<name>__*` 变量（如
  `OPENKB_S2_LLM__GLM53__CONTEXT_WINDOW`、`OPENKB_S2_LLM__MMB__MODEL`）。

硬规则（负责人要求 3/5）：
1. Profile 模式**不回落、不继承**任何扁平变量——换模型不得静默沿用其它模型的
   端点、密钥、超时或长度限制/预算参数；
2. 缺项由调用方（provider/budget）抛 `ProviderNotConfigured`，消息列出应配置的
   profile 变量名，明确报错、不静默换模型；
3. 密钥仍只从环境变量读取，不入库、不入码、不打印。

profile 命名约束：`[A-Za-z0-9_]+`（保证环境变量名合法且 shell 友好）。
"""

from __future__ import annotations

import os
import re

#: 选择当前激活 profile 的变量（空/未设置 = 扁平模式）
ENV_PROFILE = "OPENKB_S2_LLM_PROFILE"
#: 扁平变量统一前缀（仅该前缀的变量支持 profile 化）
FLAT_PREFIX = "OPENKB_S2_LLM"

_PROFILE_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")


def current_profile() -> str:
    """当前激活 profile 名；空串表示扁平模式。命名非法立即报错（不静默忽略）。"""
    profile = os.environ.get(ENV_PROFILE, "").strip()
    if profile and not _PROFILE_PATTERN.fullmatch(profile):
        raise ValueError(f"{ENV_PROFILE} 取值非法：{profile!r}（仅允许字母/数字/下划线）")
    return profile


def profile_var(name: str, profile: str | None = None) -> str:
    """把扁平变量名映射为当前 profile 的变量名。

    - 扁平模式（profile 为空）：原样返回；
    - Profile 模式：`OPENKB_S2_LLM_X` → `OPENKB_S2_LLM__<profile>__X`；
    - 非 `OPENKB_S2_LLM_*` 前缀的变量不支持 profile 化（防误用）。
    """
    if not name.startswith(FLAT_PREFIX + "_"):
        raise ValueError(f"非 {FLAT_PREFIX}_* 变量不支持 profile 化：{name}")
    active = current_profile() if profile is None else profile
    if not active:
        return name
    suffix = name[len(FLAT_PREFIX) + 1 :]
    return f"{FLAT_PREFIX}__{active}__{suffix}"


def getenv(name: str) -> str:
    """按当前激活 profile 读取变量值（profile 模式下不回落到扁平变量）。"""
    return os.environ.get(profile_var(name), "").strip()


__all__ = ["ENV_PROFILE", "FLAT_PREFIX", "current_profile", "getenv", "profile_var"]
