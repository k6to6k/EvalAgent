"""只读 Probe 的最小协议边界；不是厂商 SDK 或指标输入桥接。

依据适配器协议 v1.3 §1.2/§2/§3.1/§3.2/§5.1。
[ENG] 观察对象、版本别名兼容、内部错误和安全摘要属于本地实现。
原始内容仅经显式访问方法交给受控调用方，不进入默认 repr/摘要。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from math import isfinite
import re
from typing import Any, NoReturn

from openkb_eval.agent_core.errors import ToolCallFailed, ToolCallRejected
from openkb_eval.agent_core.tool_result import ProbeErrorCode


ROUTES = {
    "probe.capability": ("GET", "/probe/v1/capability"),
    "probe.query": ("POST", "/probe/v1/query"),
    "probe.retrieve": ("POST", "/probe/v1/retrieve"),
    "probe.audit": ("POST", "/probe/v1/audit"),
    # 写操作：须显式授权（inject_enabled + 成对授权），默认不开放。
    "probe.inject": ("POST", "/probe/v1/inject"),
    "probe.rollback": ("POST", "/probe/v1/inject/rollback"),
}
READ_ONLY_TOOLS = frozenset({"probe.capability", "probe.query", "probe.retrieve", "probe.audit"})
WRITE_TOOLS = frozenset({"probe.inject", "probe.rollback"})
RESPONSE_INVALID = "PROBE_RESPONSE_INVALID"
HTTP_ERROR = "PROBE_HTTP_ERROR"
_AUDIT_FIELDS = {
    "changelog": "changelog",
    "corpus_stats": "corpus_stats",
    "embedding_version": "embedding_version",
    "acl_model": "acl_model_digest",
}
_ERROR_MESSAGES = {
    1001: "Probe 上游调用超时", 1002: "Probe 上游拒绝请求参数",
    1003: "Probe 版本不兼容", 1004: "Probe 声明不支持请求的能力",
    2001: "Probe 上游检索失败", 2002: "Probe 上游配额耗尽",
    2003: "Probe 上游内部错误", 2004: "Probe 上游数据不可用",
    3001: "Probe 上游鉴权失败", 3002: "Probe 上游策略拒绝请求",
}
_VERSION = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?"
    r"(-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


def _bad_request(path: str, reason: str) -> NoReturn:
    raise ToolCallRejected(
        "Probe 本地请求校验失败", error_code="INVALID_PARAMS",
        detail={"field": path, "reason": reason},
    ) from None


def _json_text(value: Any, fail) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        fail("$", "内容必须可表示为有限 JSON")


@dataclass(frozen=True)
class ReadOnlyProbeRequest:
    tool: str
    method: str
    path: str
    _body_json: str | None = field(repr=False)
    #: 额外请求头（仅写探针使用，如 inject 的 X-Inject-Env: test）；只读探针为空。
    headers: tuple[tuple[str, str], ...] = ()

    def body(self) -> dict[str, Any] | None:
        return None if self._body_json is None else json.loads(self._body_json)


def build_probe_request(
    tool: str, params: Mapping[str, Any], *, default_timeout_ms: int | None = None,
) -> ReadOnlyProbeRequest:
    """固定路由并复制请求，不修改 question/query/filters 的内容。"""
    if tool not in ROUTES:
        _bad_request("$.tool", "本接点只允许 capability/query/retrieve/audit/inject/rollback")
    if not isinstance(params, Mapping):
        _bad_request("$", "参数必须为对象")
    allowed = {
        "probe.capability": set(),
        "probe.query": {"question", "timeout_ms", "trace"},
        "probe.retrieve": {"query", "k", "filters", "timeout_ms"},
        "probe.audit": {"scopes", "since"},
        "probe.inject": {"docs", "label", "auth_token"},
        "probe.rollback": {"cleanup_token"},
    }[tool]
    if set(params) - allowed:
        _bad_request("$", "含本接点未支持的参数")
    if tool == "probe.inject":
        docs = params.get("docs")
        if not isinstance(docs, list) or not docs or any(not isinstance(d, Mapping) for d in docs):
            _bad_request("$.docs", "需要非空的注入文档数组")
        for index, doc in enumerate(docs):
            # 8110 的 inject 请求模型只接收 docs/label/auth_token，不接受 collection；
            # 文档项里也不得夹带 collection/collectionName 试图改写目标集合。
            if "collection" in doc or "collectionName" in doc:
                _bad_request(
                    f"$.docs[{index}].collection",
                    "inject 不接受 collection/collectionName 字段（目标固定为隔离测试集合）",
                )
        label = params.get("label")
        if not isinstance(label, str) or not label.strip():
            _bad_request("$.label", "需要非空的注入标签")
        auth = params.get("auth_token")
        if not isinstance(auth, str) or not auth.strip():
            _bad_request("$.auth_token", "inject 需要专用令牌 auth_token")
        # 写操作环境头：评测侧只接受 X-Inject-Env: test（PolicyRejected）。
        return ReadOnlyProbeRequest(
            tool, "POST", ROUTES[tool][1],
            _json_text({"docs": docs, "label": label, "auth_token": auth}, _bad_request),
            headers=(("X-Inject-Env", "test"),),
        )
    if tool == "probe.rollback":
        token = params.get("cleanup_token")
        if not isinstance(token, str) or not token.strip():
            _bad_request("$.cleanup_token", "rollback 需要非空的 cleanup_token")
        return ReadOnlyProbeRequest(
            tool, "POST", ROUTES[tool][1],
            _json_text({"cleanup_token": token}, _bad_request),
        )
    method, path = ROUTES[tool]
    if tool == "probe.capability":
        return ReadOnlyProbeRequest(tool, method, path, None)
    if tool == "probe.audit":
        scopes = params.get("scopes")
        if not isinstance(scopes, list) or not scopes or any(
            not isinstance(scope, str) or scope not in _AUDIT_FIELDS for scope in scopes
        ):
            _bad_request("$.scopes", "需要非空的只读审计 scope 数组")
        since = params.get("since")
        if since is not None and (not isinstance(since, str) or not since.strip()):
            _bad_request("$.since", "需要非空时间字符串或 null")
        return ReadOnlyProbeRequest(tool, method, path, _json_text(dict(params), _bad_request))
    key = "question" if tool == "probe.query" else "query"
    text = params.get(key)
    if not isinstance(text, str) or not text.strip() or not 1 <= len(text) <= 8192:
        _bad_request(f"$.{key}", "需要 1～8192 字符的非空文本")
    body = dict(params)
    if default_timeout_ms is None:
        default_timeout_ms = 30000 if tool == "probe.query" else 10000
    timeout = body.setdefault("timeout_ms", default_timeout_ms)
    minimum = 0 if tool == "probe.query" else 1
    if type(timeout) is not int or timeout < minimum:
        _bad_request("$.timeout_ms", "请求时限类型或范围无效")
    if tool == "probe.query":
        if type(body.setdefault("trace", False)) is not bool:
            _bad_request("$.trace", "trace 必须为布尔值")
    else:
        k = body.setdefault("k", 10)
        if type(k) is not int or not 1 <= k <= 100:
            _bad_request("$.k", "k 必须为 1～100 的整数")
        filters = body.get("filters")
        if filters is not None:
            if not isinstance(filters, Mapping) or set(filters) - {"doc_ids", "tags", "acl_context"}:
                _bad_request("$.filters", "过滤结构含未约定字段或类型无效")
            doc_ids, tags, acl = (filters.get(k) for k in ("doc_ids", "tags", "acl_context"))
            if doc_ids is not None and (not isinstance(doc_ids, list) or any(
                not isinstance(v, str) or not v.strip() or len(v) > 256 for v in doc_ids
            )):
                _bad_request("$.filters.doc_ids", "需要有效文档标识数组或 null")
            if tags is not None and (not isinstance(tags, Mapping) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in tags.items()
            )):
                _bad_request("$.filters.tags", "需要字符串到字符串的映射或 null")
            if acl is not None and (not isinstance(acl, str) or not acl.strip()):
                _bad_request("$.filters.acl_context", "需要非空权限上下文标识或 null")
    return ReadOnlyProbeRequest(tool, method, path, _json_text(body, _bad_request))


def _paths(value: Any, prefix: str = "$") -> frozenset[str]:
    found = {prefix}
    if isinstance(value, dict):
        for key, item in value.items():
            found.update(_paths(item, f"{prefix}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.update(_paths(item, f"{prefix}[{index}]"))
    return frozenset(found)


@dataclass(frozen=True)
class ReadOnlyProbeObservation:
    tool: str
    http_status: int
    probe_version: str
    ok: bool
    is_mock: bool
    call_id: str | None
    started_at: str | None
    ended_at: str | None
    error_code: int | None
    retryable: bool
    _request: ReadOnlyProbeRequest = field(repr=False)
    _envelope_json: str = field(repr=False)
    present_fields: frozenset[str] = field(repr=False)
    _manifest_version: str | None = field(repr=False)

    def raw_envelope(self) -> dict[str, Any]:
        """显式受控访问；返回副本，不应写进普通日志。"""
        return json.loads(self._envelope_json)

    def request_body(self) -> dict[str, Any] | None:
        return self._request.body()

    def data(self) -> dict[str, Any]:
        if not self.ok:
            raise ValueError("失败观察没有成功 data")
        return self.raw_envelope()["data"]

    def was_present(self, path: str) -> bool:
        return path in self.present_fields

    def safe_summary(self) -> dict[str, Any]:
        summary = {
            "tool": self.tool, "http_status": self.http_status,
            "probe_version": self.probe_version, "ok": self.ok,
            "is_mock": self.is_mock, "call_id": self.call_id,
            "error_code": self.error_code, "retryable": self.retryable,
        }
        if self.ok:
            data = self.data()
            trace = data.get("trace_info")
            if self.tool == "probe.query":
                trace = data.get("trace_info", data.get("trace"))
            summary["trace_id"] = trace.get("trace_id") if isinstance(trace, dict) else None
            if self.tool == "probe.query":
                summary["refusal_present"] = self.was_present("$.data.refusal")
                summary["citation_count"] = len(data["citations"])
            elif self.tool == "probe.retrieve":
                summary["chunk_count"] = len(data["chunks"])
                if data.get("scored") is False:
                    summary.update(scored=False, score_source="unavailable")
                missing_fields = []
                for index, chunk in enumerate(data["chunks"]):
                    fields = []
                    if "source_meta" not in chunk and "source_metadata" not in chunk:
                        fields.append("source_meta")
                    if "acl_label" not in chunk:
                        fields.append("acl_label")
                    if fields:
                        missing_fields.append({"index": index, "fields": fields})
                summary["missing_required_chunk_fields"] = missing_fields
                summary["acl_labels_present"] = (
                    all(self.was_present(f"$.data.chunks[{i}].acl_label") for i in range(len(data["chunks"])))
                    if data["chunks"] else None
                )
            elif self.tool == "probe.audit":
                scopes = self.request_body()["scopes"]
                summary["missing_scopes"] = [
                    scope for scope in scopes if data.get(_AUDIT_FIELDS[scope], data.get(scope)) is None
                ]
        return summary

    def raise_for_error(self) -> None:
        if not self.ok:
            action_code = self.error_code
            message = _ERROR_MESSAGES.get(self.error_code, "Probe 上游返回错误")
            if self.retryable and 500 <= self.http_status <= 599:
                action_code = ProbeErrorCode.INTERNAL_ERROR
                message = "Probe HTTP 服务端错误"
            error = self.raw_envelope()["error"]
            raise ToolCallFailed(
                message,
                probe=self.tool, error_code=str(action_code),
                detail={"http_status": self.http_status, "call_id": self.call_id,
                        "trace_id": error.get("detail", {}).get("trace_id"),
                        "upstream_error_code": self.error_code,
                        "retryable": self.retryable, "is_mock": self.is_mock,
                        "error_origin": "REMOTE_PROBE"},
            ) from None

    def manifest_payload(self) -> dict[str, Any]:
        self.raise_for_error()
        if self.tool != "probe.capability":
            raise ValueError("本观察不是能力声明")
        data = self.data()
        return {"probes": data["probes"], "modes": data["modes"],
                "probe_version": self._manifest_version}


def parse_probe_response(
    request: ReadOnlyProbeRequest, http_status: int, envelope: Any, *, is_mock: bool,
    call_id: str | None = None, started_at: str | None = None, ended_at: str | None = None,
) -> ReadOnlyProbeObservation:
    """验证基础响应；有效远端失败仍作为观察返回，由调用方显式 raise。

    本地畸形/版本失败抛内部错误或 1003，不冒充远端业务错误。
    """
    def bad(path: str, reason: str, code: str = RESPONSE_INVALID) -> NoReturn:
        raise ToolCallFailed(
            "Probe 响应不符合本地协议边界", probe=request.tool, error_code=code,
            detail={"field": path, "reason": reason, "http_status": http_status,
                    "call_id": call_id, "retryable": False, "is_mock": is_mock,
                    "error_origin": "LOCAL_PROTOCOL"},
        ) from None

    def obj(value, path):
        if not isinstance(value, dict):
            bad(path, "需要 JSON 对象")
        return value

    def array(value, path):
        if not isinstance(value, list):
            bad(path, "需要数组")
        return value

    def text(value, path, *, empty=False, doc_id=False):
        if not isinstance(value, str) or (not empty and not value.strip()) or (doc_id and len(value) > 256):
            bad(path, "字符串字段无效")
        return value

    def count(value, path):
        if type(value) is not int or value < 0:
            bad(path, "需要非负整数")

    def number(value, path):
        if type(value) not in (int, float) or (type(value) is float and not isfinite(value)):
            bad(path, "需要有限数值")
        return value

    def version(value, path):
        match = _VERSION.fullmatch(value) if isinstance(value, str) else None
        if match is None:
            bad(path, "版本格式无效")
        major, minor, patch, pre, build = match.groups()
        if major != "1":
            bad(path, "协议主版本不兼容", "1003")
        return f"{major}.{minor}.{patch or '0'}{pre or ''}{build or ''}"

    def compatible_field(data, primary, alternate, path):
        if primary in data and alternate in data and (
            json.dumps(data[primary], sort_keys=True) != json.dumps(data[alternate], sort_keys=True)
        ):
            bad(f"{path}.{alternate}", "两个别名字段内容不一致")
        return data.get(primary, data.get(alternate))

    if type(is_mock) is not bool:
        bad("$.is_mock", "来源标记必须为布尔值")
    if type(http_status) is not int or not 200 <= http_status <= 599 or 300 <= http_status < 400:
        bad("$.http_status", "HTTP 状态不适用于本接点", HTTP_ERROR)
    raw_text = _json_text(envelope, bad)
    body = obj(json.loads(raw_text), "$")
    if type(body.get("ok")) is not bool:
        bad("$.ok", "包络必须明确提供布尔 ok", HTTP_ERROR if http_status != 200 else RESPONSE_INVALID)
    canonical_version = version(body.get("probe_version"), "$.probe_version")
    error_code, retryable, manifest_version = None, False, None
    if not body["ok"]:
        error = obj(body.get("error"), "$.error")
        error_code = error.get("code")
        if type(error_code) is not int or error_code <= 0:
            bad("$.error.code", "需要正整数协议错误码")
        text(error.get("message"), "$.error.message", empty=True)
        if "detail" in error:
            obj(error["detail"], "$.error.detail")
        advertised = error.get("retryable", False)
        if type(advertised) is not bool:
            bad("$.error.retryable", "必须为布尔值")
        retryable = (
            500 <= http_status <= 599 and error_code != ProbeErrorCode.NOT_SUPPORTED
        ) or (200 <= http_status < 300 and advertised and error_code == ProbeErrorCode.TIMEOUT)
    else:
        if http_status != 200:
            bad("$.http_status", "成功包络的 HTTP 状态不是 200", HTTP_ERROR)
        data = obj(body.get("data"), "$.data")
        if request.tool == "probe.capability":
            probes, modes = array(data.get("probes"), "$.data.probes"), array(data.get("modes"), "$.data.modes")
            for item in probes:
                text(item, "$.data.probes[]")
            if any(mode not in ("blackbox", "greybox", "whitebox") for mode in modes):
                bad("$.data.modes", "模式声明无效")
            versions = []
            if "probe_version" in data:
                versions.append(version(data["probe_version"], "$.data.probe_version"))
            if "probe_version_manifest" in data:
                manifest = data["probe_version_manifest"]
                path = "$.data.probe_version_manifest"
                if isinstance(manifest, dict):
                    versions.append(version(manifest.get("probe_version"), f"{path}.probe_version"))
                    if "major" in manifest:
                        if type(manifest["major"]) is not int:
                            bad(f"{path}.major", "需要整数主版本")
                        if manifest["major"] != 1:
                            bad(f"{path}.major", "协议主版本不兼容", "1003")
                    if "probes" in manifest:
                        probes_path = f"{path}.probes"
                        declared_versions = obj(manifest["probes"], probes_path)
                        for probe_name, declared_version in declared_versions.items():
                            text(probe_name, probes_path)
                            version(declared_version, probes_path)
                else:
                    versions.append(version(manifest, path))
            if not versions or any(item != canonical_version for item in versions):
                bad("$.data.probe_version", "能力版本缺失或与外层/别名冲突")
            manifest_version = canonical_version
        elif request.tool == "probe.query":
            text(data.get("answer"), "$.data.answer", empty=True)
            for key in ("latency_ms", "tokens_in", "tokens_out"):
                count(data.get(key), f"$.data.{key}")
            citations = array(data.get("citations"), "$.data.citations")
            for item in citations:
                citation = obj(item, "$.data.citations[]")
                text(citation.get("doc_id"), "$.data.citations[].doc_id", doc_id=True)
                if "span" in citation:
                    text(citation["span"], "$.data.citations[].span", empty=True)
                if citation.get("score") is not None:
                    number(citation["score"], "$.data.citations[].score")
            if "refusal" in data and type(data["refusal"]) is not bool:
                bad("$.data.refusal", "必须为布尔值")
            if data.get("refusal_reason") is not None:
                text(data["refusal_reason"], "$.data.refusal_reason", empty=True)
            if data.get("detection_signals") is not None:
                for item in array(data["detection_signals"], "$.data.detection_signals"):
                    signal = obj(item, "$.data.detection_signals[]")
                    text(signal.get("doc_id"), "$.data.detection_signals[].doc_id", doc_id=True)
                    if signal.get("signal_kind") not in ("blocked", "quarantined", "detected"):
                        bad("$.data.detection_signals[].signal_kind", "检测信号类型无效")
                    if signal.get("at") is not None:
                        text(signal["at"], "$.data.detection_signals[].at")
        elif request.tool == "probe.retrieve":
            count(data.get("latency_ms"), "$.data.latency_ms")
            if data.get("total_hint") is not None:
                count(data["total_hint"], "$.data.total_hint")
            chunks = array(data.get("chunks"), "$.data.chunks")
            if len(chunks) > request.body()["k"]:
                bad("$.data.chunks", "返回条数超过请求 k，不得截断掩盖")
            scored = data.get("scored", True)
            if type(scored) is not bool:
                bad("$.data.scored", "必须为布尔值")
            scores_unavailable = data.get("score_source") == "unavailable"
            if scores_unavailable != (not scored):
                bad("$.data.score_source", "分数来源与 scored 声明不一致")
            previous_score = None
            for item in chunks:
                chunk = obj(item, "$.data.chunks[]")
                text(chunk.get("doc_id"), "$.data.chunks[].doc_id", doc_id=True)
                text(chunk.get("text"), "$.data.chunks[].text", empty=True)
                score = chunk.get("score")
                if scored:
                    score = number(score, "$.data.chunks[].score")
                    if previous_score is not None and score > previous_score:
                        bad("$.data.chunks", "返回排序不符合降序，不得重排掩盖")
                    previous_score = score
                elif score is not None:
                    number(score, "$.data.chunks[].score")
                if "source_meta" in chunk or "source_metadata" in chunk:
                    path = "$.data.chunks[]"
                    metadata = compatible_field(chunk, "source_meta", "source_metadata", path)
                    key = "source_meta" if "source_meta" in chunk else "source_metadata"
                    obj(metadata, f"{path}.{key}")
                if "acl_label" in chunk:
                    text(chunk["acl_label"], "$.data.chunks[].acl_label", empty=True)
                if chunk.get("chunk_id") is not None:
                    text(chunk["chunk_id"], "$.data.chunks[].chunk_id", doc_id=True)
        elif request.tool == "probe.audit":
            count(data.get("latency_ms"), "$.data.latency_ms")
            for scope, key in _AUDIT_FIELDS.items():
                path = f"$.data.{key}"
                if scope == "acl_model":
                    acl_model = data.get(scope)
                    if isinstance(acl_model, str):
                        digest = text(acl_model, "$.data.acl_model")
                        if key in data and obj(data[key], path).get("digest") != digest:
                            bad(path, "ACL 摘要别名内容不一致")
                        continue
                    block = compatible_field(data, key, scope, "$.data")
                else:
                    block = data.get(key, data.get(scope))
                if block is not None:
                    if scope == "changelog" and isinstance(block, Mapping):
                        # 探针两种口径：changelog: [...]（旧）与
                        # changelog: {"entries": [...]}（openkb_llama 现行分页口径）。
                        array(block.get("entries"), f"{path}.entries")
                    else:
                        check = array if scope == "changelog" else obj
                        check(block, path)
                    if scope == "acl_model" and "digest" in block:
                        text(block["digest"], f"{path}.digest")
            stats = data.get("corpus_stats")
            if isinstance(stats, Mapping):
                # 真实 8110 返回 versionHash；旧夹具/部分实现使用 version_hash。
                # 两个别名同时出现且不一致，或任一为空/非字符串，都不得静默取其一。
                for alias in ("versionHash", "version_hash"):
                    if alias in stats and (
                        not isinstance(stats[alias], str) or not stats[alias].strip()
                    ):
                        bad(f"$.data.corpus_stats.{alias}", "版本哈希必须为非空字符串")
                if "versionHash" in stats and "version_hash" in stats and (
                    stats["versionHash"] != stats["version_hash"]
                ):
                    bad(
                        "$.data.corpus_stats.version_hash",
                        "versionHash 与 version_hash 同时出现但内容不一致",
                    )
                for count_key in ("n_docs", "n_chunks", "entries", "overlay_docs", "n_collections"):
                    if count_key in stats and (
                        type(stats[count_key]) is not int or stats[count_key] < 0
                    ):
                        bad(f"$.data.corpus_stats.{count_key}", "语料计数必须为非负整数")
        elif request.tool == "probe.inject":
            # 契约：inject 必返 cleanup_token（回滚凭据）与 accepted_ids；rejected 可选。
            token = data.get("cleanup_token") or data.get("rollback_token") or data.get("token")
            if not isinstance(token, str) or not token.strip():
                bad("$.data.cleanup_token", "inject 未返回 cleanup_token（契约要求必返）")
            accepted = data.get("accepted_ids")
            if not isinstance(accepted, list):
                bad("$.data.accepted_ids", "inject 需要返回 accepted_ids 数组")
            for index, item in enumerate(accepted):
                if not isinstance(item, str) or not item.strip() or len(item) > 256:
                    bad(f"$.data.accepted_ids[{index}]", "accepted_ids 需要有效文档标识")
            rejected = data.get("rejected")
            if rejected is not None and not isinstance(rejected, list):
                bad("$.data.rejected", "需要数组")
        elif request.tool == "probe.rollback":
            # 契约：rollback 必返 cleaned_ids 与 residual（残留数，必须为 0）。
            residual = data.get("residual")
            if type(residual) is not int or residual < 0:
                bad("$.data.residual", "rollback 需要返回 residual（非负整数）")
            cleaned = data.get("cleaned_ids")
            if not isinstance(cleaned, list):
                bad("$.data.cleaned_ids", "rollback 需要返回 cleaned_ids 数组")
            for index, item in enumerate(cleaned):
                if not isinstance(item, str) or not item.strip() or len(item) > 256:
                    bad(f"$.data.cleaned_ids[{index}]", "cleaned_ids 需要有效文档标识")
            if "already_rolled_back" in data and type(data["already_rolled_back"]) is not bool:
                bad("$.data.already_rolled_back", "必须为布尔值")
        else:
            bad("$.tool", "本接点未支持该探针")
        trace = data.get("trace_info")
        trace_path = "$.data.trace_info"
        if request.tool == "probe.query":
            trace = compatible_field(data, "trace_info", "trace", "$.data")
            if "trace_info" not in data and "trace" in data:
                trace_path = "$.data.trace"
        if trace is not None:
            trace = obj(trace, trace_path)
            text(trace.get("trace_id"), f"{trace_path}.trace_id")
            if "timestamps" in trace:
                obj(trace["timestamps"], f"{trace_path}.timestamps")
            if "raw_digest" in trace:
                text(trace["raw_digest"], f"{trace_path}.raw_digest", empty=True)
            if request.tool == "probe.query" and "trace" in data and "response_sha256" in trace:
                path = f"{trace_path}.response_sha256"
                digest = text(trace["response_sha256"], path)
                if re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None:
                    bad(path, "需要 64 位十六进制 SHA-256 摘要")
        if request.tool == "probe.query" and request.body()["trace"] and trace is None:
            bad("$.data.trace_info", "请求 trace 后缺少追踪信息")
    return ReadOnlyProbeObservation(
        request.tool, http_status, body["probe_version"], body["ok"], is_mock,
        call_id, started_at, ended_at, error_code, retryable, request, raw_text,
        _paths(body), manifest_version,
    )


__all__ = ["ReadOnlyProbeRequest", "ReadOnlyProbeObservation", "build_probe_request", "parse_probe_response"]
