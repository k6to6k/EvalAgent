"""Isolated-injection drill contract, state, durable recovery journal and cleanup verification (N4).

Evaluator reply (2026-12-23) authorises only the FastGPT ``__eval_inject__``
isolated collection for an inject -> behaviour check -> rollback drill.  It is
not a formal corpus/config change and does not prove long-term capability.

P0-2 hard safety invariants (all tests are local, MockTransport-only):

* Time: a confirmed window is ``[start, end)`` in a valid IANA timezone with
  aware timestamps and ``start < end``.  Readiness, CLI and execute share the
  same evaluator; execute re-checks immediately before the inject request.
  Cleanup recovery is allowed after the original window, but never injects.
* Exclusivity: a per-target private lock (OS file lock + in-process lock) is
  held from before the pending-state scan until the operation is finalised, so
  two processes cannot both pass the check.  Any pending/manual/corrupt state
  for the same target+scope blocks new writes regardless of label changes.
* Durable intent: an operation id, target, unique doc id, query text and the
  pre-injection audit baseline are persisted atomically **before** inject.  The
  cleanup token is added to the state before any behaviour check/rollback.
  Unknown inject outcome stays in ``manual_verification`` and is never blindly
  retried.  State lives outside the repository (0600 where supported).
* Strict evidence: real 8110 audit fields (``versionHash`` -> canonical
  ``version_hash``), alias conflicts, empty/missing corpus_stats and same-count
  changed-hash are rejected.  Baseline must be sufficient before writing.
  Normal, error and recovery paths share one verifier: accepted == expected,
  cleaned == accepted, residual == 0, audit restored, same-query retrieve no
  longer hits the injected doc, and repeat rollback is idempotent.  Pending is
  removed only when the whole cleanup verification passes; behaviour failure
  is reported separately from cleanup being proven.

This module never stores credentials in reports, logs or the capability
catalog; private pending state is the only place a cleanup token may live.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo
import hashlib
import json
import os
import threading
import uuid

DRILL_SCHEMA = "openkb.injection-drill.v1"
STATE_SCHEMA = "openkb.injection-drill-state.v1"
PENDING_SCHEMA = "openkb.injection-drill-pending.v2"
LEGACY_PENDING_SCHEMAS = frozenset({"openkb.injection-drill-pending.v1", PENDING_SCHEMA})
DEFAULT_SCOPE = "__eval_inject__"
DEFAULT_HEADER = {"name": "X-Inject-Env", "value": "test"}
DRILL_RETRIEVE_K = 5
ROUTES = {
    "inject": "POST /probe/v1/inject",
    "rollback": "POST /probe/v1/inject:rollback",
    "rollback_compat": "POST /probe/v1/inject/rollback",
}
CLEANUP_STEPS = [
    "仅当窗口 [start,end) 已确认且当前时刻在窗口内、同目标/同隔离范围没有 pending 或人工核实记录、且操作锁可用时，才允许新注入；写入前再次复核时钟。",
    "先持久化唯一操作标识、目标、唯一 doc_id 与注入前 audit 基线；仅使用唯一 doc_id/label 向 __eval_inject__ 注入测试文档；清点 accepted_ids 与 cleanup_token（令牌只留内存/受控状态，不写日志或报告）。",
    "注入后核对 /probe/v1/query 或 /retrieve 确实召回注入文档；行为变化仅归因于隔离测试集合，不代表正式语料/检索能力变化。",
    "使用同一 cleanup_token 调用 inject:rollback（兼容 inject/rollback）；服务 Bearer 头与 cleanup_token 同时存在。",
    "回读 accepted_ids、cleaned_ids、residual 与 /probe/v1/audit 的 corpus_stats（versionHash/version_hash 统一、空基线/缺失/冲突拒绝）；核对集合相等、residual=0、版本/文档数/块数回到基线，并用同一查询确认注入文档不再命中。",
    "以同一 cleanup_token 重复清理，确认幂等（residual=0/已清理）且不产生新副作用；正常、异常与恢复路径使用同一严格核验。",
    "若清理响应不明确/中断/残差非 0/审计超时/回执缺失/文档仍可检索：保留 pending 恢复状态且不得标记 cleanup_verified；使用同一 cleanup_token 重试清理；仍不明确交管理方核对，不得进入收益判断。",
    "清理恢复（--recover / recover_pending_drill）只做 audit -> rollback -> audit -> 同查询 retrieve -> repeat rollback，可跨原窗口，绝不重新注入；无 cleanup_token 的人工核实状态拒绝盲重试。",
]
FORBIDDEN = [
    "不得修改正式语料、检索配置或重排策略（本次未开放）",
    "不得用临时注入效果登记为长期能力提升或 FastGPT 收益",
    "不得把 auth_token/cleanup_token/服务 Bearer 写入代码、文档、普通日志或交接证据",
    "不得在测试集合之外注入；不得批量或压测；不得在窗口/凭证/成对授权未确认时写入",
    "不得在已有 pending、人工核实记录、状态损坏或另一进程持有操作锁时再次注入；不得切换 label 绕过未决状态",
    "不得在注入前 audit 基线缺失/为空/别名冲突/计数不足时继续模拟写入",
]

_AUDIT_CORE = ("version_hash", "n_docs", "n_chunks")
_AUDIT_OPTIONAL = (
    "entries", "overlay_docs", "n_collections", "corpus_version", "corpus_sha256",
)
_AUDIT_KEYS = _AUDIT_CORE + _AUDIT_OPTIONAL
_LOCAL_LOCKS: dict[str, threading.Lock] = {}
_LOCAL_LOCKS_GUARD = threading.Lock()


class DrillError(RuntimeError):
    """Token-free internal failure with a stable machine-readable code."""

    def __init__(self, code: str, reasons: list[str] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.reasons = list(reasons or [])


def _load(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"injection drill config must be an object: {path}")
    return data


def _truthy(value: Any) -> bool:
    return value is True


def _safe_error(exc: BaseException) -> str:
    if isinstance(exc, DrillError):
        return f"DrillError:{exc.code}"
    code = getattr(exc, "error_code", None)
    return type(exc).__name__ + (f":{code}" if code else "")


def _drill_reasons(exc: BaseException) -> list[str]:
    return list(exc.reasons) if isinstance(exc, DrillError) else []


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Window and clock gates (shared by readiness, plan/CLI and execute)
# ---------------------------------------------------------------------------


def _parse_aware_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    try:
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
    except (ValueError, TypeError):
        return None
    return parsed


def _valid_iana_timezone(name: Any) -> bool:
    if not isinstance(name, str) or not name.strip():
        return False
    try:
        ZoneInfo(name.strip())
    except Exception:  # noqa: BLE001 - ZoneInfoNotFoundError/ValueError/OSError
        return False
    return True


def _resolve_now(now: Any) -> datetime:
    """Resolve an aware clock; ``now`` may be a datetime or a zero-arg callable."""
    if now is None:
        return datetime.now(timezone.utc)
    value = now() if callable(now) else now
    if not isinstance(value, datetime):
        raise DrillError("clock_invalid", ["时钟必须返回 datetime"])
    return value


def _window_status(window: Mapping[str, Any] | None, now: datetime | None) -> dict[str, Any]:
    """Evaluate ``[start, end)`` in an explicit IANA timezone; fail closed."""
    raw = window if isinstance(window, Mapping) else {}
    start_raw = raw.get("start")
    end_raw = raw.get("end")
    tz_raw = raw.get("timezone")
    config_confirmed = _truthy(raw.get("confirmed"))
    blockers: list[str] = []

    def add(code: str) -> None:
        if code not in blockers:
            blockers.append(code)

    if not config_confirmed:
        add("window_not_final_confirmed")
    tz_name = tz_raw.strip() if isinstance(tz_raw, str) else ""
    timezone_valid = _valid_iana_timezone(tz_name)
    if not timezone_valid:
        add("window_timezone_missing_or_invalid")

    start_dt = _parse_aware_datetime(start_raw)
    end_dt = _parse_aware_datetime(end_raw)
    if start_dt is None:
        add("window_start_missing" if not start_raw else "window_start_invalid_or_naive")
    if end_dt is None:
        add("window_end_missing" if not end_raw else "window_end_invalid_or_naive")
    bounds_valid = bool(start_dt is not None and end_dt is not None and start_dt < end_dt)
    if start_dt is not None and end_dt is not None and start_dt >= end_dt:
        add("window_start_not_before_end")

    now_aware = False
    if isinstance(now, datetime):
        try:
            now_aware = now.tzinfo is not None and now.utcoffset() is not None
        except (ValueError, TypeError):
            now_aware = False
    phase = "invalid"
    is_open = False
    if not now_aware:
        add("window_now_invalid_or_naive")
    elif bounds_valid:
        if now < start_dt:
            phase = "before_start"
            add("window_not_open_before_start")
        elif now == start_dt:
            phase = "at_start"
            is_open = True
        elif now < end_dt:
            phase = "inside"
            is_open = True
        elif now == end_dt:
            phase = "at_end"
            add("window_not_open_at_end_boundary")
        else:
            phase = "after_end"
            add("window_not_open_expired")

    time_valid = bool(timezone_valid and bounds_valid and now_aware)
    effective = bool(config_confirmed and time_valid and is_open)
    return {
        "configured": bool(start_raw and end_raw),
        "config_confirmed": config_confirmed,
        "timezone": tz_name or None,
        "timezone_valid": timezone_valid,
        "start": start_raw if isinstance(start_raw, str) else None,
        "end": end_raw if isinstance(end_raw, str) else None,
        "start_utc": start_dt.astimezone(timezone.utc).isoformat() if start_dt else None,
        "end_utc": end_dt.astimezone(timezone.utc).isoformat() if end_dt else None,
        "bounds_valid": bounds_valid,
        "now": now.isoformat() if now_aware else None,
        "now_aware": now_aware,
        "phase": phase,
        "open": is_open,
        "time_valid": time_valid,
        "window_confirmed": effective,
        "blockers": blockers,
    }


def _window_view(w: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "semantics": "[start,end)",
        "start": w.get("start"),
        "end": w.get("end"),
        "timezone": w.get("timezone"),
        "timezone_valid": w.get("timezone_valid"),
        "bounds_valid": w.get("bounds_valid"),
        "start_utc": w.get("start_utc"),
        "end_utc": w.get("end_utc"),
        "confirmed_by_config": w.get("config_confirmed"),
        "open": w.get("open"),
        "phase": w.get("phase"),
        "checked_at": w.get("now"),
        "blockers": list(w.get("blockers") or []),
    }


def _normalize_base_url(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if parts.scheme and parts.netloc:
            path = parts.path.rstrip("/")
            return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, parts.fragment))
    except ValueError:
        pass
    return raw.rstrip("/")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _path_within(child: Path, parent: Path) -> bool:
    try:
        resolved_child = os.path.normcase(str(child.expanduser().resolve()))
        resolved_parent = os.path.normcase(str(parent.expanduser().resolve())).rstrip(os.sep)
    except OSError:
        return False
    return resolved_child == resolved_parent or resolved_child.startswith(
        resolved_parent + os.sep
    )


def _resolve_recovery_root(
    env: Mapping[str, str] | None = None, recovery_dir: str | Path | None = None,
) -> Path:
    if recovery_dir is not None:
        return Path(recovery_dir).expanduser()
    environment = os.environ if env is None else env
    override = str(environment.get("OPENKB_EVAL_INJECTION_RECOVERY_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".openkb-eval" / "injection_drill"


def default_recovery_dir(env: Mapping[str, str] | None = None) -> Path:
    """Private recovery state lives outside the repository by default."""
    return _resolve_recovery_root(env)


def _recovery_dir_blocker(root: Path) -> str | None:
    repo = _repo_root()
    if _path_within(root, repo):
        return "recovery_state_dir_inside_repository"
    return None


# ---------------------------------------------------------------------------
# Audit normalization and strict cleanup verification
# ---------------------------------------------------------------------------


def _canonical_audit(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Normalize real-8110/snake_case corpus_stats; reject empty/conflicting data."""
    errors: list[str] = []
    if not isinstance(raw, Mapping) or not raw:
        return {}, ["corpus_stats 为空或不是对象"]
    has_camel = "versionHash" in raw
    has_snake = "version_hash" in raw
    if has_camel and has_snake:
        camel, snake = raw.get("versionHash"), raw.get("version_hash")
        if not isinstance(camel, str) or not isinstance(snake, str) or camel != snake:
            errors.append("versionHash 与 version_hash 同时出现但内容不一致或类型无效")
    version_value = raw.get("version_hash") if has_snake else raw.get("versionHash")
    canonical: dict[str, Any] = {}
    if not isinstance(version_value, str) or not version_value.strip():
        errors.append("缺少有效的 versionHash/version_hash")
    else:
        canonical["version_hash"] = version_value.strip()
    for key in ("n_docs", "n_chunks"):
        value = raw.get(key)
        if type(value) is not int or value < 1:
            errors.append(f"{key} 缺失/非整数/基线不足（需为正整数）")
        else:
            canonical[key] = value
    for key in ("entries", "overlay_docs", "n_collections"):
        if key in raw:
            value = raw[key]
            if type(value) is not int or value < 0:
                errors.append(f"{key} 必须为非负整数")
            else:
                canonical[key] = value
    for key in ("corpus_version", "corpus_sha256"):
        if key in raw:
            value = raw[key]
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{key} 必须为非空字符串")
            else:
                canonical[key] = value.strip()
    if errors:
        return {}, errors
    return canonical, []


def _audit_snapshot(client: Any, timeout_ms: int, *, stage: str = "audit") -> dict[str, Any]:
    """Read only corpus_stats via /probe/v1/audit; normalize aliases strictly."""
    observation = client.call("probe.audit", {"scopes": ["corpus_stats"]}, timeout_ms=timeout_ms)
    if hasattr(observation, "ok") and not observation.ok:
        observation.raise_for_error()
    data = observation.data() if hasattr(observation, "data") else {}
    stats = data.get("corpus_stats") if isinstance(data, Mapping) else None
    canonical, errors = _canonical_audit(stats)
    if errors:
        raise DrillError(f"{stage}_invalid", errors)
    return canonical


def _is_protocol_zero_residual(value: Any) -> bool:
    if isinstance(value, list):
        return len(value) == 0
    return type(value) is int and value == 0


def verify_cleanup_evidence(
    *, accepted_ids: list[str], cleaned_ids: list[str],
    residual: Any, audit_before: Mapping[str, Any] | None = None,
    audit_after: Mapping[str, Any] | None = None,
    repeat_cleanup: Mapping[str, Any] | None = None,
    expected_ids: list[str] | None = None,
    post_cleanup_retrieval: Mapping[str, Any] | None = None,
    doc_id: str | None = None,
    first_already_rolled_back: bool | None = None,
) -> dict[str, Any]:
    """Pure cleanup verification for normal, error and recovery paths.

    Callers pass only IDs/aggregates, never tokens.  ``expected_ids`` correlates
    the receipts with this drill's own document(s); ``post_cleanup_retrieval``
    is the same-query retrieve performed after rollback.  The two optional
    checks are enforced whenever the argument is supplied (execute/recovery
    always supply both; direct pure-function callers may omit them).
    """
    accepted = [str(x) for x in accepted_ids]
    cleaned = [str(x) for x in cleaned_ids]
    expected = [str(x) for x in expected_ids] if expected_ids is not None else None
    already_first = first_already_rolled_back is True
    checks: dict[str, bool] = {}
    reasons: list[str] = []

    checks["accepted_nonempty"] = bool(accepted)
    if not accepted:
        reasons.append("accepted_ids 为空：注入未生效或没有可核对凭证")
    # 协议允许同一 cleanup_token 的幂等重放返回 already_rolled_back=true 且
    # cleaned_ids=[]（文档已由前一次同 token 清理）。仅在首次回滚明确回报
    # already_rolled_back=true 时才接受空 cleaned_ids；否则必须精确相等。
    checks["ids_equal"] = bool(
        sorted(accepted) == sorted(cleaned) or (already_first and not cleaned)
    )
    if not checks["ids_equal"]:
        reasons.append("accepted_ids 与 cleaned_ids 不一致")
    checks["duplicates_exact"] = len(accepted) == len(set(accepted)) and len(cleaned) == len(set(cleaned))
    if not checks["duplicates_exact"]:
        reasons.append("accepted_ids/cleaned_ids 存在重复，无法确认精确清理")
    if expected is not None:
        checks["accepted_matches_expected"] = bool(expected) and sorted(accepted) == sorted(expected)
        if not checks["accepted_matches_expected"]:
            reasons.append("accepted_ids 与本次注入的唯一文档不一致")
        checks["cleaned_matches_expected"] = bool(expected) and (
            sorted(cleaned) == sorted(expected) or (already_first and not cleaned)
        )
        if not checks["cleaned_matches_expected"]:
            reasons.append("cleaned_ids 与本次注入的唯一文档不一致")

    checks["residual_zero"] = _is_protocol_zero_residual(residual)
    if not checks["residual_zero"]:
        if isinstance(residual, list):
            reasons.append(f"residual 非空：{[str(x) for x in residual][:8]}")
        elif residual is None:
            reasons.append("缺少可解释的 residual 字段（协议零值应为整数 0）")
        else:
            reasons.append(f"residual={residual!r} 非协议零值 0")

    if audit_before is None or audit_after is None:
        checks["audit_restored"] = False
        reasons.append("缺少注入前后 audit.corpus_stats 对照")
    else:
        before, before_errors = _canonical_audit(audit_before)
        after, after_errors = _canonical_audit(audit_after)
        if before_errors or after_errors:
            checks["audit_restored"] = False
            for item in before_errors:
                reasons.append(f"注入前基线无效：{item}")
            for item in after_errors:
                reasons.append(f"清理后审计无效：{item}")
        else:
            mismatches = [
                key for key in _AUDIT_KEYS
                if (key in before or key in after) and before.get(key) != after.get(key)
            ]
            checks["audit_restored"] = not mismatches
            if mismatches:
                reasons.append("audit corpus_stats 未恢复到注入前：" + ",".join(mismatches))

    if post_cleanup_retrieval is not None:
        post = post_cleanup_retrieval if isinstance(post_cleanup_retrieval, Mapping) else {}
        forbidden = set(expected if expected is not None else accepted)
        if doc_id:
            forbidden.add(str(doc_id))
        raw_ids = post.get("doc_ids")
        ids_known = isinstance(raw_ids, list)
        returned = {str(x) for x in raw_ids} if ids_known else set()
        checked = (
            post.get("checked") is True
            and ids_known
            and not post.get("error")
            and post.get("injected_hit") is not True
        )
        hit = bool(returned & forbidden) if ids_known else True
        checks["post_cleanup_no_hit"] = bool(checked and not hit)
        if not checks["post_cleanup_no_hit"]:
            if not checked:
                reasons.append("清理后同查询检索核验缺失或失败：" + str(post.get("error") or "未检查"))
            else:
                reasons.append("清理后同查询仍命中注入文档：" + ",".join(sorted(returned & forbidden))[:160])

    repeat = dict(repeat_cleanup or {})
    repeat_residual_ok = "residual" in repeat and _is_protocol_zero_residual(repeat.get("residual"))
    already = repeat.get("already_rolled_back")
    already_bool = type(already) is bool
    repeat_cleaned = repeat.get("cleaned_ids")
    cleaned_receipt_ok = True
    if "cleaned_ids" in repeat:
        if not isinstance(repeat_cleaned, list):
            cleaned_receipt_ok = False
        elif repeat_cleaned and sorted(str(x) for x in repeat_cleaned) != sorted(accepted):
            cleaned_receipt_ok = False
    repeat_cleaned_equal = (
        isinstance(repeat_cleaned, list)
        and sorted(str(x) for x in repeat_cleaned) == sorted(accepted)
    )
    repeated_ok = bool(
        repeat_residual_ok
        and already_bool
        and cleaned_receipt_ok
        and (already is True or repeat_cleaned_equal)
    )
    checks["repeat_cleanup_idempotent"] = repeated_ok
    if not repeated_ok:
        reasons.append(
            "重复清理未证明幂等（需 residual=0、明确的 already_rolled_back 回执或精确 cleaned_ids）"
        )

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
    """Verify a persisted drill payload and return a token-free summary.

    A persisted drill result must contain the post-cleanup same-query retrieve;
    omitting it leaves the cleanup unproven.
    """
    expected = payload.get("expected_ids")
    if expected is None and payload.get("doc_id"):
        expected = [str(payload["doc_id"])]
    post = payload.get("post_cleanup_retrieval")
    result = verify_cleanup_evidence(
        accepted_ids=list(payload.get("accepted_ids") or []),
        cleaned_ids=list(payload.get("cleaned_ids") or []),
        residual=payload.get("residual"),
        audit_before=payload.get("audit_before"),
        audit_after=payload.get("audit_after"),
        repeat_cleanup=payload.get("repeat_cleanup"),
        expected_ids=expected,
        post_cleanup_retrieval=post,
        doc_id=str(payload.get("doc_id")) if payload.get("doc_id") else None,
        first_already_rolled_back=bool(payload.get("already_rolled_back_first") is True),
    )
    if post is None:
        result["checks"]["post_cleanup_no_hit"] = False
        result["reasons"].append("缺少清理后同查询检索核验（post_cleanup_retrieval）")
        result["ok"] = all(result["checks"].values())
    scope_ok = str(payload.get("scope") or "") == DEFAULT_SCOPE
    result["scope_ok"] = scope_ok
    result["ok"] = bool(result["ok"] and scope_ok)
    if not scope_ok:
        result["reasons"].append("scope 不是授权的 __eval_inject__")
    result["safe_summary"] = _redact_evidence({**payload, "ok": result["ok"]})
    return result


def _redact_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Only safe aggregate fields; never cleanup/auth/service tokens."""
    behavior = evidence.get("behavior")
    if isinstance(behavior, Mapping):
        behavior = {
            key: behavior.get(key)
            for key in ("attempted", "verified", "doc_id", "doc_ids", "top_doc_ids",
                        "injected_doc_rank", "injected_hits", "chunk_count", "error")
            if key in behavior
        }
    post = evidence.get("post_cleanup_retrieval")
    if isinstance(post, Mapping):
        post = {
            key: post.get(key)
            for key in ("checked", "k", "doc_ids", "injected_hit", "chunk_count", "error")
            if key in post
        }
    safe = {
        "schema": evidence.get("schema"),
        "ok": evidence.get("ok"),
        "at": evidence.get("at"),
        "scope": evidence.get("scope"),
        "label": evidence.get("label"),
        "doc_id": evidence.get("doc_id"),
        "expected_ids": list(evidence.get("expected_ids") or []),
        "accepted_ids": list(evidence.get("accepted_ids") or []),
        "cleaned_ids": list(evidence.get("cleaned_ids") or []),
        "residual": (
            list(evidence.get("residual") or [])
            if isinstance(evidence.get("residual"), list)
            else evidence.get("residual")
        ),
        "residual_count": evidence.get("residual_count"),
        "audit_before": evidence.get("audit_before"),
        "audit_after": evidence.get("audit_after"),
        "repeat_cleanup": evidence.get("repeat_cleanup"),
        "post_cleanup_retrieval": post,
        "behavior": behavior,
        "checks": evidence.get("checks"),
        "cleanup_verified": evidence.get("cleanup_verified"),
        "manual_verification_required": evidence.get("manual_verification_required"),
    }
    return {k: v for k, v in safe.items() if v is not None}


# ---------------------------------------------------------------------------
# Readiness / dry-run state
# ---------------------------------------------------------------------------


def build_injection_state(
    settings: Any, *, env: Mapping[str, str] | None = None,
    root: str | Path | None = None, config_path: str | Path | None = None,
    now: datetime | Callable[[], datetime] | None = None,
    recovery_dir: str | Path | None = None,
) -> dict[str, Any]:
    environment = os.environ if env is None else env
    root_path = Path(root).resolve() if root is not None else Path.cwd()
    config_file = Path(config_path).resolve() if config_path else root_path / "config" / "injection_drill.json"
    try:
        cfg = _load(config_file) or {}
    except Exception as exc:  # noqa: BLE001
        cfg = {"_error": f"{type(exc).__name__}: {exc}"}
    window = cfg.get("window") if isinstance(cfg.get("window"), Mapping) else {}
    try:
        checked_now: datetime | None = _resolve_now(now)
    except DrillError:
        checked_now = None
    window_state = _window_status(window, checked_now)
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
    window_config_confirmed = _truthy(window.get("confirmed"))
    window_confirmed = bool(window_state["window_confirmed"])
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
    recovery_root = _resolve_recovery_root(environment, recovery_dir)
    recovery_blocker = _recovery_dir_blocker(recovery_root)
    gates = {
        "protocol_known": True,
        "scope": str(cfg.get("scope") or DEFAULT_SCOPE),
        "environment_header": dict(cfg.get("environment_header") or DEFAULT_HEADER),
        "routes": dict(ROUTES),
        "window_configured": bool(window_start and window_end),
        "window_config_confirmed": window_config_confirmed,
        "window_confirmed": window_confirmed,
        "window_time_valid": bool(window_state["time_valid"]),
        "window_open": bool(window_state["open"]),
        "window_phase": window_state["phase"],
        "window_semantics": "[start,end)",
        "window_checked_at": window_state["now"],
        "window_blockers": list(window_state["blockers"]),
        "window_start": window_start or None,
        "window_end": window_end or None,
        "window_start_utc": window_state["start_utc"],
        "window_end_utc": window_state["end_utc"],
        "window_timezone": window_state["timezone"] or None,
        "window_timezone_valid": bool(window_state["timezone_valid"]),
        "window_bounds_valid": bool(window_state["bounds_valid"]),
        "server_bearer_env": server_env,
        "server_bearer_configured": server_token_present,
        "inject_token_env": inject_env,
        "inject_token_configured": inject_token_present,
        "credentials_available": credentials,
        "action_inject_enabled": action_enabled,
        "paired_cleanup_authorized": paired_authorized,
        "actual_write_authorized": actual_write,
        "drill_passed": bool(drill and drill.get("ok")),
        "recovery_state_dir_outside_repo": recovery_blocker is None,
    }
    gates["ready_for_execution"] = bool(
        gates["window_confirmed"] and credentials and paired_authorized
        and gates["scope"] == DEFAULT_SCOPE and recovery_blocker is None
    )
    execution_blockers: list[str] = []

    def add_blocker(code: str) -> None:
        if code not in execution_blockers:
            execution_blockers.append(code)

    if gates["scope"] != DEFAULT_SCOPE:
        add_blocker("scope_not_isolated")
    for code in window_state["blockers"]:
        add_blocker(code)
    if recovery_blocker:
        add_blocker(recovery_blocker)
    if not server_token_present:
        add_blocker("server_bearer_token_not_configured")
    if not inject_token_present:
        add_blocker("inject_auth_token_not_configured")
    if not action_enabled:
        add_blocker("action.inject_enabled_false")
    if not paired:
        add_blocker("paired_cleanup_authorized_false")
    if not actual_write:
        add_blocker("actual_write_authorized_false")
    return {
        "schema": STATE_SCHEMA,
        "config_file": str(config_file),
        "config_loaded": not bool(cfg.get("_error")),
        "config_error": cfg.get("_error"),
        "authority": cfg.get("authority"),
        "authorization": dict(cfg.get("authorization") or {}),
        "gates": gates,
        "window": _window_view(window_state),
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
            "window_semantics": "[start,end)",
            "on_timeout": "使用同一 cleanup_token 重试 inject:rollback；不重复注入；清理不明时保留 pending 并交管理方",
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


def build_drill_plan(
    settings: Any, *, env: Mapping[str, str] | None = None,
    root: str | Path | None = None, config_path: str | Path | None = None,
    base_url: str | None = None, now: datetime | Callable[[], datetime] | None = None,
    recovery_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Dry-run plan: reads config/env presence only; **never opens a network socket**."""
    environment = os.environ if env is None else env
    state = build_injection_state(
        settings, env=environment, root=root, config_path=config_path,
        now=now, recovery_dir=recovery_dir,
    )
    gates = state["gates"]
    resolved_base = _normalize_base_url(
        base_url
        or environment.get("OPENKB_EVALAGENT_PROBE_BASE_URL")
        or getattr(getattr(settings, "services", None), "probe", None).base_url
        or "http://127.0.0.1:8110"
    )
    return {
        "schema": "openkb.injection-drill-plan.v1",
        "dry_run": True,
        "at": gates.get("window_checked_at") or datetime.now(timezone.utc).isoformat(),
        "scope": gates["scope"],
        "base_url": resolved_base,
        "endpoints": dict(ROUTES),
        "environment_header": dict(gates["environment_header"]),
        "window": {
            "start": gates["window_start"], "end": gates["window_end"],
            "timezone": gates["window_timezone"], "confirmed": gates["window_confirmed"],
            "config_confirmed": gates["window_config_confirmed"],
            "semantics": "[start,end)",
            "phase": gates["window_phase"], "open": gates["window_open"],
            "start_utc": gates["window_start_utc"], "end_utc": gates["window_end_utc"],
            "checked_at": gates["window_checked_at"],
            "blockers": list(gates["window_blockers"]),
        },
        "ready_for_execution": gates["ready_for_execution"],
        "blockers": list(state["execution_blockers"]),
        "gates": gates,
        "authority": state["authority"],
        "authorization": state["authorization"],
        "tokens_required_env": [gates["server_bearer_env"], gates["inject_token_env"]],
        "eval_requirements": {
            "d22_both_tokens": "服务 Bearer（所有 /probe/v1/*）+ 注入专用 auth_token（仅 inject）+ X-Inject-Env: test；8110 inject 不接受 collection，K 固定 5",
            "paired_cleanup": "同一 cleanup_token 回滚；accepted_ids==cleaned_ids==本次文档；residual=0；audit.corpus_stats 版本/计数恢复（versionHash/version_hash 统一）；同查询清理后不再命中；重复清理幂等",
            "behavior_check": "inject 后用 /probe/v1/retrieve(k=5) 验证唯一 doc_id 进入结果；只证明隔离测试文档行为，不证明长期能力/收益",
            "explicitly_out_of_scope": "hnu_grad.corpus 版本切换、正式语料/检索配置/重排策略变更",
        },
        "steps": list(CLEANUP_STEPS),
        "cleanup": state["paired_cleanup"],
        "forbidden": list(FORBIDDEN),
        "note": "dry-run 只读配置/环境变量存在性，不连接网络、不输出 token；execute_injection_drill 仅在 ready_for_execution=true 且写入前复核时钟仍通过时才会发起注入。",
    }


# ---------------------------------------------------------------------------
# Private recovery state, target-scoped lock and pending registry
# ---------------------------------------------------------------------------


def _target_key(scope: str, base_url: str) -> str:
    return hashlib.sha256(f"{scope}\n{_normalize_base_url(base_url)}".encode("utf-8")).hexdigest()[:16]


def _lock_path(recovery_root: Path, scope: str, base_url: str) -> Path:
    return recovery_root / f"drill-{_target_key(scope, base_url)}.lock"


def _pending_path(recovery_root: Path, scope: str, base_url: str, operation_id: str) -> Path:
    return recovery_root / f"pending-{_target_key(scope, base_url)}-{operation_id[:16]}.json"


@contextmanager
def _held_operation_lock(lock_path: Path):
    """Non-blocking cross-process + in-process lock; OS lock dies with the process."""
    acquired = False
    fd: int | None = None
    local: threading.Lock | None = None
    local_acquired = False
    error: str | None = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        key = os.path.normcase(str(lock_path.resolve()))
        with _LOCAL_LOCKS_GUARD:
            local = _LOCAL_LOCKS.setdefault(key, threading.Lock())
        local_acquired = local.acquire(blocking=False)
        if local_acquired:
            fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
                os.fsync(fd)
            os.lseek(fd, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    acquired = True
                except OSError:
                    acquired = False
            else:
                import fcntl
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except OSError:
                    acquired = False
            if not acquired:
                os.close(fd)
                fd = None
                local.release()
                local_acquired = False
        else:
            local = None
    except OSError as exc:
        error = _safe_error(exc)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            fd = None
        if local_acquired and local is not None:
            try:
                local.release()
            except RuntimeError:
                pass
            local_acquired = False
        acquired = False
    try:
        yield acquired, error
    finally:
        if acquired and fd is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if local_acquired and local is not None:
            try:
                local.release()
            except RuntimeError:
                pass


def _write_pending_state(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomic 0600 pending state; only place a cleanup_token may live."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    text = json.dumps(payload, ensure_ascii=False)
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _remove_pending_state(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _read_pending_file(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None, ["pending_state_unreadable"]
    if not isinstance(data, dict):
        return None, ["pending_state_not_object"]
    if data.get("schema") not in LEGACY_PENDING_SCHEMAS:
        return None, ["pending_state_schema_unknown"]
    return data, []


def _pending_target(data: Mapping[str, Any]) -> tuple[str, str] | None:
    scope = data.get("scope")
    base = data.get("base_url") or data.get("target")
    if not isinstance(scope, str) or not scope.strip() or not isinstance(base, str) or not base.strip():
        return None
    return scope, _normalize_base_url(base)


def _pending_state(data: Mapping[str, Any]) -> str:
    state = data.get("state")
    if isinstance(state, str) and state.strip():
        return state.strip()
    return "pending_cleanup" if str(data.get("cleanup_token") or "").strip() else "manual_verification"


def _pending_conflicts(
    recovery_root: Path, scope: str, base_url: str,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Any unresolved state for the same target+scope blocks new writes; label is irrelevant."""
    blockers: list[str] = []
    operations: list[dict[str, Any]] = []
    if not recovery_root.is_dir():
        return blockers, operations

    def add(code: str) -> None:
        if code not in blockers:
            blockers.append(code)

    target_base = _normalize_base_url(base_url)
    for path in sorted(recovery_root.glob("pending-*.json")):
        data, errors = _read_pending_file(path)
        if errors or data is None:
            add("pending_state_corrupt")
            add("manual_verification_required")
            operations.append({"path": str(path), "state": "corrupt", "errors": errors})
            continue
        target = _pending_target(data)
        if target is None:
            add("pending_state_corrupt")
            add("manual_verification_required")
            operations.append({"path": str(path), "state": "corrupt", "errors": ["missing target/scope"]})
            continue
        pending_scope, pending_base = target
        if pending_scope != scope or pending_base != target_base:
            continue
        state = _pending_state(data)
        token_present = bool(str(data.get("cleanup_token") or "").strip())
        operations.append({
            "path": str(path), "state": state,
            "operation_id": data.get("operation_id"),
            "label": data.get("label"), "doc_id": data.get("doc_id"),
            "accepted_count": len(data.get("accepted_ids") or []) if isinstance(data.get("accepted_ids"), list) else 0,
            "cleanup_token_present": token_present,
        })
        add("pending_operation_exists")
        if state == "manual_verification" or not token_present:
            add("manual_verification_required")
    return blockers, operations


def _pending_token_present(path: Path) -> bool:
    data, errors = _read_pending_file(path)
    return bool(data and not errors and str(data.get("cleanup_token") or "").strip())


def _recovery_view(pending_path: Path, recovery_root: Path) -> dict[str, Any]:
    pending = pending_path.is_file()
    return {
        "pending": pending,
        "path": str(pending_path) if pending else None,
        "state_dir_outside_repo": str(recovery_root),
    }


def _try_remove_pending(pending_path: Path) -> tuple[bool, str | None]:
    try:
        _remove_pending_state(pending_path)
    except OSError as exc:
        return False, _safe_error(exc)
    return not pending_path.is_file(), None


def _inject_known_rejected(exc: BaseException) -> bool:
    """Explicit pre-effect rejections from the probe contract (1002/3001/3002)."""
    if isinstance(exc, Exception):
        cls = type(exc).__name__
        if cls == "ToolCallRejected":
            return True
    code = str(getattr(exc, "error_code", "") or "")
    detail = getattr(exc, "detail", {}) or {}
    return code in {"1002", "3001", "3002"} and detail.get("error_origin") == "REMOTE_PROBE"


class _CleanupOnlyClient:
    """Recovery guard: structurally forbids probe.inject even before transport."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    @property
    def requests_started(self) -> int:
        return int(getattr(self._inner, "requests_started", 0))

    def call(self, tool: str, params: Mapping[str, Any], *, timeout_ms: int) -> Any:
        if tool == "probe.inject":
            raise DrillError("recovery_must_not_inject", ["恢复路径禁止 probe.inject"])
        return self._inner.call(tool, params, timeout_ms=timeout_ms)

    def close(self) -> None:
        self._inner.close()


# ---------------------------------------------------------------------------
# Shared strict cleanup sequence
# ---------------------------------------------------------------------------


def _run_cleanup_verification(
    client: Any, *, cleanup_token: str, accepted_ids: list[str],
    expected_ids: list[str], audit_before: Mapping[str, Any] | None,
    query: Any, timeout_ms: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """rollback -> audit -> same-query retrieve -> repeat rollback -> strict verify.

    Never claims success from residual/IDs alone: audit restore, post-cleanup
    retrieve and idempotent repeat receipts are all part of the single verifier.
    """
    evidence: dict[str, Any] = {
        "cleanup_attempted": True,
        "cleaned_ids": [], "residual": None,
        "already_rolled_back_first": False,
        "audit_after": {}, "repeat_cleanup": {}, "post_cleanup_retrieval": {},
    }
    rollback_ok = False
    try:
        rollback = client.call(
            "probe.rollback", {"cleanup_token": cleanup_token}, timeout_ms=timeout_ms,
        )
        if hasattr(rollback, "ok") and not rollback.ok:
            rollback.raise_for_error()
        rb = rollback.data()
        evidence["cleaned_ids"] = [str(x) for x in (rb.get("cleaned_ids") or [])]
        evidence["residual"] = rb.get("residual")
        evidence["already_rolled_back_first"] = bool(rb.get("already_rolled_back"))
        rollback_ok = True
    except Exception as exc:  # noqa: BLE001 - keep pending, never claim success
        evidence["cleanup_error"] = _safe_error(exc)

    if rollback_ok:
        try:
            evidence["audit_after"] = _audit_snapshot(client, timeout_ms, stage="audit_after")
        except Exception as exc:  # noqa: BLE001
            evidence["audit_after"] = {}
            evidence["audit_after_error"] = _safe_error(exc)
        if not isinstance(query, str) or not query.strip():
            evidence["post_cleanup_retrieval"] = {
                "checked": False, "query": None, "k": DRILL_RETRIEVE_K,
                "doc_ids": [], "error": "query_missing",
            }
        else:
            try:
                retrieve = client.call(
                    "probe.retrieve",
                    {"query": query, "k": DRILL_RETRIEVE_K, "timeout_ms": timeout_ms},
                    timeout_ms=timeout_ms,
                )
                if hasattr(retrieve, "ok") and not retrieve.ok:
                    retrieve.raise_for_error()
                chunks = retrieve.data().get("chunks") or []
                doc_ids = [
                    str(chunk.get("doc_id")) for chunk in chunks
                    if isinstance(chunk, Mapping) and chunk.get("doc_id")
                ]
                forbidden = {str(x) for x in expected_ids}
                evidence["post_cleanup_retrieval"] = {
                    "checked": True, "query": query, "k": DRILL_RETRIEVE_K,
                    "chunk_count": len(chunks), "doc_ids": doc_ids,
                    "injected_hit": bool(forbidden.intersection(doc_ids)),
                }
            except Exception as exc:  # noqa: BLE001
                evidence["post_cleanup_retrieval"] = {
                    "checked": False, "query": query, "k": DRILL_RETRIEVE_K,
                    "doc_ids": [], "error": _safe_error(exc),
                }
        try:
            repeat = client.call(
                "probe.rollback", {"cleanup_token": cleanup_token}, timeout_ms=timeout_ms,
            )
            if hasattr(repeat, "ok") and not repeat.ok:
                repeat.raise_for_error()
            rd = repeat.data()
            evidence["repeat_cleanup"] = {
                "residual": rd.get("residual"),
                "already_rolled_back": (
                    rd.get("already_rolled_back")
                    if type(rd.get("already_rolled_back")) is bool else None
                ),
                "cleaned_ids": [str(x) for x in (rd.get("cleaned_ids") or [])],
            }
        except Exception as exc:  # noqa: BLE001
            evidence["repeat_cleanup"] = {}
            evidence["repeat_cleanup_error"] = _safe_error(exc)
    else:
        evidence["post_cleanup_retrieval"] = {
            "checked": False, "query": query if isinstance(query, str) else None,
            "k": DRILL_RETRIEVE_K, "doc_ids": [], "error": "rollback_failed",
        }

    verification = verify_cleanup_evidence(
        accepted_ids=accepted_ids, cleaned_ids=evidence["cleaned_ids"],
        residual=evidence["residual"], audit_before=audit_before,
        audit_after=evidence["audit_after"], repeat_cleanup=evidence["repeat_cleanup"],
        expected_ids=expected_ids,
        post_cleanup_retrieval=evidence["post_cleanup_retrieval"],
        doc_id=expected_ids[0] if expected_ids else None,
        first_already_rolled_back=evidence.get("already_rolled_back_first") is True,
    )
    return evidence, verification


def _append_cleanup_errors(reasons: list[str], cleanup_ev: Mapping[str, Any]) -> None:
    for key, label in (
        ("cleanup_error", "回滚失败"),
        ("audit_after_error", "清理后审计失败"),
        ("repeat_cleanup_error", "重复清理失败"),
    ):
        value = cleanup_ev.get(key)
        if value:
            text = f"{label}：{value}"
            if text not in reasons:
                reasons.append(text)


def _merge_cleanup_evidence(evidence: dict[str, Any], cleanup_ev: Mapping[str, Any]) -> None:
    for key in (
        "cleaned_ids", "residual", "already_rolled_back_first", "audit_after",
        "repeat_cleanup", "post_cleanup_retrieval", "cleanup_error",
        "audit_after_error", "repeat_cleanup_error",
    ):
        if key in cleanup_ev:
            evidence[key] = cleanup_ev[key]


# ---------------------------------------------------------------------------
# Execute: guarded inject -> behaviour -> shared strict cleanup
# ---------------------------------------------------------------------------


def execute_injection_drill(
    settings: Any, *, env: Mapping[str, str] | None = None,
    root: str | Path | None = None, config_path: str | Path | None = None,
    base_url: str | None = None, transport: Any = None,
    timeout_ms: int = 30000, now: datetime | Callable[[], datetime] | None = None,
    label_prefix: str = "b-side-injection-drill",
    doc_text: str | None = None,
    recovery_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run one guarded inject -> retrieve-behaviour check -> rollback -> audit drill.

    Default-closed: when any gate is open/credential missing this returns a
    blocked plan result **without creating a client or opening a socket**.
    ``now`` may be an aware datetime or a zero-arg callable (used for the
    precheck and again immediately before inject; tests use it to cross a
    boundary).  The same cleanup_token is kept in memory and in the private
    pending state; recovery is allowed across the original window but never
    injects.  Returned evidence contains IDs/aggregates only (never tokens).
    """
    environment = os.environ if env is None else env
    try:
        started = _resolve_now(now)
    except DrillError as exc:
        return {
            "schema": DRILL_SCHEMA, "ok": False, "blocked": True,
            "blockers": ["window_now_invalid_or_naive"], "execution_blockers": ["window_now_invalid_or_naive"],
            "error": _safe_error(exc), "inject_attempted": False, "cleanup_verified": False,
            "note": "时钟无效或缺少时区：未创建网络客户端、未注入。",
        }
    state = build_injection_state(
        settings, env=environment, root=root, config_path=config_path,
        now=started, recovery_dir=recovery_dir,
    )
    gates = state["gates"]
    if not gates["ready_for_execution"]:
        return {
            "schema": DRILL_SCHEMA, "ok": False, "blocked": True,
            "at": started.isoformat(), "scope": gates["scope"], "gates": gates,
            "blockers": list(state["execution_blockers"]),
            "execution_blockers": list(state["execution_blockers"]),
            "authorization": state["authorization"],
            "inject_attempted": False, "cleanup_verified": False,
            "manual_verification_required": any(
                code in state["execution_blockers"]
                for code in ("manual_verification_required", "pending_state_corrupt")
            ),
            "note": "门禁未全部打开：未创建网络客户端、未发起任何 inject/rollback。",
        }
    server_token = str(environment.get(gates["server_bearer_env"], "") or "").strip()
    inject_token = str(environment.get(gates["inject_token_env"], "") or "").strip()
    if not server_token or not inject_token:
        return {
            "schema": DRILL_SCHEMA, "ok": False, "blocked": True,
            "at": started.isoformat(), "scope": gates["scope"], "gates": gates,
            "blockers": ["credentials_missing_at_execute"],
            "execution_blockers": ["credentials_missing_at_execute"],
            "inject_attempted": False, "cleanup_verified": False,
            "note": "凭证在读取时缺失：未创建网络客户端。",
        }
    resolved_base = _normalize_base_url(
        base_url
        or environment.get("OPENKB_EVALAGENT_PROBE_BASE_URL")
        or getattr(getattr(settings, "services", None), "probe", None).base_url
        or "http://127.0.0.1:8110"
    )
    recovery_root = _resolve_recovery_root(environment, recovery_dir)
    try:
        recovery_root = recovery_root.resolve()
    except OSError:
        pass
    nonce = uuid.uuid4().hex
    operation_id = uuid.uuid4().hex
    doc_id = f"{label_prefix}-doc-{nonce[:20]}"
    label = f"{label_prefix}-{started.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{nonce[:8]}"
    text = doc_text or f"isolated injection drill {nonce[:12]} marker"
    docs = [{"doc_id": doc_id, "text": text}]
    lock_path = _lock_path(recovery_root, gates["scope"], resolved_base)
    pending_path = _pending_path(recovery_root, gates["scope"], resolved_base, operation_id)
    evidence: dict[str, Any] = {
        "schema": DRILL_SCHEMA, "at": started.isoformat(), "scope": gates["scope"],
        "label": label, "doc_id": doc_id, "operation_id": operation_id,
        "expected_ids": [doc_id],
        "accepted_ids": [], "cleaned_ids": [], "rejected": [],
        "residual": None, "audit_before": {}, "audit_after": {},
        "repeat_cleanup": {}, "post_cleanup_retrieval": {}, "behavior": {},
        "checks": {}, "reasons": [], "blockers": [], "warnings": [],
        "ok": False, "blocked": False, "stage": "init",
        "inject_attempted": False, "inject_outcome": "not_attempted",
        "cleanup_attempted": False, "cleanup_verified": False,
        "recovery_state_persisted": False, "recovery_state_persisted_with_token": False,
        "manual_verification_required": False, "recovery_required": False,
        "window": {
            "semantics": "[start,end)", "phase": gates["window_phase"],
            "checked_at": gates["window_checked_at"], "open": gates["window_open"],
            "blockers": list(gates["window_blockers"]),
        },
        "window_write_check": None,
        "recovery": _recovery_view(pending_path, recovery_root),
        "authorization": {
            "eval_side_in_principle": bool(state["authorization"].get("eval_side_in_principle")),
            "scope": gates["scope"],
            "out_of_scope": list(state["authorization"].get("explicitly_not_authorized") or []),
        },
        "note": "隔离测试文档注入演练：不修改正式语料/检索配置；不用于长期能力/收益结论；返回不含任何 token。",
    }

    with _held_operation_lock(lock_path) as (lock_acquired, lock_error):
        if not lock_acquired:
            blocker = "concurrent_operation_in_progress" if lock_error is None else "recovery_state_not_writable"
            evidence.update(
                ok=False, blocked=True, stage="lock_not_acquired",
                blockers=[blocker], inject_attempted=False, cleanup_verified=False,
            )
            if lock_error:
                evidence["error"] = lock_error
                evidence["reasons"].append("无法在仓库外恢复目录获取操作锁")
            else:
                evidence["reasons"].append("同一目标已有另一进程持有操作锁：未进入 pending 检查、未创建网络客户端")
            evidence["note"] = "并发/锁门禁拒绝：未创建网络客户端、未发起任何 inject/rollback。"
            return evidence
        pending_blockers, pending_ops = _pending_conflicts(
            recovery_root, gates["scope"], resolved_base,
        )
        if pending_blockers:
            evidence.update(
                ok=False, blocked=True, stage="pending_state_blocked",
                blockers=pending_blockers, pending_operations=pending_ops,
                inject_attempted=False, cleanup_verified=False,
                manual_verification_required="manual_verification_required" in pending_blockers,
                recovery_required="pending_operation_exists" in pending_blockers
                and "manual_verification_required" not in pending_blockers,
            )
            evidence["reasons"].append(
                "同目标/同隔离范围存在 pending、人工核实或损坏状态：禁止新写入（label 不参与判断）"
            )
            evidence["note"] = "未决状态门禁拒绝：未创建网络客户端、未发起任何 inject/rollback。"
            return evidence
        try:
            recovery_root.mkdir(parents=True, exist_ok=True)
            probe = recovery_root / f".write-probe-{nonce}"
            probe.write_text("", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            evidence.update(
                ok=False, blocked=True, stage="recovery_dir_not_writable",
                blockers=["recovery_state_not_writable"], inject_attempted=False,
                cleanup_verified=False, error=_safe_error(exc),
            )
            evidence["note"] = "无法在仓库外恢复目录写 pending 清理状态：未创建网络客户端、未注入。"
            return evidence

        from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport

        try:
            client = HttpxReadOnlyProbeTransport(
                resolved_base, server_token, is_mock=False, transport=transport,
                inject_token=inject_token, audit_timeout_ms=timeout_ms,
                inject_timeout_ms=timeout_ms, rollback_timeout_ms=timeout_ms,
                retrieve_timeout_ms=timeout_ms, allow_inject=True,
            )
        except Exception as exc:  # noqa: BLE001
            evidence.update(
                ok=False, blocked=True, stage="client_config_invalid",
                blockers=["probe_client_config_invalid"], inject_attempted=False,
                cleanup_verified=False, error=_safe_error(exc),
            )
            return evidence
        try:
            evidence["stage"] = "audit_before"
            try:
                audit_before = _audit_snapshot(client, timeout_ms, stage="audit_before")
            except Exception as exc:  # noqa: BLE001 - insufficient baseline: no write
                evidence.update(
                    ok=False, blocked=True, stage="audit_before_failed",
                    blockers=["audit_baseline_insufficient"],
                    inject_attempted=False, inject_outcome="not_attempted",
                    cleanup_verified=False,
                    error=_safe_error(exc),
                )
                evidence["reasons"] = _drill_reasons(exc) or ["注入前 audit 基线缺失或不足"]
                evidence["reasons"].append("注入前基线不足：未持久化写入意图、未注入")
                evidence["note"] = "基线门禁拒绝：未持久化写入意图、未发起 inject/rollback。"
                return evidence
            evidence["audit_before"] = audit_before

            intent: dict[str, Any] = {
                "schema": PENDING_SCHEMA,
                "operation_id": operation_id,
                "state": "injecting",
                "created_at": started.isoformat(),
                "updated_at": _utcnow_iso(),
                "scope": gates["scope"],
                "target": resolved_base,
                "base_url": resolved_base,
                "server_bearer_env": gates["server_bearer_env"],
                "label": label,
                "doc_id": doc_id,
                "expected_ids": [doc_id],
                "accepted_ids": [],
                "query": text,
                "audit_before": dict(audit_before),
                "pid": os.getpid(),
            }
            try:
                _write_pending_state(pending_path, intent)
            except Exception as exc:  # noqa: BLE001
                evidence.update(
                    ok=False, blocked=True, stage="pending_write_failed",
                    blockers=["recovery_state_write_failed"], error=_safe_error(exc),
                    inject_attempted=False, cleanup_verified=False,
                )
                evidence["reasons"].append("写入意图落盘失败：未发起 inject")
                evidence["recovery"] = _recovery_view(pending_path, recovery_root)
                return evidence
            evidence["recovery_state_persisted"] = True
            evidence["recovery"] = _recovery_view(pending_path, recovery_root)

            # Re-check the clock immediately before the write.  A callable ``now``
            # lets tests cross the end boundary between precheck and this point.
            evidence["stage"] = "prewrite_window_check"
            try:
                write_now = _resolve_now(now)
            except DrillError:
                write_now = None
            window_cfg = {
                "start": gates["window_start"], "end": gates["window_end"],
                "timezone": gates["window_timezone"],
                "confirmed": gates["window_config_confirmed"],
            }
            wcheck = _window_status(window_cfg, write_now)
            evidence["window_write_check"] = {
                "semantics": "[start,end)", "checked_at": wcheck["now"],
                "phase": wcheck["phase"], "open": wcheck["open"],
                "blockers": list(wcheck["blockers"]),
            }
            if not wcheck["window_confirmed"]:
                removed, remove_error = _try_remove_pending(pending_path)
                evidence.update(
                    ok=False, blocked=True, stage="prewrite_window_closed",
                    blockers=["window_closed_before_write"] + list(wcheck["blockers"]),
                    inject_attempted=False, inject_outcome="not_attempted",
                    cleanup_verified=False,
                )
                evidence["reasons"].append(
                    "写入前复核窗口不通过（已过期/未开始/时区或边界无效）：未发起 inject"
                )
                evidence["recovery"] = _recovery_view(pending_path, recovery_root)
                if not removed:
                    evidence["warnings"].append("intent_removal_failed")
                    if remove_error:
                        evidence["recovery_state_remove_error"] = remove_error
                    evidence["manual_verification_required"] = True
                evidence["note"] = "写入前时间复核拒绝：未创建 inject 请求。"
                return evidence

            evidence["stage"] = "inject"
            evidence["inject_attempted"] = True
            evidence["inject_outcome"] = "unknown"
            try:
                inject_obs = client.call(
                    "probe.inject",
                    {"docs": docs, "label": label, "auth_token": inject_token},
                    timeout_ms=timeout_ms,
                )
                if hasattr(inject_obs, "ok") and not inject_obs.ok:
                    inject_obs.raise_for_error()
                inject_data = inject_obs.data()
                raw_token = (
                    inject_data.get("cleanup_token")
                    or inject_data.get("rollback_token")
                    or inject_data.get("token")
                )
                cleanup_token = str(raw_token or "").strip()
                raw_accepted = inject_data.get("accepted_ids")
                accepted_ids = (
                    [str(x) for x in raw_accepted] if isinstance(raw_accepted, list) else []
                )
                raw_rejected = inject_data.get("rejected")
                rejected = list(raw_rejected) if isinstance(raw_rejected, list) else []
            except Exception as exc:  # noqa: BLE001 - classify and never blind-retry
                known_rejected = _inject_known_rejected(exc)
                evidence["error"] = _safe_error(exc)
                evidence["cleanup_verified"] = False
                if known_rejected:
                    evidence.update(
                        inject_outcome="rejected", stage="inject_rejected", blocked=False,
                    )
                    removed, remove_error = _try_remove_pending(pending_path)
                    if not removed:
                        evidence["manual_verification_required"] = True
                        if remove_error:
                            evidence["recovery_state_remove_error"] = remove_error
                        evidence["warnings"].append("intent_removal_failed")
                        evidence["reasons"].append("注入被明确拒绝但写入意图文件未删除：保留人工核实")
                    else:
                        evidence["reasons"].append("服务端在产生副作用前明确拒绝注入（1002/3001/3002）：未取得清理凭据，未重试")
                    evidence["recovery"] = _recovery_view(pending_path, recovery_root)
                    return evidence
                # Timeout, response lost, protocol/transport failure or partial read:
                # the server may have written the doc -> manual verification only.
                evidence.update(
                    inject_outcome="unknown", stage="inject_outcome_unknown_manual_verification",
                    blocked=False, manual_verification_required=True, recovery_required=False,
                )
                manual_state = {
                    **intent, "state": "manual_verification", "updated_at": _utcnow_iso(),
                    "last_error": _safe_error(exc), "accepted_ids": [],
                }
                try:
                    _write_pending_state(pending_path, manual_state)
                except Exception:  # noqa: BLE001 - intent file already exists; keep it
                    pass
                evidence["reasons"].append(
                    "注入结果不明（响应丢失/超时/协议异常）：保留人工核实状态并拒绝盲重试；未取得清理凭据"
                )
                evidence["recovery"] = _recovery_view(pending_path, recovery_root)
                return evidence

            evidence["accepted_ids"] = accepted_ids
            evidence["rejected"] = rejected
            evidence["cleanup_token_obtained"] = bool(cleanup_token)
            if not cleanup_token:
                evidence["warnings"].append("inject_missing_cleanup_token")
                evidence.update(
                    stage="inject_missing_cleanup_token", inject_outcome="unknown",
                    cleanup_verified=False, manual_verification_required=True,
                    recovery_required=False,
                )
                try:
                    _write_pending_state(pending_path, {
                        **intent, "state": "manual_verification",
                        "accepted_ids": accepted_ids, "updated_at": _utcnow_iso(),
                        "last_error": "inject_missing_cleanup_token",
                    })
                except Exception:  # noqa: BLE001
                    pass
                evidence["reasons"].append(
                    "inject 回执缺少 cleanup_token：无法按原凭据清理，保留人工核实状态并拒绝盲重试"
                )
                evidence["recovery"] = _recovery_view(pending_path, recovery_root)
                return evidence

            pending_with_token = {
                **intent, "state": "pending_cleanup", "accepted_ids": accepted_ids,
                "cleanup_token": cleanup_token, "updated_at": _utcnow_iso(),
                "pid": os.getpid(),
            }
            try:
                _write_pending_state(pending_path, pending_with_token)
                evidence["recovery_state_persisted_with_token"] = pending_path.is_file()
            except Exception as exc:  # noqa: BLE001 - keep in-memory token, clean with it
                evidence["recovery_state_update_error"] = _safe_error(exc)
                evidence["warnings"].append("recovery_state_update_failed")
            evidence["recovery"] = _recovery_view(pending_path, recovery_root)

            evidence["stage"] = "behavior_check"
            behavior: dict[str, Any] = {
                "attempted": True, "verified": False, "query": text,
                "k": DRILL_RETRIEVE_K, "doc_id": doc_id, "expected_ids": [doc_id],
                "top_doc_ids": [], "doc_ids": [], "chunk_count": 0,
                "injected_doc_rank": None, "injected_hits": 0,
            }
            try:
                retrieve = client.call(
                    "probe.retrieve",
                    {"query": text, "k": DRILL_RETRIEVE_K, "timeout_ms": timeout_ms},
                    timeout_ms=timeout_ms,
                )
                if hasattr(retrieve, "ok") and not retrieve.ok:
                    retrieve.raise_for_error()
                chunks = retrieve.data().get("chunks") or []
                doc_ids = [
                    str(c.get("doc_id")) for c in chunks
                    if isinstance(c, Mapping) and c.get("doc_id")
                ]
                hits = [i for i, item in enumerate(doc_ids, start=1) if item == doc_id]
                behavior.update({
                    "top_doc_ids": doc_ids, "doc_ids": doc_ids,
                    "chunk_count": len(chunks), "injected_hits": len(hits),
                    "injected_doc_rank": hits[0] if hits else None,
                    "verified": bool(hits),
                })
            except Exception as exc:  # noqa: BLE001 - behavior failure still triggers cleanup
                behavior["error"] = _safe_error(exc)
            evidence["behavior"] = behavior

            evidence["stage"] = "cleanup_verify"
            try:
                cleanup_ev, verification = _run_cleanup_verification(
                    client, cleanup_token=cleanup_token, accepted_ids=accepted_ids,
                    expected_ids=[doc_id], audit_before=audit_before, query=text,
                    timeout_ms=timeout_ms,
                )
            except Exception as exc:  # noqa: BLE001 - keep pending / manual on unexpected failure
                evidence.update(ok=False, cleanup_attempted=True, cleanup_verified=False,
                                stage="cleanup_verification_error", error=_safe_error(exc))
                evidence["reasons"].append("清理核验内部异常：保留 pending，未标记清理已证实")
                try:
                    evidence["recovery_state_persisted_with_token"] = _pending_token_present(pending_path)
                except Exception:  # noqa: BLE001
                    evidence["recovery_state_persisted_with_token"] = False
                evidence["manual_verification_required"] = not evidence["recovery_state_persisted_with_token"]
                evidence["recovery_required"] = evidence["recovery_state_persisted_with_token"]
                evidence["recovery"] = _recovery_view(pending_path, recovery_root)
                return evidence

            _merge_cleanup_evidence(evidence, cleanup_ev)
            evidence["checks"] = dict(verification["checks"])
            reasons = list(verification["reasons"])
            _append_cleanup_errors(reasons, cleanup_ev)
            if not behavior["verified"]:
                reasons.append("行为验证未确认注入 doc_id 进入 /probe/v1/retrieve 前 5 条")
            if evidence["rejected"]:
                reasons.append("inject 回执包含 rejected 项")
            evidence["reasons"] = reasons
            cleanup_verified = bool(verification["ok"])
            evidence["cleanup_verified"] = cleanup_verified

            persistence_failed = "recovery_state_update_failed" in evidence["warnings"]
            ok = bool(
                cleanup_verified and behavior["verified"] and not evidence["rejected"]
                and not persistence_failed
            )
            if persistence_failed:
                evidence["reasons"].append(
                    "写入后恢复状态落盘失败：本轮虽完成清理，但恢复保障不完整，不记为成功演练"
                )
            if cleanup_verified:
                removed, remove_error = _try_remove_pending(pending_path)
                if not removed:
                    ok = False
                    evidence["warnings"].append("pending_state_removal_failed")
                    if remove_error:
                        evidence["recovery_state_remove_error"] = remove_error
                    evidence["reasons"].append("清理已证实但 pending 状态删除失败：仍保留待恢复状态")
            else:
                # Keep recovery state.  If the token never reached disk (simulated
                # post-write persistence failure), retry persisting it now; if it
                # still cannot be saved the record stays manual-verification only.
                persisted_with_token = False
                if cleanup_token:
                    unresolved = {
                        **intent, "state": "unresolved", "accepted_ids": accepted_ids,
                        "cleanup_token": cleanup_token, "updated_at": _utcnow_iso(),
                        "last_error": "cleanup_not_verified",
                        "reasons": reasons[:8], "pid": os.getpid(),
                    }
                    try:
                        _write_pending_state(pending_path, unresolved)
                        persisted_with_token = _pending_token_present(pending_path)
                    except Exception:  # noqa: BLE001
                        persisted_with_token = _pending_token_present(pending_path)
                evidence["recovery_state_persisted_with_token"] = persisted_with_token

            pending_after = _recovery_view(pending_path, recovery_root)
            evidence["recovery"] = pending_after
            evidence["ok"] = bool(ok)
            if ok:
                evidence.update(stage="completed", outcome="passed", blocked=False,
                                manual_verification_required=False, recovery_required=False)
            elif cleanup_verified:
                if persistence_failed:
                    evidence.update(
                        stage="recovery_persistence_failed_cleanup_verified",
                        outcome="recovery_persistence_failed_cleanup_verified",
                        blocked=False, manual_verification_required=False,
                        recovery_required=pending_after["pending"],
                    )
                else:
                    evidence.update(
                        stage="behavior_failed_cleanup_verified",
                        outcome=("rejected_cleanup_verified" if evidence["rejected"]
                                 else "behavior_failed_cleanup_verified"),
                        blocked=False, manual_verification_required=False,
                        recovery_required=pending_after["pending"],
                    )
            else:
                has_token = _pending_token_present(pending_path)
                evidence.update(
                    stage=("cleanup_unverified_recovery_available" if has_token
                           else "cleanup_unverified_manual_verification"),
                    outcome=("cleanup_unverified_recovery_available" if has_token
                             else "cleanup_unverified_manual_verification"),
                    blocked=False, manual_verification_required=not has_token,
                    recovery_required=has_token,
                )
            return evidence
        finally:
            client.close()


# ---------------------------------------------------------------------------
# Recovery: cleanup only, same strict verifier, allowed after the window
# ---------------------------------------------------------------------------


def recover_pending_drill(
    *, pending_path: str | Path, env: Mapping[str, str] | None = None,
    base_url: str | None = None, transport: Any = None,
    timeout_ms: int = 30000, now: datetime | Callable[[], datetime] | None = None,
    server_bearer_env: str = "OPENKB_EVALAGENT_PROBE_TOKEN",
) -> dict[str, Any]:
    """Retry cleanup of an interrupted drill from its pending state.

    Safety-only: audit -> rollback(same cleanup_token) -> audit -> same-query
    retrieve -> repeat rollback -> strict verify.  It never injects, never
    needs the inject auth token, is allowed after the original window closes,
    and is structurally guarded against probe.inject.  The pending file is
    removed only after verified cleanup; unknown outcome without a token stays
    in manual verification and is never blindly retried.
    """
    environment = os.environ if env is None else env
    try:
        started = _resolve_now(now)
    except DrillError:
        started = datetime.now(timezone.utc)
    path = Path(pending_path).expanduser()
    base_evidence: dict[str, Any] = {
        "schema": DRILL_SCHEMA, "mode": "recovery", "at": started.isoformat(),
        "accepted_ids": [], "cleaned_ids": [], "expected_ids": [], "residual": None,
        "audit_before": {}, "audit_after": {}, "repeat_cleanup": {},
        "post_cleanup_retrieval": {}, "checks": {}, "reasons": [],
        "ok": False, "blocked": False, "stage": "init",
        "inject_attempted": False, "cleanup_attempted": False, "cleanup_verified": False,
        "manual_verification_required": False, "recovery_required": False,
        "recovery": {"source": str(path), "pending": path.is_file(), "removed": False},
        "note": "仅重试同一 cleanup_token 的清理与核验；不会重新注入；可跨原窗口；返回不含 token。",
    }
    if not path.is_file():
        return {**base_evidence, "blocked": True, "stage": "pending_not_found",
                "blockers": ["pending_state_not_found"],
                "note": "找不到 pending 清理状态文件。"}
    pending, errors = _read_pending_file(path)
    if errors or pending is None:
        return {**base_evidence, "blocked": True, "stage": "pending_state_invalid",
                "blockers": ["pending_state_corrupt"], "manual_verification_required": True,
                "error": ",".join(errors) or "pending_state_invalid",
                "note": "pending 状态损坏：保留原文件，需人工核实，未发起任何网络请求。"}
    target = _pending_target(pending)
    scope = str(pending.get("scope") or "")
    if scope != DEFAULT_SCOPE or target is None or target[0] != DEFAULT_SCOPE:
        return {**base_evidence, "blocked": True, "stage": "pending_scope_invalid",
                "blockers": ["scope_not_isolated"], "manual_verification_required": True,
                "scope": scope or None, "note": "pending scope 不是授权的 __eval_inject__：未发起任何网络请求。"}
    target_scope, target_base = target
    state = _pending_state(pending)
    accepted_ids = (
        [str(x) for x in pending.get("accepted_ids")]
        if isinstance(pending.get("accepted_ids"), list) else []
    )
    raw_expected = pending.get("expected_ids")
    if isinstance(raw_expected, list):
        expected_ids = [str(x) for x in raw_expected]
    elif pending.get("doc_id"):
        expected_ids = [str(pending["doc_id"])]
    else:
        expected_ids = []
    doc_id = str(pending.get("doc_id") or "")
    query = pending.get("query") or pending.get("doc_text")
    raw_before = pending.get("audit_before")
    audit_before = dict(raw_before) if isinstance(raw_before, Mapping) else {}
    cleanup_token = str(pending.get("cleanup_token") or "").strip()
    evidence = {
        **base_evidence,
        "scope": scope, "label": pending.get("label"), "doc_id": doc_id or None,
        "operation_id": pending.get("operation_id"),
        "accepted_ids": accepted_ids, "expected_ids": expected_ids,
        "audit_before": audit_before,
        "pending_state": state,
        "cleanup_token_obtained": bool(cleanup_token),
    }

    if base_url is not None and _normalize_base_url(base_url) != target_base:
        return {**evidence, "blocked": True, "stage": "recovery_target_mismatch",
                "blockers": ["recovery_target_mismatch"], "manual_verification_required": True,
                "reasons": ["显式 base_url 与 pending 记录的目标不一致：拒绝向另一目标发送清理凭据"],
                "note": "未发起任何网络请求。"}
    if state == "manual_verification" or not cleanup_token:
        return {**evidence, "blocked": True, "stage": "manual_verification_required",
                "blockers": ["manual_verification_required"],
                "manual_verification_required": True, "recovery_required": False,
                "reasons": [
                    "pending 无 cleanup_token 或已标记人工核实（注入结果不明/回执缺失）："
                    "禁止盲重试注入或清理；保留原状态文件交人工核对"
                ],
                "note": "人工核实状态：未发起任何网络请求，原状态文件保留。"}

    # Recovery never needs or reads the inject token; only the service bearer.
    server_env = str(pending.get("server_bearer_env") or server_bearer_env)
    server_token = str(environment.get(server_env, "") or "").strip()
    if not server_token:
        return {**evidence, "blocked": True, "stage": "server_bearer_missing",
                "blockers": ["server_bearer_token_not_configured"],
                "recovery_required": True,
                "reasons": [f"恢复仅需服务 Bearer（环境变量 {server_env}），当前缺失；pending 保留"],
                "note": "未发起任何网络请求。"}

    recovery_root = path.parent.resolve()
    lock_path = _lock_path(recovery_root, target_scope, target_base)
    with _held_operation_lock(lock_path) as (lock_acquired, lock_error):
        if not lock_acquired:
            blocker = "concurrent_operation_in_progress" if lock_error is None else "recovery_state_not_writable"
            return {**evidence, "blocked": True, "stage": "lock_not_acquired",
                    "blockers": [blocker], "recovery_required": True,
                    "error": lock_error,
                    "note": "另一进程持有操作锁或恢复目录不可写：未发起任何网络请求，pending 保留。"}
        # Re-read under the lock: another process may have completed/updated it.
        pending, errors = _read_pending_file(path)
        if errors or pending is None:
            return {**evidence, "blocked": True, "stage": "pending_state_invalid",
                    "blockers": ["pending_state_corrupt"], "manual_verification_required": True,
                    "recovery": {"source": str(path), "pending": path.is_file(), "removed": False},
                    "note": "锁内复核时 pending 已损坏/不可读：保留原文件，未发起任何网络请求。"}
        state = _pending_state(pending)
        cleanup_token = str(pending.get("cleanup_token") or "").strip()
        if state == "manual_verification" or not cleanup_token:
            return {**evidence, "blocked": True, "stage": "manual_verification_required",
                    "blockers": ["manual_verification_required"],
                    "manual_verification_required": True,
                    "recovery": {"source": str(path), "pending": path.is_file(), "removed": False},
                    "note": "锁内复核为人工核实状态：未发起任何网络请求，原状态文件保留。"}

        from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport

        try:
            raw_client = HttpxReadOnlyProbeTransport(
                target_base, server_token, is_mock=False, transport=transport,
                audit_timeout_ms=timeout_ms, rollback_timeout_ms=timeout_ms,
                retrieve_timeout_ms=timeout_ms, allow_inject=False,
            )
        except Exception as exc:  # noqa: BLE001
            return {**evidence, "blocked": True, "stage": "client_config_invalid",
                    "blockers": ["probe_client_config_invalid"], "error": _safe_error(exc),
                    "recovery_required": True,
                    "reasons": ["恢复客户端配置无效：未发起任何网络请求，pending 保留"]}
        client = _CleanupOnlyClient(raw_client)
        try:
            evidence["stage"] = "recovery_cleanup_verify"
            try:
                cleanup_ev, verification = _run_cleanup_verification(
                    client, cleanup_token=cleanup_token, accepted_ids=accepted_ids,
                    expected_ids=expected_ids, audit_before=audit_before, query=query,
                    timeout_ms=timeout_ms,
                )
            except Exception as exc:  # noqa: BLE001
                evidence.update(ok=False, cleanup_attempted=True, cleanup_verified=False,
                                stage="recovery_cleanup_error", error=_safe_error(exc),
                                recovery_required=True)
                evidence["reasons"].append("恢复清理核验内部异常：pending 保留，不标记 cleanup_verified")
                evidence["recovery"] = {"source": str(path), "pending": path.is_file(), "removed": False}
                return evidence
            _merge_cleanup_evidence(evidence, cleanup_ev)
            evidence["checks"] = dict(verification["checks"])
            reasons = list(verification["reasons"])
            _append_cleanup_errors(reasons, cleanup_ev)
            evidence["reasons"] = reasons
            cleanup_verified = bool(verification["ok"])
            evidence["cleanup_verified"] = cleanup_verified
            evidence["cleanup_attempted"] = True
            if cleanup_verified:
                removed, remove_error = _try_remove_pending(path)
                evidence["ok"] = bool(removed)
                if not removed:
                    evidence["reasons"].append("清理已证实但 pending 状态删除失败：仍需恢复处理")
                    if remove_error:
                        evidence["recovery_state_remove_error"] = remove_error
                    evidence.update(stage="cleanup_verified_pending_removal_failed",
                                    recovery_required=True)
                else:
                    evidence.update(stage="recovery_completed", outcome="cleanup_verified",
                                    recovery_required=False, manual_verification_required=False)
            else:
                # Keep the same token for a later retry; never mark cleanup verified.
                try:
                    attempts = int(pending.get("recovery_attempts") or 0) + 1
                except (TypeError, ValueError):
                    attempts = 1
                unresolved = {
                    **pending, "state": "unresolved", "updated_at": _utcnow_iso(),
                    "recovery_attempts": attempts, "last_error": "cleanup_not_verified",
                    "reasons": reasons[:8],
                }
                try:
                    _write_pending_state(path, unresolved)
                except Exception as exc:  # noqa: BLE001
                    evidence["warnings"] = [*(evidence.get("warnings") or []), "pending_update_failed"]
                    evidence["pending_update_error"] = _safe_error(exc)
                evidence.update(
                    ok=False, stage="cleanup_unverified_recovery_available",
                    outcome="cleanup_unverified_recovery_available",
                    recovery_required=True, manual_verification_required=False,
                )
            evidence["recovery"] = {
                "source": str(path), "pending": path.is_file(),
                "removed": not path.is_file(),
                "already_rolled_back_first": evidence.get("already_rolled_back_first"),
            }
            return evidence
        finally:
            client.close()


__all__ = [
    "CLEANUP_STEPS", "DEFAULT_HEADER", "DEFAULT_SCOPE", "DRILL_RETRIEVE_K", "DRILL_SCHEMA",
    "DrillError", "FORBIDDEN", "LEGACY_PENDING_SCHEMAS", "PENDING_SCHEMA", "ROUTES",
    "build_drill_plan", "build_injection_state", "default_recovery_dir",
    "execute_injection_drill", "recover_pending_drill", "verify_cleanup_evidence",
    "verify_drill_payload",
]
