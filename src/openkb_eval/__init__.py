"""OpenKB-Eval 探针侧 SDK：四类探针、通用适配器、一致性套件。

给评测器用的入口只有两个：
  * `adapters`：四类探针的统一接口（白盒 / 灰盒 / 黑盒）；
  * `conformance`：把协议规范变成机器可判定的 L1-01..L1-15。

两者都不依赖被测系统的内部实现——白盒走 `/probe/v1`，黑盒走配置映射。
"""
from .probes.types import (
    AUDIT_SCOPES,
    AuditReport,
    Chunk,
    Citation,
    InjectResult,
    QueryResult,
    RetrieveResult,
    RollbackReport,
)

__version__ = "1.0.0"
PROBE_VERSION = "1.0.0"

__all__ = [
    "AUDIT_SCOPES", "AuditReport", "Chunk", "Citation", "InjectResult", "PROBE_VERSION",
    "QueryResult", "RetrieveResult", "RollbackReport", "__version__",
]
