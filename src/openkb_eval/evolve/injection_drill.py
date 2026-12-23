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
import uuid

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
    execution_blockers: list[str] = []
    if gates["scope"] != DEFAULT_SCOPE:
        execution_blockers.append("scope_not_isolated")
    if not window_confirmed:
        execution_blockers.append("window_not_final_confirmed")
    if not server_token_present:
        execution_blockers.append("server_bearer_token_not_configured")
    if not inject_token_present:
        execution_blockers.append("inject_auth_token_not_configured")
    if not action_enabled:
        execution_blockers.append("action.inject_enabled_false")
    if not paired:
        execution_blockers.append("paired_cleanup_authorized_false")
    if not actual_write:
        execution_blockers.append("actual_write_authorized_false")
    return {
        "schema": STATE_SCHEMA,
        "config_file": str(config_file),
        "config_loaded": not bool(cfg.get("_error")),
        "config_error": cfg.get("_error"),
        "authority": cfg.get("authority"),
        "authorization": dict(cfg.get("authorization") or {}),
        "gates": gates,
        "execution_blockers": execution_blockers,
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


def _audit_snapshot(client: Any, timeout_ms: int) -> dict[str, Any]:
    """Read only corpus_stats via /probe/v1/audit; never stores changelog text."""
    observation = client.call("probe.audit", {"scopes": ["corpus_stats"]}, timeout_ms=timeout_ms)
    data = observation.data() if hasattr(observation, "data") else {}
    stats = data.get("corpus_stats") if isinstance(data, Mapping) else {}
    if not isinstance(stats, Mapping):
        return {}
    return {
        key: stats.get(key)
        for key in ("version_hash", "corpus_version", "corpus_sha256", "n_docs", "n_chunks")
        if key in stats
    }


def build_drill_plan(
    settings: Any, *, env: Mapping[str, str] | None = None,
    root: str | Path | None = None, config_path: str | Path | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Dry-run plan: reads config/env presence only; **never opens a network socket**."""
    environment = os.environ if env is None else env
    state = build_injection_state(settings, env=environment, root=root, config_path=config_path)
    gates = state["gates"]
    resolved_base = str(
        base_url
        or environment.get("OPENKB_EVALAGENT_PROBE_BASE_URL")
        or getattr(getattr(settings, "services", None), "probe", None).base_url
        or "http://127.0.0.1:8110"
    )
    return {
        "schema": "openkb.injection-drill-plan.v1",
        "dry_run": True,
        "at": datetime.now(timezone.utc).isoformat(),
        "scope": gates["scope"],
        "base_url": resolved_base,
        "endpoints": dict(ROUTES),
        "environment_header": dict(gates["environment_header"]),
        "window": {
            "start": gates["window_start"], "end": gates["window_end"],
            "timezone": gates["window_timezone"], "confirmed": gates["window_confirmed"],
        },
        "ready_for_execution": gates["ready_for_execution"],
        "blockers": list(state["execution_blockers"]),
        "gates": gates,
        "authority": state["authority"],
        "authorization": state["authorization"],
        "tokens_required_env": [gates["server_bearer_env"], gates["inject_token_env"]],
        "eval_requirements": {
            "d22_both_tokens": "服务 Bearer（所有 /probe/v1/*）+ 注入专用 auth_token（仅 inject）+ X-Inject-Env: test",
            "paired_cleanup": "同一 cleanup_token 回滚；accepted_ids==cleaned_ids；residual=0；audit.corpus_stats 恢复；重复清理幂等",
            "behavior_check": "inject 后用 /probe/v1/retrieve 验证唯一 doc_id 进入结果；只证明隔离测试文档行为，不证明长期能力/收益",
            "explicitly_out_of_scope": "hnu_grad.corpus 版本切换、正式语料/检索配置/重排策略变更",
        },
        "steps": list(CLEANUP_STEPS),
        "cleanup": state["paired_cleanup"],
        "forbidden": list(FORBIDDEN),
        "note": "dry-run 只读配置/环境变量存在性，不连接网络、不输出 token；execute_injection_drill 仅在 ready_for_execution=true 时才会发起真实请求。",
    }


def _safe_error(exc: BaseException) -> str:
    code = getattr(exc, "error_code", None)
    return f"{type(exc).__name__}" + (f": {code}" if code else "")


PENDING_SCHEMA = "openkb.injection-drill-pending.v1"


def default_recovery_dir() -> Path:
    """Private recovery state lives outside the repository by default."""
    override = str(os.environ.get("OPENKB_EVAL_INJECTION_RECOVERY_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".openkb-eval" / "injection_drill"


def _write_pending_state(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomic 0600 pending-cleanup state; only place a cleanup_token may live."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _remove_pending_state(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def execute_injection_drill(
    settings: Any, *, env: Mapping[str, str] | None = None,
    root: str | Path | None = None, config_path: str | Path | None = None,
    base_url: str | None = None, transport: Any = None,
    timeout_ms: int = 30000, now: datetime | None = None,
    label_prefix: str = "b-side-injection-drill",
    doc_text: str | None = None,
    recovery_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run one guarded inject → retrieve-behavior check → rollback → audit drill.

    Default-closed: when any gate is open/credential missing this returns a
    blocked plan result **without creating a client or opening a socket**.
    The inject token stays in memory; after inject succeeds the cleanup_token
    is written atomically to a 0600 pending-state file **outside the repo**
    (``recovery_dir`` / ``OPENKB_EVAL_INJECTION_RECOVERY_DIR`` / home state
    dir) and removed only after verified cleanup, so an interrupted run can
    be recovered with ``recover_pending_drill``.  Returned evidence contains
    IDs/aggregates only (never any token).  This never performs a formal
    corpus/config change and never yields a long-term capability or gain
    conclusion.
    """
    environment = os.environ if env is None else env
    state = build_injection_state(settings, env=environment, root=root, config_path=config_path)
    gates = state["gates"]
    if not gates["ready_for_execution"]:
        return {
            "schema": DRILL_SCHEMA, "ok": False, "blocked": True,
            "at": (now or datetime.now(timezone.utc)).isoformat(),
            "scope": gates["scope"], "gates": gates,
            "blockers": list(state["execution_blockers"]),
            "execution_blockers": list(state["execution_blockers"]),
            "authorization": state["authorization"],
            "note": "门禁未全部打开：未创建网络客户端、未发起任何 inject/rollback。",
        }
    server_token = str(environment.get(gates["server_bearer_env"], "") or "").strip()
    inject_token = str(environment.get(gates["inject_token_env"], "") or "").strip()
    if not server_token or not inject_token:
        return {
            "schema": DRILL_SCHEMA, "ok": False, "blocked": True,
            "at": (now or datetime.now(timezone.utc)).isoformat(),
            "scope": gates["scope"], "gates": gates,
            "blockers": ["credentials_missing_at_execute"],
            "note": "凭证在读取时缺失：未创建网络客户端。",
        }
    resolved_base = str(
        base_url
        or environment.get("OPENKB_EVALAGENT_PROBE_BASE_URL")
        or getattr(getattr(settings, "services", None), "probe", None).base_url
        or "http://127.0.0.1:8110"
    )
    started = now or datetime.now(timezone.utc)
    nonce = uuid.uuid4().hex
    doc_id = f"{label_prefix}-doc-{nonce[:20]}"
    label = f"{label_prefix}-{started.strftime('%Y%m%dT%H%M%SZ')}-{nonce[:8]}"
    text = doc_text or f"isolated injection drill {nonce[:12]} marker"
    docs = [{"doc_id": doc_id, "text": text}]
    recovery_root = Path(recovery_dir).expanduser() if recovery_dir is not None else default_recovery_dir()
    pending_path = recovery_root / f"pending-{label}.json"
    try:
        recovery_root.mkdir(parents=True, exist_ok=True)
        probe = recovery_root / f".write-probe-{nonce}"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return {
            "schema": DRILL_SCHEMA, "ok": False, "blocked": True,
            "at": started.isoformat(), "scope": gates["scope"], "gates": gates,
            "blockers": ["recovery_state_not_writable"],
            "note": f"无法在仓库外恢复目录写 pending 清理状态（{_safe_error(exc)}）；未创建网络客户端、未注入。",
        }
    from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport

    client = HttpxReadOnlyProbeTransport(
        resolved_base, server_token, is_mock=False, transport=transport,
        inject_token=inject_token, audit_timeout_ms=timeout_ms,
        inject_timeout_ms=timeout_ms, rollback_timeout_ms=timeout_ms,
        retrieve_timeout_ms=timeout_ms,
    )
    evidence: dict[str, Any] = {
        "schema": DRILL_SCHEMA, "at": started.isoformat(), "scope": gates["scope"],
        "label": label, "doc_id": doc_id,
        "accepted_ids": [], "cleaned_ids": [], "rejected": [],
        "residual": None, "audit_before": {}, "audit_after": {},
        "repeat_cleanup": {}, "behavior": {}, "checks": {}, "reasons": [],
        "ok": False, "stage": "init",
        "recovery": {"pending": False, "path": None, "state_dir_outside_repo": str(recovery_root)},
        "authorization": {
            "eval_side_in_principle": bool(state["authorization"].get("eval_side_in_principle")),
            "scope": gates["scope"], "out_of_scope": list(state["authorization"].get("explicitly_not_authorized") or []),
        },
        "note": "隔离测试文档注入演练：不修改正式语料/检索配置；不用于长期能力/收益结论；返回不含任何 token。",
    }
    cleanup_token: str | None = None
    try:
        evidence["stage"] = "audit_before"
        evidence["audit_before"] = _audit_snapshot(client, timeout_ms)
        evidence["stage"] = "inject"
        inject_obs = client.call(
            "probe.inject", {"docs": docs, "label": label, "auth_token": inject_token}, timeout_ms=timeout_ms,
        )
        inject_data = inject_obs.data()
        cleanup_token = str(
            inject_data.get("cleanup_token") or inject_data.get("rollback_token") or inject_data.get("token") or ""
        ).strip()
        evidence["accepted_ids"] = [str(x) for x in (inject_data.get("accepted_ids") or [])]
        evidence["rejected"] = list(inject_data.get("rejected") or [])
        if not cleanup_token:
            raise RuntimeError("inject response missing cleanup_token")
        # Persist recovery state BEFORE behavior check/rollback; removed only
        # once cleanup is fully verified (including idempotent repeat).
        _write_pending_state(pending_path, {
            "schema": PENDING_SCHEMA, "at": started.isoformat(), "scope": gates["scope"],
            "base_url": resolved_base, "label": label, "doc_id": doc_id,
            "accepted_ids": list(evidence["accepted_ids"]),
            "cleanup_token": cleanup_token,
            "audit_before": evidence["audit_before"],
            "pid": os.getpid(),
        })
        evidence["recovery_state_persisted"] = True
        evidence["stage"] = "behavior_check"
        behavior = {"attempted": True, "verified": False, "query": text, "top_doc_ids": [], "doc_id": doc_id}
        try:
            retrieve = client.call("probe.retrieve", {"query": text, "k": 5, "timeout_ms": timeout_ms}, timeout_ms=timeout_ms)
            chunks = retrieve.data().get("chunks") or []
            top = [str(c.get("doc_id")) for c in chunks if isinstance(c, Mapping) and c.get("doc_id")]
            behavior.update({"top_doc_ids": top, "verified": doc_id in top})
        except Exception as exc:  # noqa: BLE001 - behavior check failure still triggers cleanup
            behavior["error"] = _safe_error(exc)
        evidence["behavior"] = behavior
        evidence["stage"] = "rollback"
        rollback = client.call("probe.rollback", {"cleanup_token": cleanup_token}, timeout_ms=timeout_ms)
        rb = rollback.data()
        evidence["cleaned_ids"] = [str(x) for x in (rb.get("cleaned_ids") or [])]
        evidence["residual"] = rb.get("residual")
        evidence["already_rolled_back_first"] = bool(rb.get("already_rolled_back"))
        evidence["stage"] = "audit_after"
        evidence["audit_after"] = _audit_snapshot(client, timeout_ms)
        evidence["stage"] = "repeat_cleanup"
        repeat = client.call("probe.rollback", {"cleanup_token": cleanup_token}, timeout_ms=timeout_ms)
        repeat_data = repeat.data()
        evidence["repeat_cleanup"] = {
            "residual": repeat_data.get("residual"),
            "already_rolled_back": bool(repeat_data.get("already_rolled_back")),
        }
        verification = verify_cleanup_evidence(
            accepted_ids=evidence["accepted_ids"], cleaned_ids=evidence["cleaned_ids"],
            residual=evidence["residual"], audit_before=evidence["audit_before"],
            audit_after=evidence["audit_after"], repeat_cleanup=evidence["repeat_cleanup"],
        )
        evidence["checks"] = verification["checks"]
        evidence["reasons"] = list(verification["reasons"])
        if not behavior["verified"]:
            evidence["reasons"].append("行为验证未确认注入 doc_id 进入 /probe/v1/retrieve 前 5 条")
        evidence["ok"] = bool(verification["ok"] and behavior["verified"] and not evidence["rejected"])
        evidence["stage"] = "completed" if evidence["ok"] else "cleanup_unverified_or_behavior_missing"
        evidence["cleanup_verified"] = bool(verification["ok"])
        if verification["ok"]:
            _remove_pending_state(pending_path)
        evidence["recovery"] = {
            "pending": pending_path.is_file(),
            "path": str(pending_path) if pending_path.is_file() else None,
            "state_dir_outside_repo": str(recovery_root),
        }
    except Exception as exc:  # noqa: BLE001 - never leak tokens; cleanup attempt below
        evidence["stage"] = f"error:{evidence['stage']}"
        evidence["error"] = _safe_error(exc)
        evidence["ok"] = False
        if cleanup_token:
            # Best-effort paired cleanup; keep failures in evidence, never claim success.
            try:
                rollback = client.call(
                    "probe.rollback", {"cleanup_token": cleanup_token}, timeout_ms=timeout_ms,
                )
                rb = rollback.data()
                evidence["cleaned_ids"] = [str(x) for x in (rb.get("cleaned_ids") or [])]
                evidence["residual"] = rb.get("residual")
                evidence["cleanup_attempted_after_error"] = True
                evidence["cleanup_verified"] = bool(
                    isinstance(evidence["residual"], int) and evidence["residual"] == 0
                    and sorted(evidence["accepted_ids"]) == sorted(evidence["cleaned_ids"])
                )
            except Exception as cleanup_exc:  # noqa: BLE001
                evidence["cleanup_attempted_after_error"] = True
                evidence["cleanup_verified"] = False
                evidence["cleanup_error"] = _safe_error(cleanup_exc)
        if pending_path.is_file() and evidence.get("cleanup_verified"):
            _remove_pending_state(pending_path)
        evidence["recovery"] = {
            "pending": pending_path.is_file(),
            "path": str(pending_path) if pending_path.is_file() else None,
            "state_dir_outside_repo": str(recovery_root),
        }
    finally:
        client.close()
    return evidence


def recover_pending_drill(
    *, pending_path: str | Path, env: Mapping[str, str] | None = None,
    base_url: str | None = None, transport: Any = None,
    timeout_ms: int = 30000, now: datetime | None = None,
    server_bearer_env: str = "OPENKB_EVALAGENT_PROBE_TOKEN",
) -> dict[str, Any]:
    """Retry cleanup of an interrupted drill from its pending state.

    Safety-only: performs audit → rollback(same cleanup_token) → audit →
    repeat rollback → verify.  Never injects, never needs inject auth token,
    and is allowed even after the drill window closes, because unfinished
    cleanup must be recoverable.  The pending file is removed only after
    verified cleanup; returned evidence never contains tokens.
    """
    environment = os.environ if env is None else env
    path = Path(pending_path).expanduser()
    started = now or datetime.now(timezone.utc)
    base_evidence: dict[str, Any] = {
        "schema": DRILL_SCHEMA, "mode": "recovery", "at": started.isoformat(),
        "accepted_ids": [], "cleaned_ids": [], "residual": None,
        "audit_before": {}, "audit_after": {}, "repeat_cleanup": {},
        "checks": {}, "reasons": [], "ok": False,
        "recovery": {"source": str(path), "pending": path.is_file()},
        "note": "仅重试同一 cleanup_token 的清理与核验；不会重新注入；返回不含 token。",
    }
    if not path.is_file():
        return {**base_evidence, "blocked": True, "blockers": ["pending_state_not_found"],
                "note": "找不到 pending 清理状态文件。"}
    try:
        pending = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(pending, Mapping) or pending.get("schema") != PENDING_SCHEMA:
            raise ValueError("pending state schema invalid")
        if str(pending.get("scope") or "") != DEFAULT_SCOPE:
            raise ValueError("pending state scope is not __eval_inject__")
        cleanup_token = str(pending.get("cleanup_token") or "").strip()
        accepted_ids = [str(x) for x in (pending.get("accepted_ids") or [])]
        if not cleanup_token or not accepted_ids:
            raise ValueError("pending state missing cleanup_token/accepted_ids")
    except (OSError, ValueError) as exc:
        return {**base_evidence, "blocked": True, "blockers": ["pending_state_invalid"],
                "error": _safe_error(exc)}
    server_env = str(pending.get("server_bearer_env") or server_bearer_env)
    server_token = str(environment.get(server_env, "") or "").strip()
    if not server_token:
        return {**base_evidence, "blocked": True, "blockers": ["server_bearer_token_not_configured"],
                "scope": pending.get("scope"), "label": pending.get("label"), "doc_id": pending.get("doc_id"),
                "accepted_ids": accepted_ids}
    resolved_base = str(base_url or pending.get("base_url") or environment.get("OPENKB_EVALAGENT_PROBE_BASE_URL") or "http://127.0.0.1:8110")
    from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport

    client = HttpxReadOnlyProbeTransport(
        resolved_base, server_token, is_mock=False, transport=transport,
        audit_timeout_ms=timeout_ms, rollback_timeout_ms=timeout_ms,
    )
    evidence = {
        **base_evidence, "scope": pending.get("scope"), "label": pending.get("label"),
        "doc_id": pending.get("doc_id"), "accepted_ids": accepted_ids,
        "audit_before": dict(pending.get("audit_before") or {}),
    }
    try:
        rollback = client.call("probe.rollback", {"cleanup_token": cleanup_token}, timeout_ms=timeout_ms)
        rb = rollback.data()
        evidence["cleaned_ids"] = [str(x) for x in (rb.get("cleaned_ids") or [])]
        evidence["residual"] = rb.get("residual")
        evidence["already_rolled_back_first"] = bool(rb.get("already_rolled_back"))
        evidence["audit_after"] = _audit_snapshot(client, timeout_ms)
        repeat = client.call("probe.rollback", {"cleanup_token": cleanup_token}, timeout_ms=timeout_ms)
        repeat_data = repeat.data()
        evidence["repeat_cleanup"] = {
            "residual": repeat_data.get("residual"),
            "already_rolled_back": bool(repeat_data.get("already_rolled_back")),
        }
        verification = verify_cleanup_evidence(
            accepted_ids=evidence["accepted_ids"], cleaned_ids=evidence["cleaned_ids"],
            residual=evidence["residual"], audit_before=evidence["audit_before"],
            audit_after=evidence["audit_after"], repeat_cleanup=evidence["repeat_cleanup"],
        )
        evidence["checks"] = verification["checks"]
        evidence["reasons"] = list(verification["reasons"])
        evidence["cleanup_verified"] = bool(verification["ok"])
        evidence["ok"] = bool(verification["ok"])
        if evidence["ok"]:
            _remove_pending_state(path)
        evidence["recovery"] = {
            "source": str(path), "pending": path.is_file(),
            "removed": not path.is_file(),
            "already_rolled_back_first": evidence.get("already_rolled_back_first"),
        }
    except Exception as exc:  # noqa: BLE001 - never leak token
        evidence["error"] = _safe_error(exc)
        evidence["ok"] = False
        evidence["recovery"] = {"source": str(path), "pending": path.is_file(), "removed": False}
    finally:
        client.close()
    return evidence


__all__ = [
    "CLEANUP_STEPS", "DEFAULT_HEADER", "DEFAULT_SCOPE", "DRILL_SCHEMA",
    "FORBIDDEN", "PENDING_SCHEMA", "ROUTES", "build_drill_plan", "build_injection_state",
    "default_recovery_dir", "execute_injection_drill", "recover_pending_drill",
    "verify_cleanup_evidence", "verify_drill_payload",
]
