"""Isolated-injection drill contract, state and cleanup verification (N4).

Evaluator reply (2026-12-23) authorises only the FastGPT ``__eval_inject__``
isolated collection for an inject → behaviour check → rollback drill.  It is
not a formal corpus/config change and does not prove long-term capability.
This module turns that reply into explicit, default-closed gates and a
deterministic cleanup/verification contract.  It never stores credentials in
reports, logs or the capability catalog.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
import json
import os

DRILL_SCHEMA = "openkb.injection-drill.v1"
STATE_SCHEMA = "openkb.injection-drill-state.v1"
DEFAULT_SCOPE = "__eval_inject__"
DEFAULT_HEADER = {"name": "X-Inject-Env", "value": "test"}
ROUTES = {
    "inject": "POST /probe/v1/inject",
    "rollback": "POST /probe/v1/inject:rollback",
    "rollback_compat": "POST /probe/v1/inject/rollback",
}
CLEANUP_STEPS = [
    "仅使用唯一 doc_id/label 向 __eval_inject__ 注入测试文档；清点 accepted_ids 与 cleanup_token（令牌只留内存/受控状态，不写日志或报告）。",
    "注入后核对 /probe/v1/query 或 /retrieve 确实召回注入文档；行为变化仅归因于隔离测试集合，不代表正式语料/检索能力变化。",
    "使用同一 cleanup_token 调用 inject:rollback（兼容 inject/rollback）；服务 Bearer 头与 cleanup_token 同时存在。",
    "回读 accepted_ids、cleaned_ids、residual 与 /probe/v1/audit 的 corpus_stats；核对集合相等、residual=0、版本/文档数/块数回到基线。",
    "以同一 cleanup_token 重复清理，确认幂等（residual=0 或 already_rolled_back）且不产生新副作用。",
    "若清理响应不明确/中断/残差非 0：立即停止后续写入，保留 cleanup_token 对应的受控恢复上下文并重试同一清理；仍不明确交管理方核对，不得进入收益判断。",
]
FORBIDDEN = [
    "不得修改正式语料、检索配置或重排策略（本次未开放）",
    "不得用临时注入效果登记为长期能力提升或 FastGPT 收益",
    "不得把 auth_token/cleanup_token/服务 Bearer 写入代码、文档、普通日志或交接证据",
    "不得在测试集合之外注入；不得批量或压测；不得在窗口/凭证/成对授权未确认时写入",
]


def _load(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"injection drill config must be an object: {path}")
    return data


def _truthy(value: Any) -> bool:
    return value is True


def build_injection_state(
    settings: Any, *, env: Mapping[str, str] | None = None,
    root: str | Path | None = None, config_path: str | Path | None = None,
) -> dict[str, Any]:
    environment = os.environ if env is None else env
    root_path = Path(root).resolve() if root is not None else Path.cwd()
    config_file = Path(config_path).resolve() if config_path else root_path / "config" / "injection_drill.json"
    try:
        cfg = _load(config_file) or {}
    except Exception as exc:  # noqa: BLE001
        cfg = {"_error": f"{type(exc).__name__}: {exc}"}
    window = cfg.get("window") if isinstance(cfg.get("window"), Mapping) else {}
    server_env = str(cfg.get("server_bearer_env") or "OPENKB_EVALAGENT_PROBE_TOKEN")
    inject_env = str(
        (cfg.get("inject_token_env") or "")
        or getattr(getattr(settings, "services", None), "probe", None).inject_token_env
        or "OPENKB_EVAL_INJECT_AUTH_TOKEN"
    )
    server_token_present = bool(str(environment.get(server_env, "") or "").strip())
    inject_token_present = bool(str(environment.get(inject_env, "") or "").strip())
    window_start = str(window.get("start") or "")
    window_end = str(window.get("end") or "")
    window_confirmed = _truthy(window.get("confirmed")) and bool(window_start and window_end)
    paired = bool(cfg.get("paired_cleanup_authorized") is True)
    actual_write = bool(cfg.get("actual_write_authorized") is True)
    action_enabled = bool(getattr(getattr(settings, "action", None), "inject_enabled", False))
    credentials = server_token_present and inject_token_present
    paired_authorized = bool(action_enabled and paired and actual_write)
    evidence_path_raw = str(cfg.get("drill_evidence") or "results/injection_drill/latest.json")
    evidence_path = Path(evidence_path_raw)
    if not evidence_path.is_absolute():
        evidence_path = root_path / evidence_path
    drill = _load_evidence(evidence_path)
    gates = {
        "protocol_known": True,
        "scope": str(cfg.get("scope") or DEFAULT_SCOPE),
        "environment_header": dict(cfg.get("environment_header") or DEFAULT_HEADER),
        "routes": dict(ROUTES),
        "window_configured": bool(window_start and window_end),
        "window_confirmed": window_confirmed,
        "window_start": window_start or None,
        "window_end": window_end or None,
        "window_timezone": str(window.get("timezone") or "Asia/Shanghai"),
        "server_bearer_env": server_env,
        "server_bearer_configured": server_token_present,
        "inject_token_env": inject_env,
        "inject_token_configured": inject_token_present,
        "credentials_available": credentials,
        "action_inject_enabled": action_enabled,
        "paired_cleanup_authorized": paired_authorized,
        "actual_write_authorized": actual_write,
        "drill_passed": bool(drill and drill.get("ok")),
    }
    gates["ready_for_execution"] = bool(
        gates["window_confirmed"] and credentials and paired_authorized
        and gates["scope"] == DEFAULT_SCOPE
    )
    return {
        "schema": STATE_SCHEMA,
        "config_file": str(config_file),
        "config_loaded": not bool(cfg.get("_error")),
        "config_error": cfg.get("_error"),
        "authority": cfg.get("authority"),
        "gates": gates,
        "drill_evidence": {
            "path": str(evidence_path),
            "exists": drill is not None,
            "passed": bool(drill and drill.get("ok")),
            "summary": _redact_evidence(drill) if drill else None,
        },
        "paired_cleanup": {
            "required": True,
            "cleanup_token_required": True,
            "server_bearer_required": True,
            "inject_auth_token_required": True,
            "environment_header_required": True,
            "rollback_repeat_idempotent": True,
            "residual_requirement": 0,
            "on_timeout": "使用同一 cleanup_token 重试 inject:rollback；不重复注入；清理不明时停止后续写入并交管理方",
        },
        "cleanup_steps": list(CLEANUP_STEPS),
        "forbidden": list(FORBIDDEN),
        "note": cfg.get("note") or "默认关闭；仅以明确窗口/凭证/成对授权开启；本模块不发起任何写入。",
    }


def _load_evidence(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _redact_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Only safe aggregate fields; never cleanup/auth/service tokens."""
    safe = {
        "schema": evidence.get("schema"),
        "ok": evidence.get("ok"),
        "at": evidence.get("at"),
        "scope": evidence.get("scope"),
        "accepted_ids": list(evidence.get("accepted_ids") or []),
        "cleaned_ids": list(evidence.get("cleaned_ids") or []),
        "residual": list(evidence.get("residual") or []) if isinstance(evidence.get("residual"), list) else evidence.get("residual"),
        "residual_count": evidence.get("residual_count"),
        "audit_before": evidence.get("audit_before"),
        "audit_after": evidence.get("audit_after"),
        "repeat_cleanup": evidence.get("repeat_cleanup"),
        "checks": evidence.get("checks"),
    }
    return {k: v for k, v in safe.items() if v is not None}


def verify_cleanup_evidence(
    *, accepted_ids: list[str], cleaned_ids: list[str],
    residual: Any, audit_before: Mapping[str, Any] | None = None,
    audit_after: Mapping[str, Any] | None = None,
    repeat_cleanup: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure cleanup verification for an inject/rollback drill result.

    Caller passes only IDs/aggregates, never tokens.  ``residual`` may be an
    integer (0 expected) or a list of leftover IDs (empty expected).
    """
    accepted = [str(x) for x in accepted_ids]
    cleaned = [str(x) for x in cleaned_ids]
    checks: dict[str, bool] = {}
    reasons: list[str] = []
    checks["accepted_nonempty"] = bool(accepted)
    if not accepted:
        reasons.append("accepted_ids 为空：注入未生效或没有可核对凭证")
    checks["ids_equal"] = sorted(accepted) == sorted(cleaned)
    if not checks["ids_equal"]:
        reasons.append("accepted_ids 与 cleaned_ids 不一致")
    checks["duplicates_exact"] = len(accepted) == len(set(accepted)) and len(cleaned) == len(set(cleaned))
    if not checks["duplicates_exact"]:
        reasons.append("accepted_ids/cleaned_ids 存在重复，无法确认精确清理")
    if isinstance(residual, list):
        residual_ids = [str(x) for x in residual]
        checks["residual_zero"] = not residual_ids
        if residual_ids:
            reasons.append(f"residual 非空：{residual_ids[:8]}")
    elif isinstance(residual, (int, float)) and not isinstance(residual, bool):
        checks["residual_zero"] = int(residual) == 0
        if int(residual) != 0:
            reasons.append(f"residual={residual} 非 0")
    else:
        checks["residual_zero"] = False
        reasons.append("缺少可解释的 residual 字段")
    if audit_before is not None or audit_after is not None:
        before = dict(audit_before or {})
        after = dict(audit_after or {})
        comparable_keys = ("version_hash", "n_docs", "n_chunks", "corpus_version")
        mismatches = [
            k for k in comparable_keys
            if k in before or k in after
            if before.get(k) != after.get(k)
        ]
        checks["audit_restored"] = not mismatches
        if mismatches:
            reasons.append("audit corpus_stats 未恢复到注入前：" + ",".join(mismatches))
    else:
        checks["audit_restored"] = False
        reasons.append("缺少注入前后 audit.corpus_stats 对照")
    repeat = dict(repeat_cleanup or {})
    repeat_residual = repeat.get("residual")
    repeated_ok = (
        (repeat_residual in (0, [], None) if repeat else False)
        and (repeat.get("already_rolled_back") is True or repeat.get("residual") in (0, []))
    )
    checks["repeat_cleanup_idempotent"] = bool(repeated_ok)
    if not repeated_ok:
        reasons.append("重复清理未证明幂等（需 residual=0 或 already_rolled_back）")
    ok = all(checks.values())
    return {
        "schema": "openkb.injection-cleanup-verification.v1",
        "ok": ok,
        "checks": checks,
        "reasons": reasons,
        "accepted_count": len(accepted),
        "cleaned_count": len(cleaned),
        "residual_ids": list(residual) if isinstance(residual, list) else [],
        "next_action": (
            "清理验证通过：可记录演练证据；不得用于长期能力/收益结论"
            if ok else
            "清理未证实：停止后续写入；使用同一 cleanup_token 重试清理并回读；仍不明确交管理方"
        ),
    }


def verify_drill_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Verify a persisted drill payload and return a token-free summary."""
    result = verify_cleanup_evidence(
        accepted_ids=list(payload.get("accepted_ids") or []),
        cleaned_ids=list(payload.get("cleaned_ids") or []),
        residual=payload.get("residual"),
        audit_before=payload.get("audit_before"),
        audit_after=payload.get("audit_after"),
        repeat_cleanup=payload.get("repeat_cleanup"),
    )
    scope_ok = str(payload.get("scope") or "") == DEFAULT_SCOPE
    result["scope_ok"] = scope_ok
    result["ok"] = bool(result["ok"] and scope_ok)
    if not scope_ok:
        result["reasons"].append("scope 不是授权的 __eval_inject__")
    result["safe_summary"] = _redact_evidence({**payload, "ok": result["ok"]})
    return result


__all__ = [
    "CLEANUP_STEPS", "DEFAULT_HEADER", "DEFAULT_SCOPE", "DRILL_SCHEMA",
    "FORBIDDEN", "ROUTES", "build_injection_state", "verify_cleanup_evidence",
    "verify_drill_payload",
]
