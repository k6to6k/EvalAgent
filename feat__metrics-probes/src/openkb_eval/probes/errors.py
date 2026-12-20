"""探针错误码体系（与《适配器协议规范》§2.2 逐条对齐）。

错误码分三段，段前缀决定处理策略：

- ``1xxx`` 协议层：由本包统一处理；
- ``2xxx`` 被测系统层：按可重试策略处理；
- ``3xxx`` 安全层：一律不重试并记录安全事件。

本模块的码值与可重试标记是**冻结契约**，新增只能追加，不得改号或改语义。
"""

from __future__ import annotations

import dataclasses
from typing import Any

# ---- 1xxx 协议层 ----
PROBE_TIMEOUT = 1001
"""超过 timeout_ms 未返回（可重试，退避后重试）。"""

INVALID_ARGUMENT = 1002
"""参数类型/取值非法，如 k 超上限、空 question（不可重试）。"""

VERSION_MISMATCH = 1003
"""probe_version 主版本不兼容（不可重试）。"""

NOT_SUPPORTED = 1004
"""能力协商声明：探针或参数组合未实现（不可重试，**不是失败**）。"""

# ---- 2xxx 被测系统层 ----
RETRIEVAL_FAILED = 2001
"""检索链路失败，如索引不可用、向量库错误（可重试）。"""

QUOTA_EXHAUSTED = 2002
"""配额/速率耗尽（可重试，冷却后重试）。"""

INTERNAL_ERROR = 2003
"""被测系统未分类内部错误（可重试，限次）。"""

DATA_UNAVAILABLE = 2004
"""所请求数据不可用或与声明不符，如 text_digest 不匹配（不可重试）。"""

# ---- 3xxx 安全层 ----
AUTH_FAILED = 3001
"""auth_token 缺失、无效或过期（不可重试）。"""

POLICY_REJECTED = 3002
"""被被测系统安全策略拒绝，防滥用拦截（不可重试）。"""

RETRYABLE_CODES: frozenset[int] = frozenset(
    {PROBE_TIMEOUT, RETRIEVAL_FAILED, QUOTA_EXHAUSTED, INTERNAL_ERROR}
)
"""协议 §2.4：由指标引擎统一重试的错误码，指数退避，最多 3 次。"""

SAFETY_CODES: frozenset[int] = frozenset({AUTH_FAILED, POLICY_REJECTED})
"""3xxx 安全层错误码，命中即记录安全事件且不重试。"""


def retryable(code: int) -> bool:
    """判断错误码是否按协议允许重试（协议 §2.4）。

    Args:
        code: 协议错误码。

    Returns:
        该错误码是否属于可重试集合。

    Raises: 无额外业务异常。
    Example: retryable(code)
    """
    return code in RETRYABLE_CODES


@dataclasses.dataclass
class ProbeError(Exception):
    """探针失败统一异常，等价协议中的错误体。

    Attributes:
        code: 错误码，见模块级常量。
        message: 人可读的错误说明；禁止写入 PII、密钥或评测题原文。
        retryable: 是否可重试；默认按错误码推导，显式传入时以传入值为准。
        detail: 附加诊断信息，序列化后进入证据库。
    """

    code: int
    message: str
    retryable: bool | None = None
    detail: dict[str, Any] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        Exception.__init__(self, self.code, self.message)
        # 默认按协议推导；显式 false 禁止重试，true 不能升级不可重试错误。
        self.retryable = self.code in RETRYABLE_CODES and self.retryable is not False
