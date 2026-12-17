"""FaultyAdapter：返回错误码、超时与非法字段，用于验证降级与 N/A 推导。"""

from __future__ import annotations

# TODO(M1): 覆盖 1001/1004/2001–2004/3001/3002 全部分支。
