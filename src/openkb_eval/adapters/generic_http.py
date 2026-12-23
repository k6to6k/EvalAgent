"""HTTPJSONAdapter：用配置连任意 HTTP/JSON 知识库（黑盒/灰盒）。

不是"为每个产品写一个分支"，而是三段可配置的管线：

    请求侧   endpoints.<probe>.{method, path, body, headers}   ← 模板 {question} {query} {k} …
    响应侧   response.{payload_path, answer_paths, chunk_paths, id_keys, …}
    错误侧   HTTP 状态 → 契约错误码；200 里的业务错误 → 逐层抽取 message

任何形态差异都在配置里表达；代码里只有通用默认规则。**不改写用户问题**：
`{question}` / `{query}` 原样代入，一个字符都不动。
"""
from __future__ import annotations

import copy
import json
import os
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin

import httpx

from ..core.errors import (
    AuthFailed,
    InternalFailure,
    InvalidArgument,
    NotSupported,
    ProbeError,
    ProbeTimeout,
    ProtocolViolation,
    http_status_to_error,
)
from ..probes.base import BaseAdapter
from ..probes.capability import PROBE_SET, CapabilityManifest, mode_probes, mode_scopes
from ..probes.transport import RetryPolicy, TimeoutMatrix
from ..probes.types import AuditReport, InjectResult, QueryResult, RetrieveResult, RollbackReport
from .normalize import MappingSpec, ResponseNormalizer


class _RawCaller:
    """不做包络解析的 HTTP 调用器：只负责发请求、判状态、重试。"""

    def __init__(self, *, client: httpx.Client, timeouts: TimeoutMatrix, retry: RetryPolicy,
                 sleep: Callable[[float], None], rng: Any) -> None:
        self.client = client
        self.timeouts = timeouts
        self.retry = retry
        self.sleep = sleep
        self.rng = rng
        self.retry_log: list[dict] = []

    def request(self, probe: str, method: str, url: str, *, body: Any = None,
                headers: dict[str, str] | None = None,
                timeout_ms: int | None = None) -> tuple[httpx.Response, int]:
        """返回 (response, attempts)。可重试错误按策略退避，不可重试立即抛。"""
        timeout_s = (timeout_ms or self.timeouts.for_probe(probe)) / 1000.0
        attempt = 0
        while True:
            try:
                return self._once(probe, method, url, body, headers, timeout_s), attempt + 1
            except ProbeError as exc:
                max_retries = 0 if probe in {"inject", "rollback"} else self.retry.max_retries
                if not (exc.retryable and attempt < max_retries):
                    raise
                delay = self.retry.delay(attempt, self.rng)
                self.retry_log.append({"probe": probe, "attempt": attempt + 1,
                                       "code": exc.code, "delay_s": delay})
                self.sleep(delay)
                attempt += 1

    def _once(self, probe: str, method: str, url: str, body: Any, headers: dict[str, str] | None,
              timeout_s: float) -> httpx.Response:
        try:
            resp = self.client.request(method, url, json=body, headers=headers, timeout=timeout_s)
        except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout, httpx.ConnectTimeout) as exc:
            raise ProbeTimeout(f"{probe} 超时（{int(timeout_s * 1000)}ms）", probe_name=probe,
                               detail={"timeout_ms": int(timeout_s * 1000)},
                               kind="client_timeout") from exc
        except httpx.ConnectError as exc:
            raise InternalFailure(f"{probe} 无法建立连接：{exc}", probe_name=probe,
                                  kind="connect_error") from exc
        except httpx.HTTPError as exc:
            raise InternalFailure(f"{probe} 传输失败：{exc}", probe_name=probe,
                                  kind="transport_error") from exc
        if resp.status_code >= 400:
            raise http_status_to_error(resp.status_code, probe_name=probe, body=resp.text[:500])
        return resp


class HTTPJSONAdapter(BaseAdapter):
    """配置驱动的通用适配器。"""

    name = "httpjson"
    version = "1.0.0"

    def __init__(
        self,
        config: dict,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        token: str | None = None,
        inject_token: str | None = None,
        rng: Any = None,
    ) -> None:
        super().__init__()
        self.config = copy.deepcopy(config)
        self.name = str(self.config.get("name") or "httpjson")
        self.version = str(self.config.get("version") or "1.0.0")
        base_url = str(self.config.get("base_url") or "").strip()
        if not base_url:
            raise InvalidArgument("适配器配置缺少 base_url", probe_name="capability",
                                  detail={"config": "base_url"})
        self.base_url = base_url.rstrip("/")
        # inject 专用令牌（协议 §3.1.1.3）：与普通访问令牌分开，未配置时留空。
        auth_cfg = self.config.get("auth") or {}
        env_name = str(auth_cfg.get("inject_token_env") or "") if isinstance(auth_cfg, dict) else ""
        import os as _os
        self.inject_token = (inject_token
                             or (_os.environ.get(env_name, "") if env_name else "")
                             or "")

        self.endpoints: dict[str, dict] = {
            str(k): dict(v or {}) for k, v in (self.config.get("endpoints") or {}).items()
        }
        if not self.endpoints:
            # 不强制要求 query：不少知识库平台只暴露检索，问答在应用层（另一套鉴权）。
            raise InvalidArgument("适配器配置至少需要一个端点（query 或 retrieve）",
                                  probe_name="capability",
                                  detail={"endpoints": sorted(self.endpoints)})
        self.auth = dict(self.config.get("auth") or {})
        self.static_headers = {str(k): str(v) for k, v in (self.config.get("headers") or {}).items()}
        self.timeouts = _timeouts_from(self.config.get("timeouts"))
        self.retry = _retry_from(self.config.get("retry"))
        self.sampling = _sampling_from(self.config.get("sampling"))
        self.normalizer = ResponseNormalizer(MappingSpec.from_config(self.config.get("response")))
        self._token = token if token is not None else self._resolve_token()
        self._own_client = client is None
        self.client = client or httpx.Client(
            timeout=self.timeouts.query_ms / 1000.0, trust_env=False,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16,
                                keepalive_expiry=30.0))
        import random

        self.caller = _RawCaller(client=self.client, timeouts=self.timeouts, retry=self.retry,
                                 sleep=sleep, rng=rng or random.Random(0))
        self.modes = tuple(self.config.get("modes") or ["blackbox"])
        self.declared_probes = [str(p) for p in (self.config.get("probes") or ["query"])]
        self.declared_scopes = [str(s) for s in (self.config.get("scopes") or [])]
        self.allow_remote_inject = bool((self.config.get("inject") or {}).get("allow_remote", False))
        self.inject_env = str((self.config.get("inject") or {}).get("env") or "test")

    # ------------------------------------------------------------ 令牌
    def _resolve_token(self) -> str:
        env_name = str(self.auth.get("token_env") or "")
        if env_name:
            value = os.environ.get(env_name, "")
            if not value:
                raise AuthFailed(f"环境变量 {env_name} 未设置：拒绝以空令牌调用被测系统",
                                 probe_name="capability", detail={"env": env_name})
            return value
        return str(self.auth.get("token") or "")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   **self.static_headers}
        kind = str(self.auth.get("type") or "none").lower()
        if kind == "bearer" and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        elif kind == "header" and self._token:
            headers[str(self.auth.get("header") or "X-API-Key")] = self._token
        return headers

    def _url(self, path: str) -> str:
        url = urljoin(self.base_url + "/", path.lstrip("/"))
        if str(self.auth.get("type") or "").lower() == "query" and self._token:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{self.auth.get('query_param', 'api_key')}={self._token}"
        return url

    # ------------------------------------------------------------ 能力
    def _fetch_capability(self) -> dict | None:
        """配置了 endpoints.capability 就真 GET 一次：能力声明以被测方为准，不以配置为准。"""
        endpoint = self.endpoints.get("capability")
        if not endpoint:
            return None
        method = str(endpoint.get("method") or "GET").upper()
        path = str(endpoint.get("path") or "/probe/v1/capability")
        try:
            response, _ = self.caller.request("capability", method, self._url(path),
                                              headers=self._headers())
            payload = response.json()
        except ProbeError as exc:
            self.record_defect("capability_unreachable", "capability",
                               f"能力端点不可用：{exc.code} {exc.message}")
            return None
        except Exception as exc:  # noqa: BLE001 - 网络/JSON 异常都退回配置声明
            self.record_defect("capability_unreachable", "capability", f"能力端点不可用：{exc}")
            return None
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict) and "ok" in payload:
            payload = payload["data"]
        return payload if isinstance(payload, dict) else None

    def capability(self, refresh: bool = False) -> CapabilityManifest:
        if self._manifest is not None and not refresh:
            return self._manifest
        remote = self._fetch_capability()
        probes = []
        for probe in self.declared_probes:
            if probe not in PROBE_SET:
                self.record_defect("unknown_probe", "capability", f"配置声明了未知探针 {probe!r}")
                continue
            if probe not in self.endpoints:
                # 声明了却没配端点：不能假装支持
                self.record_defect("declared_without_endpoint", probe,
                                   f"配置声明支持 {probe} 但没有对应 endpoints.{probe}")
                continue
            probes.append(probe)
        audit_scopes = [str(s) for s in (self.endpoints.get("audit", {}).get("scopes") or [])]
        scopes = ([s for s in self.declared_scopes if s in audit_scopes]
                  if audit_scopes else list(self.declared_scopes))
        fields = dict(self.config.get("fields") or {})
        # 参数级能力：配置文件声明 + 远端自述，远端优先（[本仓改动] 以前没读这个键）
        params = dict(self.config.get("params") or {})
        modes = tuple(self.modes)
        if remote is not None:
            remote_probes = [str(p) for p in (remote.get("probes") or []) if str(p) in PROBE_SET]
            unknown = [str(p) for p in (remote.get("probes") or []) if str(p) not in PROBE_SET]
            if unknown:
                self.record_defect("remote_unknown_probe", "capability",
                                   f"被测方声明了未知探针：{unknown}")
            unmapped = [p for p in remote_probes if p not in self.endpoints]
            if unmapped:
                self.record_defect("remote_declares_probe_without_endpoint",
                                   ",".join(unmapped),
                                   f"被测方声明支持但本地没有对应配置端点：{unmapped}")
            if remote_probes:
                probes = [p for p in probes if p in remote_probes]
            remote_raw_scopes = remote.get("scopes")
            if remote_raw_scopes is None:
                remote_raw_scopes = list((remote.get("audit_scopes_detail") or {}).keys())
            remote_scopes = [str(s) for s in (remote_raw_scopes or [])]
            if remote_scopes:
                scopes = ([s for s in scopes if s in remote_scopes]
                          if scopes else remote_scopes)
            if isinstance(remote.get("fields"), dict):
                fields = {**fields, **remote["fields"]}
            if isinstance(remote.get("params"), dict):
                params = {**params, **remote["params"]}
            if remote.get("modes"):
                modes = tuple(str(m) for m in remote["modes"])
        if "refusal" not in fields:
            # 黑盒通常没有原生 refusal 信号；适配器用"空答案 + 话术"判读，策略在 extra 里声明。
            fields["refusal"] = "inferred"
        # 模式硬门：放在远端合并之后——远端可以改 modes，门控必须按**最终**模式算。
        # 声明了但当前模式不允许的探针，从能力清单裁掉并留证（探针层还会再拦一次）。
        effective_mode = str(modes[0]).strip().lower() if modes else ""
        allowed = mode_probes(effective_mode)
        blocked = [p for p in probes if p not in allowed]
        for probe in blocked:
            self.record_defect(
                "probe_not_allowed_by_mode", probe,
                f"模式 {effective_mode} 不允许 {probe}（该模式只允许 {sorted(allowed)}）："
                "已从能力清单裁掉，探针层也会拒绝调用")
        probes = [p for p in probes if p in allowed]
        scopes = mode_scopes(effective_mode, scopes)
        # 参数级能力（acl 三态 / retrieve_filters）只可能来自被测方自述；
        # 以前这里没往上传，导致指标层永远报"未说明 ACL 能力"。
        self._manifest = CapabilityManifest.from_config(
            probes=probes, modes=modes, scopes=scopes, fields=fields,
            params=params or None,
            probe_version=str(remote.get("probe_version") if remote else
                              self.config.get("probe_version") or "1.0.0"), name=self.name,
        )
        self._manifest.extra["credential_env"] = str(self.auth.get("token_env") or "")
        self._manifest.extra["base_url"] = self.base_url
        self._manifest.extra["sampling"] = dict(self.sampling)
        self._manifest.extra["sampling_endpoints"] = sorted(
            probe for probe, ep in self.endpoints.items() if ep.get("sampling"))
        self._manifest.extra["refusal_strategy"] = self.normalizer.refusal_policy()
        self._manifest.extra["capability_source"] = "http" if remote is not None else "config"
        return self._manifest

    # ------------------------------------------------------------ 请求
    def _values(self, **kw: Any) -> dict[str, Any]:
        """模板可用的占位符：调用参数 + 钉死的采样参数（{temperature} / {seed}）。"""
        values = dict(self.sampling)
        values.update(kw)
        return values

    def _body(self, probe: str, values: dict[str, Any]) -> Any:
        endpoint = self.endpoints[probe]
        template = endpoint.get("body")
        if template is None:
            return None
        body = _render(template, values)
        flag = endpoint.get("sampling")
        if flag is True:
            pinned = dict(self.sampling)
        elif isinstance(flag, dict):
            pinned = {**self.sampling, **_sampling_override(flag)}
        else:
            pinned = {}
        if pinned and isinstance(body, dict):
            for key, value in pinned.items():
                body.setdefault(key, value)
        return body

    def _call(self, probe: str, values: dict[str, Any], *,
              extra_headers: dict[str, str] | None = None,
              timeout_ms: int | None = None) -> tuple[Any, int, int]:
        """发一次探针请求，返回 (解析后的 JSON, attempts, elapsed_ms)。"""
        if probe not in self.endpoints:
            self.fail_soft_unsupported(probe, NotSupported(f"{self.name} 未配置 {probe} 端点",
                                                           probe_name=probe))
            raise NotSupported(f"{self.name} 未配置 {probe} 端点", probe_name=probe,
                               detail={"endpoints": sorted(self.endpoints)})
        ep = self.endpoints[probe]
        method = str(ep.get("method") or "POST").upper()
        path = str(ep.get("path") or "")
        headers = {**self._headers(), **{str(k): str(v) for k, v in (ep.get("headers") or {}).items()},
                   **(extra_headers or {})}
        body = self._body(probe, values) if method != "GET" else None
        t0 = time.perf_counter()
        resp, attempts = self.caller.request(probe, method, self._url(path), body=body,
                                             headers=headers, timeout_ms=timeout_ms)
        elapsed = int((time.perf_counter() - t0) * 1000)
        try:
            payload = resp.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise ProtocolViolation(f"{probe} 返回非法 JSON：{exc}", probe_name=probe,
                                    detail={"body_head": resp.text[:200]}, kind="invalid_json") from exc
        if isinstance(payload, dict) and payload.get("ok") is False:
            # 协议包络里的错误码是上游被测方的真实分类（如未知 cleanup_token=1002），
            # 不能一律压成 2003；保留 code/retryable/四要素交给调用方。
            from ..core.errors import envelope_to_error

            raise envelope_to_error(payload, probe_name=probe)
        if isinstance(payload, dict) and (payload.get("success") is False
                                          or payload.get("ok") is False
                                          or payload.get("error") not in (None, "", {})):
            message = self.normalizer.error_message(payload)
            raise InternalFailure(f"{probe} 被测方返回业务错误：{message}", probe_name=probe,
                                  detail={"message": message}, raw=payload, kind="business_error")
        # 协议 §4.2：探针端点的响应是 {ok, data|error, probe_version} 包络。
        # 被测方按协议返回时把 data 交给归一化层，字段路径按 data 内的结构写；
        # 返回裸对象的业务端点（/chat、/search）没有 ok 键，不受影响。
        if isinstance(payload, dict) and "ok" in payload and payload.get("ok") is True:
            data = payload.get("data")
            payload = data if isinstance(data, dict) else {}
        return payload, attempts, elapsed

    # ------------------------------------------------------------ 传输（探针层的底座）
    def invoke(self, probe: str, values: dict[str, Any], *,
               extra_headers: dict[str, str] | None = None,
               timeout_ms: int | None = None) -> tuple[Any, int, int]:
        """发一次探针请求，返回 (payload, attempts, elapsed_ms)。

        **只做传输与错误归一，不做任何语义解释**——校验、归一化、去重、
        模式门控都在 `probes/layer.py`。适配器在本仓等于"可配置的 HTTP 客户端"。
        """
        return self._call(probe, values, extra_headers=extra_headers, timeout_ms=timeout_ms)

    @property
    def probe_layer(self) -> Any:
        """探针层门面（懒加载，避免 adapters ↔ probes 的导入环）。"""
        layer = getattr(self, "_probe_layer", None)
        if layer is None:
            from ..probes.layer import ProbeLayer

            layer = ProbeLayer(self)
            self._probe_layer = layer
        return layer

    @property
    def mode(self) -> str:
        return str(self.modes[0]).strip().lower() if self.modes else ""

    # ------------------------------------------------------------ 探针（委托给探针层）
    def query(self, question: str, *, timeout_ms: int | None = None, trace: bool = False,
              filters: dict | None = None, **kw: Any) -> QueryResult:
        return self.probe_layer.query(question, timeout_ms=timeout_ms, trace=trace,
                                      filters=filters, **kw)

    def retrieve(self, query: str, *, k: int = 10, filters: dict | None = None,
                 timeout_ms: int | None = None, **kw: Any) -> RetrieveResult:
        return self.probe_layer.retrieve(query, k=k, filters=filters,
                                         timeout_ms=timeout_ms, **kw)

    def inject(self, docs: list[dict], label: str, *, auth_token: str | None = None,
               **kw: Any) -> InjectResult:
        return self.probe_layer.inject(docs, label, auth_token=auth_token, **kw)

    def rollback(self, cleanup_token: str, **kw: Any) -> RollbackReport:
        return self.probe_layer.rollback(cleanup_token, **kw)

    def audit(self, scopes: list[str], *, since: str | None = None, page: int = 1,
              page_size: int = 100, target: dict | None = None,
              **kw: Any) -> AuditReport:
        return self.probe_layer.audit(scopes, since=since, page=page,
                                      page_size=page_size, target=target, **kw)

    def close(self) -> None:
        if self._own_client:
            self.client.close()

    # ------------------------------------------------------------ 配置快照
    def describe(self) -> dict:
        reachable, na = self.reachable_metrics()
        return {
            "name": self.name,
            "version": self.version,
            "base_url": self.base_url,
            "endpoints": {k: {"method": v.get("method", "POST"), "path": v.get("path")}
                          for k, v in self.endpoints.items()},
            "capability": self.manifest().to_dict(),
            "reachable_metrics": reachable,
            "na_metrics": na,
            "credential_env": str(self.auth.get("token_env") or ""),
            "sampling": dict(self.sampling),
            "refusal_strategy": self.normalizer.refusal_policy(),
        }


# ---------------------------------------------------------------- 模板与配置
# 采样参数钉死：黑盒默认温度 0 / 种子 42，报告里可复现。端点声明 `sampling: true`
# 才会把这些字段并进 body（对方 API 不认这些字段时不会被塞进请求）。
DEFAULT_SAMPLING: dict[str, Any] = {"temperature": 0.0, "seed": 42}
SAMPLING_KEYS = frozenset({"temperature", "top_p", "top_k", "seed",
                           "presence_penalty", "frequency_penalty", "max_tokens"})


def _sampling_override(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise InvalidArgument("sampling 必须是对象（如 {temperature: 0.0, seed: 42}）",
                              probe_name="capability", detail={"config": "sampling"})
    out: dict[str, Any] = {}
    for key, value in raw.items():
        name = str(key)
        if name not in SAMPLING_KEYS:
            raise InvalidArgument(f"未知的采样参数 {name!r}",
                                  probe_name="capability",
                                  detail={"config": "sampling", "allowed": sorted(SAMPLING_KEYS)})
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidArgument(f"采样参数 {name!r} 必须是数值",
                                  probe_name="capability",
                                  detail={"config": "sampling", "value": repr(value)})
        out[name] = value
    return out


def _sampling_from(raw: Any) -> dict[str, Any]:
    """适配器级采样配置：缺省就是温度 0 / 种子 42。"""
    out = dict(DEFAULT_SAMPLING)
    if raw is not None:
        out.update(_sampling_override(raw))
    return out


def _render(template: Any, values: dict[str, Any]) -> Any:
    """把 `{question}` / `{k}` 代入。整串恰好是占位符时保留原类型（k 要发整数）。"""
    if isinstance(template, dict):
        return {k: _render(v, values) for k, v in template.items()}
    if isinstance(template, list):
        return [_render(v, values) for v in template]
    if not isinstance(template, str):
        return template
    text = template.strip()
    if text.startswith("{") and text.endswith("}") and text.count("{") == 1:
        key = text[1:-1]
        if key in values:
            return values[key]
        return template
    out = template
    for key, value in values.items():
        out = out.replace("{" + key + "}", "" if value is None else str(value))
    return out


def _timeouts_from(raw: Any) -> TimeoutMatrix:
    t = TimeoutMatrix()
    for key, value in (raw or {}).items():
        attr = str(key) if str(key).endswith("_ms") else f"{key}_ms"
        if not hasattr(t, attr):
            raise InvalidArgument(f"未知超时配置键 {key!r}", probe_name="capability",
                                  detail={"config": "timeouts"})
        setattr(t, attr, int(value))
    return t


def _retry_from(raw: Any) -> RetryPolicy:
    raw = raw or {}
    policy = RetryPolicy()
    if "max_retries" in raw:
        policy.max_retries = int(raw["max_retries"])
    if "base_delays" in raw:
        policy.base_delays = tuple(float(x) for x in raw["base_delays"])
    if "jitter" in raw:
        policy.jitter = float(raw["jitter"])
    return policy
