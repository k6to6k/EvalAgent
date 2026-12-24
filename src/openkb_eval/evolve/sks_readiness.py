"""F7 SKS 只读就绪检查（通用前置能力探测，不是 SKS 官方协议）。

边界
----
* 本模块只实现「显式配置 + 现有 OpenKB-Eval 只读 capability 契约」的通用前置
  检查：``GET {base_url}{capability_path}``（默认 ``/probe/v1/capability``），
  校验成功包络与 capability 清单，并按配置 expectations 核对已声明的只读探针。
* 它**不是** SKS 官方接入协议，也不虚构 SKS endpoint、令牌或成功；只做一次
  只读 GET，不调用 query/retrieve/audit/inject/rollback，不写任何目标状态。
* 配置里的服务地址、正式契约引用、只读授权引用必须由甲方提供；样例配置全部是
  占位符且 ``official_contract_supplied=false``，默认运行只会得到
  ``NOT_CONFIGURED``，不会发起网络请求。
* 不读取或输出令牌值：令牌只能来自环境变量，报告只记录环境变量名与是否已设置。
  报告不附带响应正文或请求头；最终输出再做一次令牌字面量脱敏。
* 失败关闭：配置不完整/未知契约/缺凭据一律不发网络请求；传输/鉴权/权限/
  畸形响应/超时/能力不满足分别给出稳定状态码与非零退出码。

复用的既有契约/代码（不新增协议、不改既有模块）
-----------------------------------------------
* ``src/openkb_eval/probe_service.py``：``/probe/v1/capability`` 与
  ``{ok, probe_version, data|error}`` 统一包络、Bearer 鉴权。
* ``src/openkb_eval/probes/transport.py``：``ProbeTransport``（包络解析、错误归类、
  ``X-Probe-Version``/``X-Request-ID``、单次请求无重试、响应大小上限）。
* ``src/openkb_eval/probes/capability.py``：``CapabilityManifest``（主版本兼容、
  probes/modes/scopes/fields 解析与声明可达指标）。声明可达指标只代表「按声明
  可计算」，不代表已真实测量、正式可报告或收益成立。

当前只支持 ``contract.mode = "generic_probe_v1"``。SKS 官方契约由甲方提供后，
需经评审新增受支持的 mode/适配器并完成真实契约验证；不得把本检查结果写成官方
SKS 接入完成、甲方资格确认或 11-P02 闭环成立。
"""
from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from openkb_eval.core.errors import (
    AuthFailed,
    NotSupported,
    PolicyRejected,
    ProbeError,
    ProbeTimeout,
    ProtocolViolation,
    VersionIncompatible,
)
from openkb_eval.probes.capability import (
    PROBE_SET,
    PROBE_VERSION,
    SCOPE_SET,
    CapabilityManifest,
    version_compatible,
)
from openkb_eval.probes.transport import ProbeTransport, RetryPolicy, TimeoutMatrix

SCHEMA_VERSION = "sks-readiness/v1"
REPORT_SCHEMA_VERSION = "sks-readiness-report/v1"
ONBOARDING_SCOPE = "generic_read_only_prerequisite__not_official_sks_protocol"
CONTRACT_MODE = "generic_probe_v1"
SUPPORTED_CONTRACT_MODES: tuple[str, ...] = (CONTRACT_MODE,)
READ_ONLY_PROBES = frozenset({"query", "retrieve", "audit"})
VALID_MODES = frozenset({"blackbox", "greybox", "whitebox"})
AUTH_MODES = frozenset({"bearer_env", "none"})
# 0.0.0.0 不是远程主机，仅用于本地绑定/测试；不视为可外发凭据的远端地址。
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})
DEFAULT_CAPABILITY_PATH = "/probe/v1/capability"
DEFAULT_TIMEOUT_MS = 3000
MIN_TIMEOUT_MS = 100
MAX_TIMEOUT_MS = 30_000
MAX_RESPONSE_BYTES = 256 * 1024
PROJECT_ROOT = Path(__file__).resolve().parents[3]
EXAMPLE_CONFIG = PROJECT_ROOT / "config" / "sks_readiness.example.json"
TOKEN_ENV_PATTERN = re.compile(r"^[A-Z_][A-Z0-9_]{2,63}$")
SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
VERSION_PATTERN = re.compile(r"^\d+(?:\.\d+){0,2}$")
_PLACEHOLDER_MARKERS = ("<", ">", "REPLACE_", "TODO", "TBD", "待提供", "待补充", "待确认")
_MISSING = object()

DISCLAIMER = (
    "本报告是 SKS 接入前的通用只读就绪/能力发现检查：使用仓库既有 OpenKB-Eval "
    "/probe/v1/capability 只读探针契约与显式配置，不是 SKS 官方协议，不构成 SKS "
    "正式接入、甲方资格确认、知识库变更/回滚能力、11-P02 闭环或收益验证。"
    "服务地址、正式契约、授权引用和只读凭据均须由甲方提供；样例配置全部为占位符。"
)
OWNER_QUALIFICATION = "pending_owner_confirmation"
QUALIFICATION_NOTE = "本工具不评估、也不改变甲方对 SKS 或开源知识库的资格认定。"

# 状态 -> 退出码。只有 READY 为 0；外部可据此在 CI/交接脚本中 fail-closed。
EXIT_CODES: dict[str, int] = {
    "READY": 0,
    "NOT_CONFIGURED": 2,
    "CONTRACT_UNKNOWN": 2,
    "INVALID_CONFIG": 3,
    "UNREACHABLE": 4,
    "TIMEOUT": 4,
    "AUTH_REJECTED": 4,
    "PERMISSION_DENIED": 4,
    "CAPABILITY_ENDPOINT_UNAVAILABLE": 4,
    "CAPABILITY_MALFORMED": 4,
    "PROTOCOL_VERSION_MISMATCH": 4,
    "CAPABILITY_INCOMPLETE": 4,
    "TARGET_UNAVAILABLE": 4,
    "PROBE_FAILED": 4,
}

_STATUS_TEXT: dict[str, str] = {
    "READY": (
        "通用只读前置检查通过：显式配置前提齐全，现有 probe 只读 capability 契约可达，"
        "包络/清单结构有效，且声明的只读能力满足期望。"
    ),
    "NOT_CONFIGURED": "配置前提未满足（占位符/甲方未提供/凭据环境变量未设置）；未发起任何网络请求。",
    "CONTRACT_UNKNOWN": "contract.mode 不在当前支持范围；未猜测协议，未发起任何网络请求。",
    "INVALID_CONFIG": "配置不符合 sks-readiness/v1 结构或字段规则；未发起任何网络请求。",
    "UNREACHABLE": "无法建立到目标只读端点的连接（DNS/拒绝连接/网络不可达）；未发生任何写操作。",
    "TIMEOUT": "在配置的超时内未收到目标 capability 响应（单次请求、无重试）；未发生任何写操作。",
    "AUTH_REJECTED": "目标拒绝鉴权（HTTP 401 或探针错误 3001）；未发生任何写操作。",
    "PERMISSION_DENIED": "目标拒绝访问（HTTP 403 或探针错误 3002）；未发生任何写操作。",
    "CAPABILITY_ENDPOINT_UNAVAILABLE": "目标未提供既有 /probe/v1/capability 只读接口（HTTP 404/1004）；未发生任何写操作。",
    "CAPABILITY_MALFORMED": "目标响应不符合既有探针包络/capability 清单契约；未发生任何写操作。",
    "PROTOCOL_VERSION_MISMATCH": "目标 probe_version 主版本与配置期望不兼容；未发生任何写操作。",
    "CAPABILITY_INCOMPLETE": "目标可达且清单结构有效，但未声明全部期望的只读探针/模式/scope；未发生任何写操作。",
    "TARGET_UNAVAILABLE": "目标服务端错误或限流（HTTP 5xx/429 或 2001/2002）；未发生任何写操作。",
    "PROBE_FAILED": "探测以未归类错误失败；未发生任何写操作。",
}

_STATUS_NEXT_ACTIONS: dict[str, list[str]] = {
    "READY": [
        "通用只读前置检查通过；仍需甲方正式 SKS 契约/授权、真实 query/retrieve 验证以及受控变更/回滚/两周期验证后，才能讨论 11-P02 闭环与收益。",
        "将本报告与 F7 盘点/对接表一并留档；不要把 READY 表述为 SKS 正式接入成功或甲方资格确认。",
    ],
    "NOT_CONFIGURED": [
        "按 missing_prerequisites 补齐甲方待提供字段：服务地址、正式契约引用、只读授权引用、目标名称；样例配置有意保持占位符。",
        "凭据只经安全通道放入环境变量；不得写入配置、日志或证据。",
        "补齐后重新运行；若甲方尚无 SKS 契约/服务，保持 NOT_CONFIGURED 并走对接表，不要猜测协议、不要复用旧令牌/旧窗口。",
    ],
    "CONTRACT_UNKNOWN": [
        "当前只支持 contract.mode=generic_probe_v1（现有 OpenKB-Eval 只读 capability 契约）；不支持猜测 SKS 官方协议。",
        "请甲方提供正式契约后，由 B 评估新增受支持的 contract mode 与真实适配，完成评审与测试后再探测。",
        "在未知契约下不得把本工具结果表述为 SKS 接入或就绪。",
    ],
    "INVALID_CONFIG": [
        "按 validation_errors 修正配置字段；不要用非法字段绕过只读、回环/HTTPS 或令牌限制。",
        "参考 config/sks_readiness.example.json 与 docs/F7_SKS只读就绪检查_使用说明.md。",
    ],
    "UNREACHABLE": [
        "确认服务地址、网络/VPN/防火墙与目标是否已启动；本工具只做单次只读探测，不重试、不压测。",
        "如仍不可达，把本报告与地址/时间留给甲方或评测侧排查；不要用旧令牌或旧窗口扩大尝试。",
    ],
    "TIMEOUT": [
        "确认目标只读 capability 接口是否正常响应及超时是否合理；本工具为单次请求、无重试。",
        "不要在未获授权时反复探测或提高频率；必要时由甲方确认服务状态后再试。",
    ],
    "AUTH_REJECTED": [
        "通过安全通道向甲方/评测侧确认当前有效的只读凭据；不要复用旧令牌或旧时间窗。",
        "只更新环境变量后重跑；令牌值不得写入配置、日志或证据。",
        "若凭据已过期/被回收，请甲方重新签发只读凭据。",
    ],
    "PERMISSION_DENIED": [
        "确认只读授权范围是否包含 capability 接口、令牌是否被回收/过期；由甲方重新确认并签发。",
        "不要通过换用旧令牌、旧窗口或猜测接口绕过；不要扩大读取范围。",
    ],
    "CAPABILITY_ENDPOINT_UNAVAILABLE": [
        "确认 base_url 与 capability_path 是否指向实现了既有 /probe/v1/capability 契约的服务；404/1004 不代表 SKS 就绪。",
        "若目标只有 SKS 官方接口，需等甲方契约后实现受支持 mode，不要猜测端点。",
    ],
    "CAPABILITY_MALFORMED": [
        "确认目标返回的是既有 probe 契约的 {ok, probe_version, data} 包络与 capability 清单；当前响应结构不合法。",
        "请甲方/评测侧核对契约版本或网关实现；不要把畸形响应当成未授权或就绪。",
    ],
    "PROTOCOL_VERSION_MISMATCH": [
        "核对目标 probe_version 与配置 expected_probe_version 的主版本；升级/对齐契约版本后重试。",
        "不要通过放宽版本校验伪造就绪。",
    ],
    "CAPABILITY_INCOMPLETE": [
        "目标声明的只读能力不满足配置期望；如期望设置过高或目标能力有限，请与甲方确认期望，而不是把缺失项当作已具备。",
        "补齐探针/模式/scope 声明并验证后再运行；本工具不调用写探针。",
    ],
    "TARGET_UNAVAILABLE": [
        "目标服务端错误/限流；在授权范围内稍后低频重试，或由甲方确认服务状态。",
        "不要压测或绕过授权。",
    ],
    "PROBE_FAILED": [
        "查看本地错误摘要（不含响应正文或令牌），确认目标与既有 probe 契约兼容性；必要时由评测侧排查。",
        "不要反复重试或把失败改写为成功。",
    ],
}

# 仅把错误类型枚举映射成固定说明；不输出传输异常正文、响应正文或请求头。
_KIND_ISSUES: dict[str, str] = {
    "connect_error": "无法建立到目标只读端点的连接",
    "connect_timeout": "建立目标连接超时",
    "client_timeout": "等待目标 capability 响应超时",
    "invalid_json": "响应体不是合法 JSON",
    "bad_envelope": "响应包络不符合既有 {ok, probe_version, data} 结构",
    "response_too_large": "响应体超过只读探测大小上限",
    "envelope": "目标返回 ok=false 的错误包络",
    "http_400": "目标认为请求非法（HTTP 400）",
    "http_401": "目标拒绝鉴权（HTTP 401）",
    "http_403": "目标拒绝访问（HTTP 403）",
    "http_404": "目标未提供该端点路径（HTTP 404）",
    "http_405": "目标不允许该请求方法（HTTP 405）",
    "http_429": "目标限流（HTTP 429）",
    "http_500": "目标服务端错误（HTTP 500）",
    "http_501": "目标服务端错误（HTTP 501）",
    "http_502": "目标网关错误（HTTP 502）",
    "http_503": "目标服务不可用（HTTP 503）",
    "http_504": "目标网关超时（HTTP 504）",
}


# ---------------------------------------------------------------------------
# 小型通用工具
# ---------------------------------------------------------------------------

def _utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _display_path(path: str | Path | None) -> str | None:
    if path is None or str(path).strip() == "":
        return None
    try:
        resolved = Path(path).resolve()
    except OSError:
        return Path(path).name
    try:
        return resolved.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return resolved.name


def _is_placeholder(value: Any) -> bool:
    return isinstance(value, str) and any(marker in value for marker in _PLACEHOLDER_MARKERS)


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return {"unserializable_type": type(value).__name__}
    return value


def _reason(code: str, message: str, next_actions: Sequence[str] | None = None) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "next_actions": list(next_actions if next_actions is not None else ()),
    }


def _redact_report(value: Any, secrets: Sequence[str]) -> Any:
    """把令牌字面量从最终报告的所有字符串中移除（纵深防御；正常路径从不写入）。"""
    active = [item for item in secrets if isinstance(item, str) and item]
    if not active:
        return value
    if isinstance(value, str):
        for secret in active:
            value = value.replace(secret, "***REDACTED***")
        return value
    if isinstance(value, Mapping):
        return {key: _redact_report(item, active) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_report(item, active) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_report(item, active) for item in value)
    return value


def _empty_probe_info() -> dict[str, Any]:
    return {
        "attempted": False,
        "method": "GET",
        "path": None,
        "timeout_ms": None,
        "http_status": None,
        "latency_ms": None,
        "request_id": None,
        "attempts": 0,
        "retries": 0,
    }


def _base_report(config_path: str | Path, generated_at: str | None) -> dict[str, Any]:
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "tool": "openkb_eval.evolve.sks_readiness",
        "generated_at": generated_at or _utcnow(),
        "scope": ONBOARDING_SCOPE,
        "disclaimer": DISCLAIMER,
        "status": None,
        "exit_code": None,
        "ready": False,
        "official_sks_onboarding_complete": False,
        "owner_qualification": OWNER_QUALIFICATION,
        "qualification_note": QUALIFICATION_NOTE,
        "read_only": True,
        "network_attempted": False,
        "write_operations_performed": [],
        "config": {"path": _display_path(config_path), "schema_version": None},
        "target": {"id": None, "display_name": None},
        "contract": {
            "mode": None,
            "mode_known": False,
            "supported": False,
            "official_contract_supplied": False,
            "official_contract_ref": None,
            "authorization_ref": None,
        },
        "service": {
            "base_url": None,
            "host": None,
            "port": None,
            "loopback": None,
            "auth_mode": None,
            "token_env": None,
            "token_configured": None,
        },
        "checks": [],
        "missing_prerequisites": [],
        "validation_errors": [],
        "blocked_reasons": [],
        "next_actions": [],
        "capabilities": None,
        "probe": _empty_probe_info(),
        "error": None,
        "permission_hint": None,
        "secrets": {"token_value_included": False, "token_source": None, "token_configured": None},
    }


# ---------------------------------------------------------------------------
# 配置校验（fail-closed）
# ---------------------------------------------------------------------------

def _object_field(
    raw: Mapping[str, Any], key: str, allowed: set[str], errors: list[str], *, prefix: str = "",
) -> Mapping[str, Any] | None:
    path = f"{prefix}{key}"
    value = raw.get(key)
    if not isinstance(value, Mapping):
        errors.append(f"{path}: 必填对象")
        return None
    for unknown in sorted(set(value) - allowed):
        errors.append(f"{path}.{unknown}: 不允许的字段")
    return value


def _validate_base_url(value: str) -> tuple[dict[str, Any] | None, str | None]:
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        return None, "不允许空白或控制字符"
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None, "URL 或端口格式非法"
    if parsed.scheme not in {"http", "https"}:
        return None, "必须使用 http:// 或 https://"
    if parsed.username is not None or parsed.password is not None:
        return None, "不允许在 URL 中包含用户名或口令"
    if parsed.query or parsed.fragment:
        return None, "base_url 不允许查询串或片段"
    host = (parsed.hostname or "").lower()
    if not host:
        return None, "缺少主机名"
    loopback = host in LOOPBACK_HOSTS or host.startswith("127.")
    if parsed.scheme == "http" and not loopback:
        return None, "非回环地址必须使用 https（只读凭据不得明文传输）"
    normalized = urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
    return {"base_url": normalized, "host": host, "port": port, "loopback": loopback}, None


def validate_config(raw: Any) -> dict[str, Any]:
    """校验 sks-readiness/v1 配置；不联网、不读取凭据值。返回 errors/missing/normalized。"""
    errors: list[str] = []
    missing: list[str] = []
    warnings: list[str] = []
    normalized: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "target": {"id": None, "display_name": None},
        "service": {
            "base_url": None, "host": None, "port": None, "loopback": None,
            "auth_mode": None, "token_env": None,
        },
        "contract": {
            "mode": None,
            "official_contract_supplied": False,
            "official_contract_ref": None,
            "authorization_ref": None,
        },
        "probe": {
            "capability_path": DEFAULT_CAPABILITY_PATH,
            "timeout_ms": DEFAULT_TIMEOUT_MS,
            "expected_probe_version": PROBE_VERSION,
        },
        "expect": {"required_probes": [], "required_modes": [], "required_scopes": []},
    }
    if not isinstance(raw, Mapping):
        return {
            "errors": ["config: 根节点必须是 JSON 对象"],
            "missing": [], "warnings": [], "contract_mode": None,
            "contract_known": False, "normalized": normalized,
        }

    if raw.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version: 必须为 {SCHEMA_VERSION!r}")
    _reject_unknown = set(raw) - {"schema_version", "notice", "target", "service", "contract", "probe", "expect"}
    for unknown in sorted(_reject_unknown):
        errors.append(f"config.{unknown}: 不允许的字段")
    if "notice" in raw and not isinstance(raw["notice"], str):
        errors.append("notice: 必须是字符串")

    # ---- target ----
    target = _object_field(raw, "target", {"id", "display_name"}, errors)
    if target is not None:
        target_id = target.get("id")
        if not isinstance(target_id, str) or not target_id.strip():
            errors.append("target.id: 必填非空字符串")
        elif _is_placeholder(target_id):
            missing.append("target.id")
        elif not SLUG_PATTERN.match(target_id.strip()):
            errors.append("target.id: 仅允许小写字母、数字、点、下划线、连字符（1–64 字符）")
        else:
            normalized["target"]["id"] = target_id.strip()
        display_name = target.get("display_name")
        if not isinstance(display_name, str) or not display_name.strip():
            errors.append("target.display_name: 必填非空字符串")
        elif _is_placeholder(display_name):
            missing.append("target.display_name")
        else:
            normalized["target"]["display_name"] = display_name.strip()

    # ---- service ----
    service = _object_field(raw, "service", {"base_url", "auth"}, errors)
    if service is not None:
        base_url = service.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            errors.append("service.base_url: 必填非空字符串")
        elif _is_placeholder(base_url):
            missing.append("service.base_url")
        else:
            url_info, url_error = _validate_base_url(base_url.strip())
            if url_error is not None:
                errors.append(f"service.base_url: {url_error}")
            elif url_info is not None:
                normalized["service"].update(url_info)

        auth = _object_field(service, "auth", {"mode", "token_env"}, errors, prefix="service.")
        if auth is not None:
            auth_mode = auth.get("mode")
            if auth_mode not in AUTH_MODES:
                errors.append("service.auth.mode: 仅支持 'bearer_env' 或 'none'")
            else:
                normalized["service"]["auth_mode"] = auth_mode
            token_env = auth.get("token_env")
            if auth_mode == "bearer_env":
                if not isinstance(token_env, str) or not token_env.strip():
                    errors.append("service.auth.token_env: bearer_env 必须提供环境变量名")
                elif _is_placeholder(token_env):
                    missing.append("service.auth.token_env")
                elif not TOKEN_ENV_PATTERN.match(token_env.strip()):
                    errors.append("service.auth.token_env: 环境变量名格式非法（仅大写字母/数字/下划线）")
                else:
                    normalized["service"]["token_env"] = token_env.strip()
            elif auth_mode == "none" and token_env not in (None, ""):
                errors.append("service.auth.token_env: auth.mode=none 时不允许提供 token_env")
        if (
            normalized["service"]["auth_mode"] == "none"
            and normalized["service"]["loopback"] is False
        ):
            errors.append("service.auth.mode: auth.mode=none 仅允许回环地址；远程目标必须使用 bearer_env")

    # ---- contract ----
    contract = _object_field(
        raw, "contract",
        {"mode", "official_contract_supplied", "official_contract_ref", "authorization_ref"},
        errors,
    )
    contract_mode: str | None = None
    contract_known = False
    if contract is not None:
        mode = contract.get("mode")
        if not isinstance(mode, str) or not mode.strip():
            errors.append("contract.mode: 必填非空字符串")
        elif _is_placeholder(mode):
            missing.append("contract.mode")
        else:
            contract_mode = mode.strip()
            normalized["contract"]["mode"] = contract_mode
            contract_known = contract_mode in SUPPORTED_CONTRACT_MODES
        supplied = contract.get("official_contract_supplied")
        if not isinstance(supplied, bool):
            errors.append("contract.official_contract_supplied: 必须显式提供 true 或 false")
        else:
            normalized["contract"]["official_contract_supplied"] = supplied
            if not supplied:
                missing.append("contract.official_contract_supplied")
        for field in ("official_contract_ref", "authorization_ref"):
            value = contract.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                if supplied is True:
                    errors.append(
                        f"contract.{field}: official_contract_supplied=true 时必填非空字符串"
                    )
                else:
                    missing.append(f"contract.{field}")
            elif not isinstance(value, str):
                errors.append(f"contract.{field}: 必须是字符串")
            elif _is_placeholder(value):
                missing.append(f"contract.{field}")
            else:
                normalized["contract"][field] = value.strip()

    # ---- probe ----
    probe = _object_field(
        raw, "probe", {"capability_path", "timeout_ms", "expected_probe_version"}, errors,
    )
    if probe is not None:
        capability_path = probe.get("capability_path", DEFAULT_CAPABILITY_PATH)
        if not isinstance(capability_path, str) or not capability_path.strip():
            errors.append("probe.capability_path: 必须是非空字符串")
        elif _is_placeholder(capability_path):
            missing.append("probe.capability_path")
        elif (
            not capability_path.startswith("/")
            or capability_path.startswith("//")
            or ".." in capability_path
            or any(char in capability_path for char in "?#")
            or any(char.isspace() for char in capability_path)
        ):
            errors.append("probe.capability_path: 必须是以 / 开头的相对端点路径，不含 ..、查询串、片段或空白")
        else:
            normalized["probe"]["capability_path"] = capability_path
        timeout = probe.get("timeout_ms", DEFAULT_TIMEOUT_MS)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int)
            or not MIN_TIMEOUT_MS <= timeout <= MAX_TIMEOUT_MS
        ):
            errors.append(f"probe.timeout_ms: 必须是 {MIN_TIMEOUT_MS}–{MAX_TIMEOUT_MS} 的整数")
        else:
            normalized["probe"]["timeout_ms"] = timeout
        expected_version = probe.get("expected_probe_version", PROBE_VERSION)
        if not isinstance(expected_version, str) or not expected_version.strip():
            errors.append("probe.expected_probe_version: 必须是版本字符串")
        elif _is_placeholder(expected_version):
            missing.append("probe.expected_probe_version")
        elif not VERSION_PATTERN.match(expected_version.strip()):
            errors.append("probe.expected_probe_version: 版本格式非法（如 1.0.0）")
        else:
            normalized["probe"]["expected_probe_version"] = expected_version.strip()

    # ---- expect ----
    expect = _object_field(
        raw, "expect", {"required_probes", "required_modes", "required_scopes"}, errors,
    )
    if expect is not None:
        required_probes = expect.get("required_probes")
        if not isinstance(required_probes, list) or not required_probes:
            errors.append("expect.required_probes: 必填非空数组（只允许 query/retrieve/audit）")
        else:
            cleaned: list[str] = []
            malformed = False
            for item in required_probes:
                if not isinstance(item, str) or not item.strip():
                    malformed = True
                    continue
                name = item.strip().lower()
                if name in {"inject", "rollback"}:
                    errors.append("expect.required_probes: 只读就绪检查不允许要求写探针 inject/rollback")
                elif name not in READ_ONLY_PROBES:
                    errors.append("expect.required_probes: 仅允许 query/retrieve/audit")
                elif name not in cleaned:
                    cleaned.append(name)
            if malformed:
                errors.append("expect.required_probes: 含非字符串或空项")
            normalized["expect"]["required_probes"] = cleaned

        for field, allowed in (
            ("required_modes", VALID_MODES),
            ("required_scopes", SCOPE_SET),
        ):
            values = expect.get(field, [])
            if not isinstance(values, list):
                errors.append(f"expect.{field}: 必须是数组")
                continue
            cleaned_values: list[str] = []
            malformed = False
            for item in values:
                if not isinstance(item, str) or not item.strip():
                    malformed = True
                    continue
                name = item.strip().lower()
                if name not in allowed:
                    errors.append(f"expect.{field}: 含未知取值")
                elif name not in cleaned_values:
                    cleaned_values.append(name)
            if malformed:
                errors.append(f"expect.{field}: 含非字符串或空项")
            normalized["expect"][field] = cleaned_values

    return {
        "errors": errors,
        "missing": missing,
        "warnings": warnings,
        "contract_mode": contract_mode,
        "contract_known": contract_known,
        "normalized": normalized,
    }


def _apply_normalized(
    report: dict[str, Any], normalized: Mapping[str, Any], contract_mode: str | None,
    contract_known: bool,
) -> None:
    report["config"]["schema_version"] = normalized.get("schema_version")
    report["target"].update(dict(normalized["target"]))
    report["contract"].update({
        "mode": contract_mode,
        "mode_known": bool(contract_known),
        "supported": bool(contract_known),
        "official_contract_supplied": bool(normalized["contract"]["official_contract_supplied"]),
        "official_contract_ref": normalized["contract"]["official_contract_ref"],
        "authorization_ref": normalized["contract"]["authorization_ref"],
    })
    report["service"].update(dict(normalized["service"]))
    report["probe"].update({
        "path": normalized["probe"]["capability_path"],
        "timeout_ms": normalized["probe"]["timeout_ms"],
    })


def _finalize(
    report: dict[str, Any],
    status: str,
    checks: list[dict[str, Any]],
    *,
    blocked_reasons: Sequence[dict[str, Any]] = (),
    validation_errors: Sequence[str] = (),
    missing: Sequence[str] = (),
    next_actions: Sequence[str] | None = None,
) -> dict[str, Any]:
    report["status"] = status
    report["exit_code"] = EXIT_CODES.get(status, 4)
    report["ready"] = status == "READY"
    report["checks"] = list(checks)
    report["blocked_reasons"] = list(blocked_reasons)
    report["validation_errors"] = list(validation_errors)
    report["missing_prerequisites"] = list(missing)
    report["next_actions"] = list(
        next_actions if next_actions is not None else _STATUS_NEXT_ACTIONS.get(status, ())
    )
    return report


# ---------------------------------------------------------------------------
# 只读探测 + capability 契约核对
# ---------------------------------------------------------------------------

def _permission_signal(exc: ProbeError) -> str | None:
    """只返回枚举信号，绝不把服务端正文带进报告。"""
    texts: list[str] = []
    detail = exc.detail if isinstance(exc.detail, Mapping) else {}
    body = detail.get("body")
    if isinstance(body, str):
        texts.append(body)
    raw = getattr(exc, "raw", None)
    if isinstance(raw, Mapping):
        error = raw.get("error")
        if isinstance(error, Mapping):
            for key in ("message", "detail"):
                value = error.get(key)
                if isinstance(value, str):
                    texts.append(value)
                elif isinstance(value, Mapping):
                    for nested in value.values():
                        if isinstance(nested, str):
                            texts.append(nested)
    text = " ".join(texts).lower()
    if any(marker in text for marker in ("expired", "过期", "失效", "revoked", "回收", "撤销")):
        return "expired_or_revoked"
    if any(marker in text for marker in ("unauthorized", "invalid token", "invalid_token", "forbidden", "permission", "权限")):
        return "rejected_or_insufficient"
    return None


def _permission_hint(status: str, signal: str | None) -> dict[str, Any] | None:
    if status not in {"AUTH_REJECTED", "PERMISSION_DENIED"}:
        return None
    expired = signal == "expired_or_revoked"
    if status == "AUTH_REJECTED":
        causes = [
            "只读令牌缺失、错误、已过期或被轮换/回收",
            "目标要求的鉴权方式与 bearer_env 不一致",
            "令牌权限范围不包含 capability 接口",
        ]
        message = "目标拒绝鉴权（HTTP 401 或探针错误 3001）。可能原因：" + "；".join(causes) + "。"
    else:
        causes = [
            "只读授权范围不包含 capability 接口",
            "令牌权限不足或被回收",
            "授权窗口/只读授权已过期",
            "网络中间层策略拒绝访问",
        ]
        message = "目标拒绝访问（HTTP 403 或探针错误 3002）。可能原因：" + "；".join(causes) + "。"
    if expired:
        message += " 服务端响应中出现过期/失效/回收类信号，权限可能已过期，请优先按凭据轮换处理。"
    elif signal == "rejected_or_insufficient":
        message += " 服务端响应中出现拒绝/权限类信号，请核对只读授权范围。"
    return {
        "kind": "auth_rejected" if status == "AUTH_REJECTED" else "permission_denied",
        "possible_expired_or_revoked": bool(expired),
        "server_signal": signal,
        "message": message,
        "next_actions": list(_STATUS_NEXT_ACTIONS[status]),
        "note": "只是基于状态码与受限关键词的提示，不等于已证实凭据过期；须由甲方/评测侧确认。",
    }


def _classify_probe_error(exc: ProbeError) -> str:
    kind = str(exc.kind or "")
    detail = exc.detail if isinstance(exc.detail, Mapping) else {}
    http_status = detail.get("http_status")
    if isinstance(exc, ProbeTimeout) or exc.code == 1001 or kind in {"client_timeout", "connect_timeout"}:
        return "TIMEOUT"
    if isinstance(exc, AuthFailed) or exc.code == 3001:
        return "AUTH_REJECTED"
    if isinstance(exc, PolicyRejected) or exc.code == 3002:
        return "PERMISSION_DENIED"
    if isinstance(exc, VersionIncompatible) or exc.code == 1003:
        return "PROTOCOL_VERSION_MISMATCH"
    if isinstance(exc, NotSupported) or exc.code == 1004 or kind in {"http_404", "http_405"}:
        return "CAPABILITY_ENDPOINT_UNAVAILABLE"
    if kind == "connect_error":
        return "UNREACHABLE"
    if kind in {"invalid_json", "bad_envelope", "response_too_large"} or isinstance(exc, ProtocolViolation):
        return "CAPABILITY_MALFORMED"
    if kind in {"http_429", "http_500", "http_501", "http_502", "http_503", "http_504"} or exc.code in {2001, 2002}:
        return "TARGET_UNAVAILABLE"
    if http_status == 401:
        return "AUTH_REJECTED"
    if http_status == 403:
        return "PERMISSION_DENIED"
    if http_status == 404:
        return "CAPABILITY_ENDPOINT_UNAVAILABLE"
    return "PROBE_FAILED"


def _probe_failure(exc: ProbeError, *, latency_ms: int) -> dict[str, Any]:
    status = _classify_probe_error(exc)
    signal = _permission_signal(exc) if status in {"AUTH_REJECTED", "PERMISSION_DENIED"} else None
    detail = exc.detail if isinstance(exc.detail, Mapping) else {}
    raw_http_status = detail.get("http_status")
    http_status = raw_http_status if isinstance(raw_http_status, int) and not isinstance(raw_http_status, bool) else None
    if http_status is None and exc.kind == "envelope":
        http_status = 200
    request_id = exc.request_id if exc.request_id not in {"", "unassigned"} else None
    issue = _KIND_ISSUES.get(str(exc.kind or ""))
    error: dict[str, Any] = {
        "code": status,
        "message": _STATUS_TEXT[status],
        "issues": [issue] if issue else [],
        "probe_error_symbol": exc.symbol or None,
        "probe_error_code": int(exc.code) if exc.code else None,
        "kind": exc.kind or None,
        "http_status": http_status,
        "request_id": request_id,
        "retryable": bool(exc.retryable),
    }
    if signal is not None:
        error["server_signal"] = signal
    network_ok = status not in {"UNREACHABLE", "TIMEOUT"} and not isinstance(exc, ProbeTimeout)
    return {
        "status": status,
        "capabilities": None,
        "error": error,
        "permission_hint": _permission_hint(status, signal),
        "manifest_ok": None,
        "expectation_ok": None,
        "network_ok": network_ok,
        "probe": {
            "http_status": http_status,
            "latency_ms": latency_ms,
            "request_id": request_id,
            "attempts": 1,
            "retries": 0,
        },
    }


def _manifest_failure(status: str, issues: Sequence[str], env: Any) -> dict[str, Any]:
    return {
        "status": status,
        "capabilities": None,
        "error": {
            "code": status,
            "message": _STATUS_TEXT[status],
            "issues": list(issues),
            "probe_error_symbol": None,
            "probe_error_code": None,
            "kind": None,
            "http_status": getattr(env, "status", None),
            "request_id": getattr(env, "request_id", None) or None,
        },
        "permission_hint": None,
        "manifest_ok": False,
        "expectation_ok": None,
        "network_ok": True,
    }


def _check_manifest(env: Any, normalized: Mapping[str, Any]) -> dict[str, Any]:
    """核对成功包络里的 capability；只使用既有契约字段，不把声明当成实测。"""
    data = env.data if isinstance(env.data, Mapping) else {}
    expected_version = normalized["probe"]["expected_probe_version"]
    expect = normalized["expect"]

    top_version = str(getattr(env, "probe_version", "") or "").strip()
    nested = data.get("probe_version_manifest")
    data_version = data.get("probe_version")
    if not data_version and isinstance(nested, Mapping):
        data_version = nested.get("probe_version")
    data_version = str(data_version or "").strip()

    structural_issues: list[str] = []
    version_issues: list[str] = []
    if not top_version:
        structural_issues.append("HTTP 响应包络缺少 probe_version")
    if not data_version:
        structural_issues.append("capability 清单缺少 probe_version")
    expected_major = expected_version.split(".")[0]
    for label, value in (("HTTP 响应包络", top_version), ("capability 清单", data_version)):
        if value and not version_compatible(value, expected_version):
            version_issues.append(f"{label} 的 probe_version 主版本不兼容（期望主版本 {expected_major}）")
    if version_issues:
        return _manifest_failure("PROTOCOL_VERSION_MISMATCH", version_issues + structural_issues, env)

    issues: list[str] = []
    probes_raw = data.get("probes", _MISSING)
    if probes_raw is _MISSING:
        issues.append("capability.probes 缺失")
    elif not isinstance(probes_raw, list):
        issues.append("capability.probes 不是数组")
    elif any(not isinstance(item, str) or not item.strip() for item in probes_raw):
        issues.append("capability.probes 含非字符串或空项")

    modes_raw = data.get("modes", [])
    if not isinstance(modes_raw, list):
        issues.append("capability.modes 不是数组")
    elif any(not isinstance(item, str) or not item.strip() for item in modes_raw):
        issues.append("capability.modes 含非字符串或空项")

    scopes_raw = data.get("scopes", [])
    if not isinstance(scopes_raw, list):
        issues.append("capability.scopes 不是数组")
    elif any(not isinstance(item, str) or not item.strip() for item in scopes_raw):
        issues.append("capability.scopes 含非字符串或空项")

    fields_raw = data.get("fields")
    if fields_raw is not None and not isinstance(fields_raw, Mapping):
        issues.append("capability.fields 不是对象")

    if structural_issues or issues:
        return _manifest_failure("CAPABILITY_MALFORMED", structural_issues + issues, env)

    declared_probes = [str(item).strip().lower() for item in probes_raw]
    declared_modes = [str(item).strip().lower() for item in modes_raw]
    declared_scopes = [str(item).strip().lower() for item in scopes_raw]
    unknown_probes = sorted({name for name in declared_probes if name not in PROBE_SET})
    unknown_modes = sorted({name for name in declared_modes if name not in VALID_MODES})
    unknown_scopes = sorted({name for name in declared_scopes if name not in SCOPE_SET})

    payload = dict(data)
    payload["probe_version"] = data_version or top_version
    try:
        manifest = CapabilityManifest.from_payload(payload, source="readiness_probe")
    except ProbeError as exc:
        return _manifest_failure(
            "CAPABILITY_MALFORMED",
            structural_issues + [f"capability 清单无法按既有契约解析（{exc.symbol}）"],
            env,
        )
    except Exception as exc:  # noqa: BLE001 - 失败关闭，仅输出异常类型
        return _manifest_failure(
            "CAPABILITY_MALFORMED",
            structural_issues + [f"capability 清单解析异常（{type(exc).__name__}）"],
            env,
        )

    warnings: list[str] = []
    if unknown_probes:
        warnings.append("capability.probes 含既有契约未定义的取值：" + "、".join(unknown_probes))
    if unknown_modes:
        warnings.append("capability.modes 含未知取值：" + "、".join(unknown_modes))
    if unknown_scopes:
        warnings.append("capability.scopes 含既有契约未定义的取值：" + "、".join(unknown_scopes))
    try:
        reachable_metrics, na_metrics = manifest.metrics()
    except Exception as exc:  # noqa: BLE001 - 声明可达指标只是附加信息
        warnings.append(f"声明可达指标未能计算（{type(exc).__name__}）；不影响只读就绪判定")
        reachable_metrics, na_metrics = [], {}
    if any(name in manifest.probes for name in ("inject", "rollback")):
        warnings.append(
            "目标清单声明了 inject/rollback；本检查从未调用写探针，写能力、授权、回滚与零残留均未验证"
        )
    defects = manifest.consistency_defects()

    missing_probes = [name for name in expect["required_probes"] if name not in manifest.probes]
    missing_modes = [name for name in expect["required_modes"] if name not in manifest.modes]
    missing_scopes = [name for name in expect["required_scopes"] if name not in manifest.scopes]
    expectation = {
        "required_probes": list(expect["required_probes"]),
        "required_modes": list(expect["required_modes"]),
        "required_scopes": list(expect["required_scopes"]),
        "missing_probes": missing_probes,
        "missing_modes": missing_modes,
        "missing_scopes": missing_scopes,
        "satisfied": not (missing_probes or missing_modes or missing_scopes),
    }
    capabilities = {
        "declared": True,
        "source": "GET capability endpoint（既有 OpenKB-Eval probe 契约；非 SKS 官方协议）",
        "probe_version": data_version or top_version,
        "envelope_probe_version": top_version or None,
        "manifest_probe_version": data_version or None,
        "probes": list(manifest.probes),
        "modes": list(manifest.modes),
        "scopes": list(manifest.scopes),
        "fields": _json_safe(manifest.fields),
        "declared_reachable_metrics": list(reachable_metrics),
        "declared_na_metric_count": len(na_metrics),
        "manifest_defects": defects,
        "unknown_declared_values": {
            "probes": unknown_probes,
            "modes": unknown_modes,
            "scopes": unknown_scopes,
        },
        "warnings": warnings,
        "expectation": expectation,
        "note": "probes/modes/scopes/fields 为目标自报；仅作只读前置核对。声明可达指标不等于已测量、正式可报告或收益成立。",
    }
    if not expectation["satisfied"]:
        issues = []
        if missing_probes:
            issues.append("缺少期望的只读探针：" + "、".join(missing_probes))
        if missing_modes:
            issues.append("缺少期望的接入模式：" + "、".join(missing_modes))
        if missing_scopes:
            issues.append("缺少期望的 audit scope：" + "、".join(missing_scopes))
        return {
            "status": "CAPABILITY_INCOMPLETE",
            "capabilities": capabilities,
            "error": {
                "code": "CAPABILITY_INCOMPLETE",
                "message": _STATUS_TEXT["CAPABILITY_INCOMPLETE"],
                "issues": issues,
                "probe_error_symbol": None,
                "probe_error_code": None,
                "kind": None,
                "http_status": getattr(env, "status", None),
                "request_id": getattr(env, "request_id", None) or None,
            },
            "permission_hint": None,
            "manifest_ok": True,
            "expectation_ok": False,
            "network_ok": True,
        }
    return {
        "status": "READY",
        "capabilities": capabilities,
        "error": None,
        "permission_hint": None,
        "manifest_ok": True,
        "expectation_ok": True,
        "network_ok": True,
    }


def _probe_and_evaluate(normalized: Mapping[str, Any], *, token: str) -> dict[str, Any]:
    """对显式配置的端点发起唯一一次只读 GET capability。无重试、无写操作。"""
    probe_config = normalized["probe"]
    timeout_ms = int(probe_config["timeout_ms"])
    transport = ProbeTransport(
        normalized["service"]["base_url"],
        token=token,
        probe_version=probe_config["expected_probe_version"],
        retry=RetryPolicy(max_retries=0),
        timeouts=TimeoutMatrix(capability_ms=timeout_ms),
        max_response_bytes=MAX_RESPONSE_BYTES,
    )
    started = time.perf_counter()
    try:
        env = transport.send(
            "capability", "GET", probe_config["capability_path"],
            retry=False, timeout_ms=timeout_ms,
        )
    except ProbeError as exc:
        return _probe_failure(exc, latency_ms=int((time.perf_counter() - started) * 1000))
    except Exception as exc:  # noqa: BLE001 - 失败关闭，不输出异常正文/令牌
        latency_ms = int((time.perf_counter() - started) * 1000)
        return {
            "status": "PROBE_FAILED",
            "capabilities": None,
            "error": {
                "code": "PROBE_FAILED",
                "message": _STATUS_TEXT["PROBE_FAILED"],
                "issues": [f"未归类异常类型：{type(exc).__name__}"],
                "probe_error_symbol": None,
                "probe_error_code": None,
                "kind": None,
                "http_status": None,
                "request_id": None,
            },
            "permission_hint": None,
            "manifest_ok": None,
            "expectation_ok": None,
            "network_ok": False,
            "probe": {
                "http_status": None, "latency_ms": latency_ms,
                "request_id": None, "attempts": 1, "retries": 0,
            },
        }
    finally:
        transport.close()

    probe_info = {
        "http_status": env.status,
        "latency_ms": env.latency_ms,
        "request_id": env.request_id or None,
        "attempts": env.attempts,
        "retries": 0,
    }
    outcome = _check_manifest(env, normalized)
    outcome["probe"] = probe_info
    return outcome


# ---------------------------------------------------------------------------
# 主评估入口
# ---------------------------------------------------------------------------

def evaluate_readiness(
    config_path: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """校验配置并按需做一次只读探测；返回可直接序列化的脱敏报告。"""
    environment = dict(os.environ if env is None else env)
    cfg_path = Path(config_path)
    report = _base_report(cfg_path, generated_at)
    checks: list[dict[str, Any]] = []

    # 1) 读取配置文件；缺失/不可读 -> NOT_CONFIGURED（不联网）
    if not cfg_path.is_file():
        checks.append({"name": "config_file", "status": "blocked", "detail": "配置文件不存在或不是文件"})
        return _finalize(
            report, "NOT_CONFIGURED", checks,
            blocked_reasons=[_reason("CONFIG_MISSING", "未找到配置文件；未发起网络请求。", _STATUS_NEXT_ACTIONS["NOT_CONFIGURED"])],
            missing=[f"config:{_display_path(cfg_path)}"],
        )
    checks.append({"name": "config_file", "status": "passed", "detail": _display_path(cfg_path)})
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        checks.append({"name": "schema", "status": "blocked", "detail": "配置文件不可读"})
        return _finalize(
            report, "NOT_CONFIGURED", checks,
            blocked_reasons=[_reason("CONFIG_UNREADABLE", "配置文件无法按 UTF-8 读取；未发起网络请求。", _STATUS_NEXT_ACTIONS["NOT_CONFIGURED"])],
            missing=[f"config:{_display_path(cfg_path)}"],
        )
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        checks.append({"name": "schema", "status": "failed", "detail": "JSON 解析失败"})
        return _finalize(
            report, "INVALID_CONFIG", checks,
            validation_errors=[f"config: JSON 解析失败（第 {exc.lineno} 行，第 {exc.colno} 列）"],
            blocked_reasons=[_reason("INVALID_CONFIG", "配置不是合法 JSON；未发起网络请求。", _STATUS_NEXT_ACTIONS["INVALID_CONFIG"])],
        )

    # 2) 结构/字段校验；失败不联网
    validation = validate_config(raw)
    errors: list[str] = validation["errors"]
    missing: list[str] = list(validation["missing"])
    contract_mode = validation["contract_mode"]
    contract_known = validation["contract_known"]
    normalized = validation["normalized"]
    _apply_normalized(report, normalized, contract_mode, contract_known)

    auth_mode = normalized["service"]["auth_mode"]
    token_env = normalized["service"]["token_env"]
    token_needed = auth_mode == "bearer_env" and bool(token_env)
    token = str(environment.get(token_env, "") or "") if token_needed else ""
    if token_env:
        report["secrets"]["token_source"] = f"env:{token_env}"
    token_configured = bool(token) if token_needed else None
    report["secrets"]["token_configured"] = token_configured
    report["service"]["token_configured"] = token_configured

    if errors:
        checks.append({"name": "schema", "status": "failed", "detail": f"{len(errors)} 项配置错误"})
        report = _finalize(
            report, "INVALID_CONFIG", checks,
            validation_errors=errors,
            blocked_reasons=[_reason("INVALID_CONFIG", "配置未通过 sks-readiness/v1 校验；未发起网络请求。", _STATUS_NEXT_ACTIONS["INVALID_CONFIG"])],
        )
        return _redact_report(report, [token])
    checks.append({"name": "schema", "status": "passed", "detail": "sks-readiness/v1"})

    if contract_mode is None:
        checks.append({"name": "contract_mode", "status": "blocked", "detail": "未提供 contract.mode"})
    elif not contract_known:
        checks.append({"name": "contract_mode", "status": "blocked", "detail": "不在当前支持范围"})
    else:
        checks.append({"name": "contract_mode", "status": "passed", "detail": contract_mode})

    if missing:
        checks.append({"name": "prerequisites", "status": "blocked", "detail": f"缺少 {len(missing)} 项前提"})
    else:
        checks.append({"name": "prerequisites", "status": "passed", "detail": "配置与授权引用齐全"})

    if token_needed:
        if token:
            checks.append({"name": "credential_env", "status": "passed", "detail": f"{token_env} 已设置（值不输出）"})
        else:
            checks.append({"name": "credential_env", "status": "blocked", "detail": f"{token_env} 未设置"})
    elif auth_mode == "none":
        checks.append({"name": "credential_env", "status": "skipped", "detail": "auth.mode=none（仅允许回环）"})
    else:
        checks.append({"name": "credential_env", "status": "skipped", "detail": "not required"})

    blocked: list[dict[str, Any]] = []
    if contract_mode is not None and not contract_known:
        blocked.append(_reason(
            "CONTRACT_UNKNOWN",
            f"contract.mode 不在当前支持范围（仅支持 {list(SUPPORTED_CONTRACT_MODES)}）；未猜测协议、未发起网络请求。",
            _STATUS_NEXT_ACTIONS["CONTRACT_UNKNOWN"],
        ))
    if missing:
        blocked.append(_reason(
            "PREREQUISITES_MISSING",
            "仍有甲方待提供、占位符或未确认前提：" + "、".join(missing) + "；未发起网络请求。",
            _STATUS_NEXT_ACTIONS["NOT_CONFIGURED"],
        ))
    if token_needed and not token:
        missing = [*missing, f"env:{token_env}"]
        blocked.append(_reason(
            "AUTH_ENV_MISSING",
            f"环境变量 {token_env} 未设置；拒绝以空令牌调用、未发起网络请求。",
            _STATUS_NEXT_ACTIONS["NOT_CONFIGURED"],
        ))

    if contract_mode is not None and not contract_known:
        report = _finalize(report, "CONTRACT_UNKNOWN", checks, blocked_reasons=blocked, missing=missing)
        return _redact_report(report, [token])
    if missing:
        report = _finalize(report, "NOT_CONFIGURED", checks, blocked_reasons=blocked, missing=missing)
        return _redact_report(report, [token])

    # 3) 唯一一次只读探测
    report["network_attempted"] = True
    report["probe"]["attempted"] = True
    outcome = _probe_and_evaluate(normalized, token=token)
    report["probe"].update(outcome.get("probe") or {})
    report["capabilities"] = outcome.get("capabilities")
    report["error"] = outcome.get("error")
    report["permission_hint"] = outcome.get("permission_hint")
    status = str(outcome["status"])

    if outcome.get("network_ok"):
        http_status = report["probe"].get("http_status")
        checks.append({
            "name": "network_probe", "status": "passed",
            "detail": f"收到 HTTP {http_status}" if http_status else "收到探针响应",
        })
    else:
        checks.append({"name": "network_probe", "status": "failed", "detail": "未收到 HTTP 响应（连接失败/超时）"})
    if outcome.get("manifest_ok") is None:
        checks.append({"name": "capability_manifest", "status": "skipped", "detail": "未取得可解析的 capability 清单"})
    elif outcome.get("manifest_ok"):
        checks.append({"name": "capability_manifest", "status": "passed", "detail": "包络/版本/清单结构有效"})
    else:
        checks.append({"name": "capability_manifest", "status": "failed", "detail": "响应不符合既有 capability 契约"})
    if outcome.get("expectation_ok") is None:
        checks.append({"name": "expected_read_only_capabilities", "status": "skipped", "detail": "未进入期望能力核对"})
    elif outcome.get("expectation_ok"):
        checks.append({"name": "expected_read_only_capabilities", "status": "passed", "detail": "期望的只读探针/模式/scope 均已声明"})
    else:
        checks.append({"name": "expected_read_only_capabilities", "status": "failed", "detail": "目标未声明全部期望的只读能力"})

    if status == "READY":
        report = _finalize(report, status, checks)
    else:
        report = _finalize(
            report, status, checks,
            blocked_reasons=[_reason(status, _STATUS_TEXT[status], _STATUS_NEXT_ACTIONS[status])],
        )
    return _redact_report(report, [token])


# ---------------------------------------------------------------------------
# Markdown 报告
# ---------------------------------------------------------------------------

def _md(value: Any, *, limit: int = 300) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        if not value:
            return "（空）"
        return "、".join(_md(item, limit=limit) for item in value)
    if isinstance(value, Mapping):
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            text = str(value)
    else:
        text = str(value)
    text = text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _md_table(rows: Sequence[tuple[str, Any]]) -> list[str]:
    lines = ["| 项 | 值 |", "|---|---|"]
    for key, value in rows:
        lines.append(f"| {_md(key)} | {_md(value)} |")
    return lines


def render_markdown(report: Mapping[str, Any]) -> str:
    """把评估报告渲染为可直接留档/转发的 Markdown（不输出令牌值）。"""
    status = str(report.get("status") or "")
    target = report.get("target") or {}
    contract = report.get("contract") or {}
    service = report.get("service") or {}
    probe = report.get("probe") or {}
    secrets = report.get("secrets") or {}
    capabilities = report.get("capabilities")
    error = report.get("error")
    hint = report.get("permission_hint")

    lines: list[str] = [
        "# F7 SKS 只读就绪检查报告（通用前置检查）",
        "",
        f"- 结论状态：**{_md(status)}**（退出码 {_md(report.get('exit_code'))}）",
        f"- 通用只读前置就绪：{'是' if report.get('ready') else '否'}",
        "- 官方 SKS 接入完成：否（本工具不判定，也不证明）",
        f"- 甲方资格：{_md(report.get('owner_qualification'))}（{_md(report.get('qualification_note'))}）",
        "- 只读检查：是；实际写操作：无",
        f"- 生成时间（UTC）：{_md(report.get('generated_at'))}",
        f"- 配置文件：`{_md((report.get('config') or {}).get('path'))}`",
        "",
        "> **边界声明**：" + DISCLAIMER,
        "",
        "## 1. 目标与契约",
        "",
        *_md_table([
            ("目标 id", target.get("id")),
            ("目标名称", target.get("display_name")),
            ("contract.mode", contract.get("mode")),
            ("当前支持该 mode", contract.get("supported")),
            ("甲方正式契约已提供", contract.get("official_contract_supplied")),
            ("正式契约引用", contract.get("official_contract_ref")),
            ("只读授权引用", contract.get("authorization_ref")),
        ]),
        "",
        "## 2. 服务与凭据",
        "",
        *_md_table([
            ("base_url", service.get("base_url")),
            ("host / port", f"{service.get('host') or '—'}:{service.get('port') or '—'}"),
            ("回环地址", service.get("loopback")),
            ("auth.mode", service.get("auth_mode")),
            ("令牌环境变量", service.get("token_env")),
            ("环境变量已设置（不输出值）", service.get("token_configured")),
        ]),
        "",
        "## 3. 检查项",
        "",
        "| 检查 | 结果 | 说明 |",
        "|---|---|---|",
    ]
    for check in report.get("checks") or []:
        lines.append(f"| {_md(check.get('name'))} | {_md(check.get('status'))} | {_md(check.get('detail'))} |")
    if not report.get("checks"):
        lines.append("| — | — | — |")

    lines += ["", "## 4. 阻塞原因 / 缺失前提 / 校验错误", ""]
    missing = report.get("missing_prerequisites") or []
    blocked = report.get("blocked_reasons") or []
    validation_errors = report.get("validation_errors") or []
    if missing:
        lines.append("**缺失前提（missing_prerequisites）**")
        lines += [f"- `{_md(item)}`" for item in missing]
        lines.append("")
    if validation_errors:
        lines.append("**配置校验错误（validation_errors）**")
        lines += [f"- {_md(item)}" for item in validation_errors]
        lines.append("")
    if blocked:
        lines.append("**阻塞原因（blocked_reasons）**")
        for item in blocked:
            lines.append(f"- `{_md(item.get('code'))}`：{_md(item.get('message'), limit=600)}")
        lines.append("")
    if not (missing or blocked or validation_errors):
        lines.append("无。")
        lines.append("")

    lines += ["## 5. 能力发现（目标自报）", ""]
    if isinstance(capabilities, Mapping):
        expectation = capabilities.get("expectation") or {}
        lines += _md_table([
            ("清单来源", capabilities.get("source")),
            ("probe_version", capabilities.get("probe_version")),
            ("probes", capabilities.get("probes")),
            ("modes", capabilities.get("modes")),
            ("scopes", capabilities.get("scopes")),
            ("fields", capabilities.get("fields")),
            ("声明可达指标（不等于已测量）", capabilities.get("declared_reachable_metrics")),
            ("声明不可达指标数量", capabilities.get("declared_na_metric_count")),
            ("期望的只读探针", expectation.get("required_probes")),
            ("期望的模式", expectation.get("required_modes")),
            ("期望的 scope", expectation.get("required_scopes")),
            ("期望满足", expectation.get("satisfied")),
            ("缺失的只读探针", expectation.get("missing_probes")),
            ("缺失的模式", expectation.get("missing_modes")),
            ("缺失的 scope", expectation.get("missing_scopes")),
        ])
        lines += ["", f"> {capabilities.get('note')}", ""]
        warnings = capabilities.get("warnings") or []
        if warnings:
            lines.append("**清单告警**")
            lines += [f"- {_md(item, limit=500)}" for item in warnings]
            lines.append("")
        defects = capabilities.get("manifest_defects") or []
        if defects:
            lines.append("**既有一致性检查缺陷（仅登记，不自动改写）**")
            for item in defects:
                if isinstance(item, Mapping):
                    lines.append(f"- `{_md(item.get('kind'))}`：{_md(item.get('note'), limit=500)}")
                else:
                    lines.append(f"- {_md(item)}")
            lines.append("")
    else:
        lines.append("未取得有效的 capability 清单（探测未成功或响应不符合既有契约）。")
        lines.append("")

    lines += ["## 6. 只读探测结果与错误", ""]
    lines += _md_table([
        ("是否发起网络请求", probe.get("attempted")),
        ("请求", f"{probe.get('method') or 'GET'} {probe.get('path') or '—'}"),
        ("超时（ms）", probe.get("timeout_ms")),
        ("HTTP 状态", probe.get("http_status")),
        ("耗时（ms）", probe.get("latency_ms")),
        ("request_id", probe.get("request_id")),
        ("尝试次数 / 重试次数", f"{probe.get('attempts')} / {probe.get('retries')}"),
        ("实际写操作", report.get("write_operations_performed") or "（无）"),
    ])
    lines.append("")
    if isinstance(error, Mapping):
        lines.append("**错误摘要**")
        lines += _md_table([
            ("错误码", error.get("code")),
            ("说明", error.get("message")),
            ("探针错误码 / 符号", f"{error.get('probe_error_code')} / {error.get('probe_error_symbol')}"),
            ("kind", error.get("kind")),
            ("HTTP 状态", error.get("http_status")),
            ("request_id", error.get("request_id")),
            ("issues", error.get("issues")),
        ])
        lines.append("")
    if isinstance(hint, Mapping):
        lines.append("**权限失效提示（permission_hint）**")
        lines += _md_table([
            ("kind", hint.get("kind")),
            ("服务端信号（枚举）", hint.get("server_signal")),
            ("可能已过期/被回收", hint.get("possible_expired_or_revoked")),
            ("说明", hint.get("message")),
            ("注意", hint.get("note")),
        ])
        lines.append("")
        for item in hint.get("next_actions") or []:
            lines.append(f"- {_md(item, limit=500)}")
        lines.append("")

    lines += ["## 7. 下一步", ""]
    next_actions = report.get("next_actions") or []
    if next_actions:
        lines += [f"{index}. {_md(item, limit=600)}" for index, item in enumerate(next_actions, 1)]
    else:
        lines.append("无。")
    lines += [
        "",
        "## 8. 已验证 / 未验证边界",
        "",
        "- 只有状态为 READY 时，本报告才证明：显式配置齐全；现有 probe 只读 capability 接口可达；返回包络与清单结构有效；声明的只读能力满足期望。",
        "- 本报告**不证明**：SKS 官方契约/服务接入完成；甲方资格；真实 query/retrieve 执行；题库/语料绑定与版本指纹；受控变更；消费者回读；撤销/恢复；两周期收益；11-P02 闭环。",
        "- 本工具只调用一次 `GET /probe/v1/capability`，不调用 query/retrieve/audit，更不调用 inject/rollback；`write_operations_performed` 恒为空。",
        f"- 凭据只来自环境变量 `{_md(secrets.get('token_source')) or '—'}`；本报告不包含令牌值（`token_value_included={_md(secrets.get('token_value_included'))}`）。",
        "",
    ]
    return "\n".join(lines)


__all__ = [
    "CONTRACT_MODE", "DEFAULT_CAPABILITY_PATH", "DISCLAIMER", "EXAMPLE_CONFIG",
    "EXIT_CODES", "OWNER_QUALIFICATION", "REPORT_SCHEMA_VERSION", "SCHEMA_VERSION",
    "SUPPORTED_CONTRACT_MODES", "evaluate_readiness", "render_markdown", "validate_config",
]
