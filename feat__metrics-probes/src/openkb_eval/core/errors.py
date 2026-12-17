"""统一异常层级：按 core / probes / adapters / evolve / report 分模块派生。"""

from __future__ import annotations

# TODO(M1): 实现 OpenKBError 基类与各层派生异常；对外异常须携带模块名、trace_id、时间戳与错误码（CODE_STYLE EC-03）。
