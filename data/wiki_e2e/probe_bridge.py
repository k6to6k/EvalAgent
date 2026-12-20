"""指标管理服务的探针适配器：把 /probe/v1 的原始包络直接转给执行器。

不重写契约、不做类型转换：执行器通过 AdapterProbeClient 优先调用
``query_envelope`` / ``retrieve_envelope``，所以我们把探针服务返回的
``{ok, data, probe_version}`` 原样交回去，避免引入第二套数据模型。

配置来自环境变量（密钥只走环境变量）：
    WIKI_PROBE_BASE_URL  默认 http://127.0.0.1:8120
    WIKI_PROBE_TOKEN     必填，Bearer 令牌
    WIKI_PROBE_KB        默认 wiki_zh
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping


#: audit_scopes_detail 的规范 scope 名（指标侧只认这几个）
_AUDIT_SCOPES = {
    "corpus_stats", "embedding_version", "extraction",
    "capability", "acl_model", "changelog",
}


def normalize_capability(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """把探针服务的说明性字段收缩成指标侧可校验的形状。

    只做删减与形状对齐，不改任何能力判定：未授权的 audit scope 不声明；
    audit_scopes_detail 的 ``{implemented, authorized}`` 结构换成 scope 列表。
    """
    data = dict(payload)
    detail = data.get("audit_scopes_detail") or {}
    blocks: dict[str, list[str]] = {}
    if isinstance(detail, Mapping):
        for scope, value in detail.items():
            if scope not in _AUDIT_SCOPES:
                continue
            if isinstance(value, Mapping):
                if value.get("implemented") is True and value.get("authorized") is True:
                    blocks[scope] = []
            elif isinstance(value, list):
                blocks[scope] = [str(item) for item in value]
    data["audit_scopes_detail"] = blocks
    manifest = data.get("probe_version_manifest")
    if isinstance(manifest, Mapping):
        # 指标侧只接受字符串版本；服务端这一层是 {probe_version, major, probes} 说明对象。
        version = manifest.get("probe_version")
        if isinstance(version, str) and version.strip():
            data["probe_version_manifest"] = version
        else:
            data.pop("probe_version_manifest", None)
    rule = data.get("stale_sensitive_rule")
    if not isinstance(rule, str) or not rule.strip():
        # 服务端给的是对象说明；指标侧只接受字符串或空值，不能把说明塞进去冒充规则。
        data.pop("stale_sensitive_rule", None)
    return data


#: 接入模式择优顺序：能力越强越靠前；协商没有人工覆盖时按此顺序取第一个可用项。
_MODE_PRIORITY: tuple[str, ...] = ("whitebox", "greybox", "blackbox")


class ProbeHttpClient:
    """四探针的最小 HTTP 客户端；只读，不实现 inject/rollback。

    本类只覆盖 ``query`` / ``retrieve`` / ``audit`` 三个只读探针，任何模式下都不会
    发出 ``inject`` / ``rollback`` 请求——灰盒协商结果与探针使用范围因此天然自洽。
    """

    #: 未经协商时的保守默认（最弱能力）。真实接入模式由 ``create_client`` 依据
    #: ``/probe/v1/capability`` 自报的 ``modes`` 协商后覆盖，禁止在此写死强模式。
    mode: str = "blackbox"

    def __init__(self, base_url: str, token: str, kb: str, timeout_s: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.kb = kb
        self.timeout_s = timeout_s

    # ------------------------------------------------------------ HTTP
    def _call(self, path: str, body: dict[str, Any] | None, timeout_s: float | None) -> Mapping[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "X-OpenKB-KB": self.kb,
            "Content-Type": "application/json",
        }
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers,
            method="POST" if body is not None else "GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s or self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # 业务错误按协议也是 200 包络；这里只在真正 HTTP 失败时抛出。
            raise RuntimeError(f"probe {path} HTTP {exc.code}") from exc

    # ------------------------------------------------------------ 能力
    @property
    def capability(self) -> Mapping[str, Any]:
        envelope = self._call("/probe/v1/capability", None, None)
        if not envelope.get("ok"):
            raise RuntimeError(f"probe capability 失败: {envelope.get('error')}")
        return normalize_capability(envelope["data"])

    # ------------------------------------------------------------ 探针
    def query_envelope(self, question: str, *, timeout_ms: int) -> Mapping[str, Any]:
        return self._call(
            "/probe/v1/query",
            {"question": question, "timeout_ms": int(timeout_ms)},
            int(timeout_ms) / 1000,
        )

    def retrieve_envelope(
        self, query: str, k: int, *, timeout_ms: int, filters: Any = None,
    ) -> Mapping[str, Any]:
        body: dict[str, Any] = {"query": query, "k": int(k), "timeout_ms": int(timeout_ms)}
        if filters is not None:
            body["filters"] = filters
        return self._call("/probe/v1/retrieve", body, int(timeout_ms) / 1000)

    def audit_envelope(self, *, scopes: list[str], since: Any = None, **_: Any) -> Mapping[str, Any]:
        body: dict[str, Any] = {"scopes": list(scopes)}
        if since is not None:
            body["since"] = since
        return self._call("/probe/v1/audit", body, None)

    def close(self) -> None:
        """无长连接，保留接口对齐。"""


def negotiate_mode(modes: Any, explicit: str | None = None) -> str:
    """从被测系统自报的 ``modes`` 里确定本次接入模式。

    Args:
        modes: ``/probe/v1/capability`` 返回的 ``modes`` 列表（被测系统自报能力）。
        explicit: 人工覆盖值（环境变量 ``WIKI_PROBE_MODE``），可为 None/空串。

    Returns:
        协商出的接入模式字符串。

    Raises:
        RuntimeError: ``modes`` 为空、元素非法、覆盖值未被自报，或无法择优时。

    Example:
        negotiate_mode(["greybox"], None)  # -> "greybox"
    """
    if isinstance(modes, str):
        modes = [modes]
    if not isinstance(modes, (list, tuple, set, frozenset)):
        raise RuntimeError(f"能力协商失败：capability.modes 不是列表（got {type(modes).__name__}）")
    declared = [str(item) for item in modes if str(item).strip()]
    illegal = [item for item in declared if item not in _MODE_PRIORITY]
    if illegal:
        raise RuntimeError(f"能力协商失败：capability.modes 含未识别模式 {illegal}（合法值 {list(_MODE_PRIORITY)}）")
    if not declared:
        raise RuntimeError(
            "能力协商失败：被测系统未声明任何接入模式（capability.modes 为空），拒绝猜测模式"
        )
    override = (explicit or "").strip()
    if override:
        if override not in declared:
            raise RuntimeError(
                f"WIKI_PROBE_MODE={override!r} 不在被测系统自报 modes={declared} 内；"
                "拒绝使用未声明模式"
            )
        return override
    for candidate in _MODE_PRIORITY:
        if candidate in declared:
            return candidate
    raise RuntimeError(f"能力协商失败：modes={declared} 中无可择优项")


def create_client() -> ProbeHttpClient:
    """资源清单里的 ``factory``：接入模式由能力协商决定，不硬编码。

    协商顺序（硬约束，不得放宽）：
        1. 带 token 拉 ``/probe/v1/capability``，取被测系统**自报**的 ``modes``；
        2. ``WIKI_PROBE_MODE`` 有值且在该列表内 → 用它（人工覆盖口）；
        3. 否则按 ``whitebox > greybox > blackbox`` 择优；
        4. 列表为空 / 拿不到 capability → 明确抛错，**不做静默兜底**。

    Raises:
        RuntimeError: 缺 token、capability 不可用、modes 为空或覆盖值未被声明。

    Example:
        client = create_client()  # 服务端自报 ["greybox"] → client.mode == "greybox"
    """
    base_url = os.environ.get("WIKI_PROBE_BASE_URL", "http://127.0.0.1:8120")
    token = os.environ.get("WIKI_PROBE_TOKEN", "")
    kb = os.environ.get("WIKI_PROBE_KB", "wiki_zh")
    if not token:
        raise RuntimeError("缺少 WIKI_PROBE_TOKEN（Bearer 令牌只走环境变量）")
    client = ProbeHttpClient(base_url, token, kb)
    # 拿不到 capability 时 capability 属性内部直接抛错，此处不 try/except 兜底。
    capability = client.capability
    modes = capability.get("modes")
    mode = negotiate_mode(modes, os.environ.get("WIKI_PROBE_MODE"))
    # 只读客户端：协商成 greybox/blackbox 时也只发 query/retrieve/audit，无 inject/rollback。
    client.mode = mode
    print(f"[probe_bridge] negotiated mode={mode} from modes={modes}", flush=True)
    return client


def options() -> dict[str, Any]:
    """资源清单里的 ``options_factory``；必须给出真实的隔离检查。"""
    kb_root = Path(os.environ.get("WIKI_KB_ROOT", "data/kb/wiki_zh")).resolve()
    client = ProbeHttpClient(
        os.environ.get("WIKI_PROBE_BASE_URL", "http://127.0.0.1:8120"),
        os.environ.get("WIKI_PROBE_TOKEN", ""),
        os.environ.get("WIKI_PROBE_KB", "wiki_zh"),
    )

    def check_isolation(plan: Any) -> None:
        """评测量与语料不得同源：题目文件不能落在被测语料目录内，语料必须真实可用。"""
        for dataset in plan.datasets:
            for case in dataset.cases:
                source = getattr(case, "source", None)
                if source and Path(str(source)).resolve().is_relative_to(kb_root):
                    raise ValueError(f"题目文件位于被测语料目录内：{source}")
        envelope = client.audit_envelope(scopes=["corpus_stats"])
        if not envelope.get("ok"):
            raise ValueError(f"无法核实被测语料：{envelope.get('error')}")
        stats = envelope["data"].get("corpus_stats") or {}
        if int(stats.get("n_chunks") or stats.get("entries") or 0) <= 0:
            raise ValueError("被测语料为空，不能宣称完成隔离检查")

    return {"check_isolation": check_isolation, "material_origin": "registered_resources"}
