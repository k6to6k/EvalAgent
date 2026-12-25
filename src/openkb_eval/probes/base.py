"""BaseAdapter：四类探针的统一内部接口。

评测逻辑只依赖这个接口，不依赖任何具体产品。四类探针 + 能力协商 + 一致性缺陷登记在这里收口：
  * `capability()` 是**唯一**的能力来源（§5.2.5），其余方法按它决定是发请求还是直接 1004。
  * `inject` / `rollback` / `audit` 默认抛 1004：黑盒被测方没有这些能力是常态，
    默认实现必须诚实，不能"看起来成功"。
  * 写操作（inject/rollback）在基类里就做安全闸门：只允许本地/显式放行的目标，
    且必须显式打开，避免评测器误伤真实生产库。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any
from urllib.parse import urlparse

from ..core.errors import NotSupported, PolicyRejected
from .capability import CapabilityManifest
from .types import (
    AuditReport,
    Chunk,
    InjectResult,
    ProbeCall,
    QueryResult,
    RetrieveResult,
    RollbackReport,
)

LOCAL_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})


def assert_inject_target(base_url: str, *, allow_remote: bool = False) -> str:
    """写操作的落点校验：默认只允许回环地址，远端必须显式放行（防误伤生产库）。"""
    host = (urlparse(base_url).hostname or "").lower()
    if host in LOCAL_HOSTS:
        return host
    if not allow_remote:
        raise PolicyRejected(
            f"拒绝向非本地目标写入：{host!r}。真实生产库或第三方系统需显式 allow_remote_inject=True",
            probe_name="inject", detail={"host": host, "allow_remote": False},
        )
    return host


class BaseAdapter(ABC):
    """四类探针的统一接口。子类至少实现 capability / query / retrieve。"""

    name: str = "base"
    version: str = "0.1.0"
    modes: tuple[str, ...] = ()
    supports_inject: bool = False

    def __init__(self) -> None:
        self._manifest: CapabilityManifest | None = None
        self._defects: list[dict] = []
        self.calls: list[ProbeCall] = []

    # ------------------------------------------------------------ 能力
    @abstractmethod
    def capability(self, refresh: bool = False) -> CapabilityManifest:
        """返回（并缓存）能力清单。启动期一次性探测，不计入主流程耗时。"""

    def manifest(self) -> CapabilityManifest:
        return self._manifest or self.capability()

    def supports(self, probe: str) -> bool:
        return self.manifest().supports(probe)

    def reachable_metrics(self) -> tuple[list[str], dict[str, str]]:
        return self.manifest().metrics()

    # ------------------------------------------------------------ 四类探针
    @abstractmethod
    def query(self, question: str, *, timeout_ms: int | None = None, trace: bool = False,
              filters: dict | None = None, **kw: Any) -> QueryResult:
        """问答探针。拒答是正常业务结果，**不得**转成异常。"""

    @abstractmethod
    def retrieve(self, query: str, *, k: int = 10, filters: dict | None = None,
                 timeout_ms: int | None = None, **kw: Any) -> RetrieveResult:
        """检索探针。chunks 按分数降序、不超过 k（去重后），不得混入生成内容。"""

    def inject(self, docs: list[dict], label: str, *, auth_token: str | None = None,
               **kw: Any) -> InjectResult:
        raise NotSupported(f"{self.name} 未实现 inject 探针（能力清单未声明）", probe_name="inject")

    def rollback(self, cleanup_token: str, **kw: Any) -> RollbackReport:
        raise NotSupported(f"{self.name} 未实现 rollback 探针（能力清单未声明）",
                          probe_name="rollback")

    def audit(self, scopes: list[str], *, since: str | None = None, **kw: Any) -> AuditReport:
        raise NotSupported(f"{self.name} 未实现 audit 探针（能力清单未声明）", probe_name="audit")

    # ------------------------------------------------------------ 一致性缺陷
    def record_defect(self, kind: str, probe: str, note: str, **extra: Any) -> None:
        """登记协议一致性缺陷：声明支持却实际不支持、结构对不上、字段缺失等。"""
        entry = {"kind": kind, "probe": probe, "note": note, **extra}
        if entry not in self._defects:
            self._defects.append(entry)

    def record_defects(self, defects: list[dict], probe: str) -> None:
        for d in defects:
            self.record_defect(str(d.get("kind", "unspecified")), probe,
                               str(d.get("note", "")), **{k: v for k, v in d.items()
                                                          if k not in {"kind", "note"}})

    def defects(self) -> list[dict]:
        return list(self._defects) + list(self.manifest().consistency_defects())

    def fail_soft_unsupported(self, probe: str, exc: NotSupported) -> None:
        """声明支持但实际返回 1004 → 这是**协议一致性缺陷**，必须留证（不是评测失败）。"""
        if self.supports(probe):
            self.record_defect("declared_but_not_supported", probe,
                               f"capability 声明支持 {probe}，实际返回 1004：{exc.message}")

    # ------------------------------------------------------------ 观测 / 生命周期
    def _record(self, probe: str, ok: bool, latency_ms: int, *, attempts: int = 1,
                code: int | None = None, request_id: str = "", note: str = "") -> None:
        self.calls.append(ProbeCall(probe=probe, ok=ok, latency_ms=latency_ms, attempts=attempts,
                                    code=code, request_id=request_id, note=note))

    def stats(self) -> dict:
        by_probe: dict[str, dict] = {}
        for call in self.calls:
            slot = by_probe.setdefault(call.probe, {"calls": 0, "failures": 0, "latency_ms": []})
            slot["calls"] += 1
            slot["failures"] += 0 if call.ok else 1
            slot["latency_ms"].append(call.latency_ms)
        for slot in by_probe.values():
            lat = sorted(slot.pop("latency_ms"))
            slot["p95_latency_ms"] = lat[min(len(lat) - 1, int(round(0.95 * (len(lat) - 1))))] if lat else 0
        return {"adapter": self.name, "calls": len(self.calls), "by_probe": by_probe,
                "defects": len(self._defects)}

    def close(self) -> None:
        """释放连接池。默认无操作。"""
        return None

    def __enter__(self) -> BaseAdapter:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------ 便捷
    def retrieve_docs(self, query: str, k: int = 10, **kw: Any) -> list[Chunk]:
        return self.retrieve(query, k=k, **kw).dedup_by_doc().chunks
