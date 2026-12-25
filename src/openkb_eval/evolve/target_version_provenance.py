"""Truthful target-version provenance for formal retests.

The 2026-12-20/21 FastGPT report batches do not record an effective target
system version, and FastGPT exposes no controlled version/config read
interface.  ``config/retest.json`` nevertheless derives both
``baseline_system_version`` and ``current_version`` from the local *Wiki*
retrieval config state.  Those digests are legitimate for the local Wiki
mechanism, but they must never be presented as the FastGPT version.

This module is read-only and opt-in: it audits a retest configuration, computes
the observable state digest for the local Wiki consumer, and returns an
explicit ``unavailable`` marker for targets that cannot be read in a
controlled way.  It does not edit configs, gateways, report stores or any
historical record; callers decide how to surface the missing version.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping

#: The only target for which ``retrieval_config`` is a controlled, local,
#: reversible object today (kept in sync with
#: ``formal_assembly.controlled_retrieval_supported``).
_LOCAL_CONTROLLED_RETRIEVAL_TARGETS = frozenset({"wiki_zh"})
_UNAVAILABLE_KINDS = frozenset({"unavailable", "engineering", "none"})
_FASTGPT = "fastgpt"


def canonical_state_digest(state: Mapping[str, Any]) -> str:
    """Return the ``sha256:`` digest used by :class:`ChangeExecutor` for state.

    Mirrors ``change_executor._digest`` / ``_encode`` without importing a
    private helper; this makes it possible to prove that a configured version
    is the hash of a JSON state rather than of an external system.
    """
    encoded = json.dumps(
        state, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _controlled_retrieval_supported(target_id: str) -> bool:
    try:
        from openkb_eval.evolve.formal_assembly import controlled_retrieval_supported

        return bool(controlled_retrieval_supported(target_id))
    except Exception:  # noqa: BLE001 - fall back to the local allowlist if assembly is unavailable
        return str(target_id or "").strip().lower() in _LOCAL_CONTROLLED_RETRIEVAL_TARGETS


def unavailable_target_version(target_id: str = _FASTGPT, *, reason_code: str,
                               reason: str) -> dict[str, Any]:
    """Structured "version is not available" value; never a digest placeholder."""
    return {
        "status": "unavailable",
        "target_id": str(target_id),
        "reason_code": reason_code,
        "reason": reason,
    }


@dataclass(frozen=True)
class VersionSourceAudit:
    target_id: str
    baseline_system_version: str | None
    current_version_declared: dict[str, Any]
    current_version_kind: str | None
    current_version_path: str | None
    current_version_digest: str | None
    current_version_source: str
    current_version_error: str | None
    source_file_sha256: str | None
    source_state: dict[str, Any] | None
    baseline_equals_current: bool
    baseline_is_wiki_state_digest: bool
    target_version: dict[str, Any]
    comparison: dict[str, Any]
    reasons: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _declared_current(config: Mapping[str, Any]) -> dict[str, Any]:
    declared = config.get("current_version")
    return dict(declared) if isinstance(declared, Mapping) else {}


def _wiki_state(
    declared: Mapping[str, Any], *, base_dir: str | Path | None, target_id: str,
) -> tuple[str | None, str | None, str | None, dict[str, Any] | None, str | None]:
    """Return (path, digest, source, state, error) for a local retrieval config."""
    raw_path = declared.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, None, "unresolved", None, "current_version.path 缺失"
    path = Path(raw_path)
    if not path.is_absolute() and base_dir is not None:
        path = Path(base_dir) / path
    path = path.resolve()
    if not path.is_file():
        return str(path), None, "unresolved", None, f"检索配置目标不存在：{path}"
    try:
        from openkb_eval.evolve.retrieval_config_executor import RetrievalConfigExecutor

        executor = RetrievalConfigExecutor(path, target_id=target_id)
        state = executor.read_state()
        observed = str(executor.current_version())
    except Exception as exc:  # noqa: BLE001 - an unreadable source is an explicit result
        return str(path), None, "unresolved", None, f"{type(exc).__name__}: {exc}"
    canonical = canonical_state_digest(state)
    if observed != canonical:
        return (
            str(path), observed, "retrieval_config_unverified", state,
            f"执行器摘要 {observed} 与本地状态规范化摘要 {canonical} 不一致",
        )
    return str(path), observed, "wiki_retrieval_config_state_digest", state, None


def audit_version_sources(
    config: Mapping[str, Any], *, base_dir: str | Path | None = None,
    target_id: str | None = None,
) -> VersionSourceAudit:
    """Audit ``baseline_system_version`` / ``current_version`` truthfully.

    ``base_dir`` anchors relative paths (the repo root for ``config/retest.json``).
    No network or write is performed.
    """
    if not isinstance(config, Mapping):
        raise ValueError("复测配置须为对象")
    declared = _declared_current(config)
    kind = str(declared.get("kind") or "").strip() or None
    configured_target = declared.get("target_id")
    target = str(
        target_id or config.get("target_id") or configured_target or _FASTGPT
    ).strip()
    raw_baseline = config.get("baseline_system_version")
    baseline = raw_baseline.strip() if isinstance(raw_baseline, str) and raw_baseline.strip() else None

    reasons: list[str] = []
    source_error: str | None = None
    digest: str | None = None
    source = "not_applicable"
    state: dict[str, Any] | None = None
    path: str | None = None
    file_sha: str | None = None
    canonical_digest: str | None = None
    if kind == "retrieval_config":
        path, digest, source, state, source_error = _wiki_state(
            declared, base_dir=base_dir, target_id=str(configured_target or target),
        )
        if path and Path(path).is_file():
            try:
                file_sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            except OSError:
                file_sha = None
        if state is not None:
            canonical_digest = canonical_state_digest(state)
    elif kind in _UNAVAILABLE_KINDS:
        source = f"declared_{kind}"
    elif kind is None:
        source = "unresolved"
        source_error = "current_version 缺失或 kind 为空"
    else:
        source = "unsupported_by_audit"
        source_error = f"本审计未读取 current_version.kind={kind} 的执行器"

    baseline_equals_current = bool(
        baseline is not None and digest is not None and baseline == digest
    )
    baseline_is_wiki_state_digest = bool(
        baseline is not None
        and state is not None
        and baseline in {digest, canonical_digest}
    )

    controlled = _controlled_retrieval_supported(target)
    wiki_state_used_for_target = bool(kind == "retrieval_config" and target != "wiki_zh")
    if target == _FASTGPT:
        target_version = unavailable_target_version(
            target,
            reason_code="NO_CONTROLLED_VERSION_READ_INTERFACE",
            reason=(
                "FastGPT 仅暴露只读 query/retrieve/audit；没有受控的目标版本或检索配置读取接口"
                "（formal_assembly.controlled_retrieval_supported('fastgpt') 为 False）。"
                "报告批次的 scope/results/capability 与 shared v1.3 的 run/run_metric 也未记录"
                "FastGPT 生效版本（仅 probe/scoring/registry/wire 版本）；/probe/v1/capability "
                "只返回 probe_version，不返回 FastGPT build/git/版本。"
            ),
        )
        target_version["controlled_retrieval_supported"] = False
        target_version["config_uses_wiki_state_as_target_version"] = wiki_state_used_for_target
        target_version["wiki_state_digest"] = digest if wiki_state_used_for_target else None
        reasons.append(
            "FastGPT 无受控版本/配置读取接口；无法读取真实生效版本，正式版本比较与收益判定不可用。"
        )
        if wiki_state_used_for_target:
            shown = digest or f"（无法读取：{source_error or '原因未知'}）"
            reasons.append(
                "current_version 实际指向本地 Wiki 检索配置 "
                f"{declared.get('path')}（kind=retrieval_config），在 target_id=fastgpt 下算得 "
                f"{shown}；该值是 Wiki JSON 状态的规范化 sha256，不是 FastGPT 生效版本。"
            )
        if baseline_is_wiki_state_digest:
            reasons.append(
                f"baseline_system_version={baseline} 与 Wiki 状态摘要相同；基线“版本”同样来自 "
                "Wiki 配置，不能作为 FastGPT 基线版本。"
            )
        elif baseline is not None and wiki_state_used_for_target and digest is not None:
            reasons.append(
                f"baseline_system_version={baseline} 与当前 Wiki 状态摘要 {digest} 不同；"
                "无论是否相等都不能作为 FastGPT 版本。"
            )
        elif baseline is not None:
            reasons.append(
                f"baseline_system_version={baseline} 没有 FastGPT 受控读取来源，不能核验为真实目标版本。"
            )
        else:
            reasons.append("baseline_system_version 缺失。")
        if baseline_equals_current and wiki_state_used_for_target:
            reasons.append(
                "baseline_system_version 与 current_version() 当前返回值相等；该相等只说明二者同源"
                "于同一 Wiki 状态，不能证明 FastGPT 基线=当前。"
            )
    else:
        if controlled and kind == "retrieval_config" and digest is not None:
            target_version = {
                "status": "observed",
                "target_id": target,
                "source": source,
                "digest": digest,
                "source_path": path,
                "source_file_sha256": file_sha,
                "state": state,
                "controlled_retrieval_supported": True,
            }
        else:
            target_version = unavailable_target_version(
                target,
                reason_code="NO_CONTROLLED_VERSION_READ_INTERFACE",
                reason=(
                    f"目标 {target} 没有可由本审计核验的受控版本读取接口"
                    "（仅 wiki_zh 的本地 retrieval_config 状态可读）。"
                ),
            )
            target_version["controlled_retrieval_supported"] = controlled

    if target_version["status"] != "observed":
        comparison = {
            "allowed": False,
            "code": "TARGET_VERSION_UNAVAILABLE",
            "reason": (
                "目标真实版本不可得；不能进行正式版本身份/版本一致性比较，"
                "也不得把 Wiki 状态摘要或其他来源摘要当作目标版本。"
            ),
        }
    elif baseline is None:
        comparison = {
            "allowed": False, "code": "BASELINE_VERSION_MISSING",
            "reason": "baseline_system_version 缺失，无法确认基线版本。",
        }
    elif not baseline_equals_current:
        comparison = {
            "allowed": False, "code": "BASELINE_CURRENT_VERSION_MISMATCH",
            "reason": "baseline_system_version 与当前受控读取的目标版本不一致。",
        }
    elif baseline != target_version.get("digest"):
        comparison = {
            "allowed": False, "code": "BASELINE_NOT_TARGET_DIGEST",
            "reason": "baseline_system_version 不是当前受控读取的目标版本摘要。",
        }
    else:
        comparison = {
            "allowed": True, "code": "VERSION_OBSERVED_AND_MATCHED",
            "reason": "目标版本可由受控接口读取，且基线与当前版本一致。",
        }
    if kind == "retrieval_config" and target != "wiki_zh" and not controlled:
        reasons.append(
            f"formal_assembly.controlled_retrieval_supported({target!r})=False：本地 retrieval_config "
            "执行器仅对 wiki_zh 受控，不能把本地 JSON 写入/Wiki 摘要当作 FastGPT 受控读取或生效证据。"
        )
    if source_error and kind == "retrieval_config":
        reasons.append(f"current_version 读取异常：{source_error}")

    recommendations = [
        "不要把 results/wiki_retrieval_config.json 或其状态摘要（sha256）填作 FastGPT 的 "
        "baseline_system_version/current_version；将其限定给 wiki_zh 本地机制回归。",
        "FastGPT 版本不可得时使用显式不可用表示（例如 current_version.kind='unavailable'、"
        "reason_code='NO_CONTROLLED_VERSION_READ_INTERFACE'），并把测量标为 engineering/非正式；"
        "正式复测与收益归档在取得受控版本读取前应拒绝或保持待定。",
        "在测量落库时补充目标版本证据（FastGPT build/git/版本回执）及语料快照版本；"
        "当前报告库批次与 shared v1.3 run 均无目标系统版本字段。",
        "保留只读测量能力：可继续读历史报告/做工程测量，但不得用历史同值批次或 Wiki 摘要"
        "证明 FastGPT 版本一致、A 重算、提升或收益。",
    ]
    return VersionSourceAudit(
        target_id=target,
        baseline_system_version=baseline,
        current_version_declared=declared,
        current_version_kind=kind,
        current_version_path=path,
        current_version_digest=digest,
        current_version_source=source,
        current_version_error=source_error,
        source_file_sha256=file_sha,
        source_state=state,
        baseline_equals_current=baseline_equals_current,
        baseline_is_wiki_state_digest=baseline_is_wiki_state_digest,
        target_version=target_version,
        comparison=comparison,
        reasons=list(dict.fromkeys(reasons)),
        recommendations=recommendations,
    )


def audit_retest_config(
    path: str | Path, *, base_dir: str | Path | None = None, target_id: str | None = None,
) -> VersionSourceAudit:
    """Read a JSON retest config and audit its version sources (read-only)."""
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(config, Mapping):
        raise ValueError("复测配置须为 JSON 对象")
    return audit_version_sources(config, base_dir=base_dir, target_id=target_id)


def truthful_version_label(audit: VersionSourceAudit) -> str:
    """Short UI/API label that never prints a Wiki digest as the target version."""
    target = audit.target_version
    if target.get("status") == "observed":
        return f"{target.get('target_id')}@{target.get('digest')}"
    return (
        f"unavailable({audit.target_id}:{target.get('reason_code', 'UNKNOWN')})"
    )


__all__ = [
    "VersionSourceAudit",
    "audit_retest_config",
    "audit_version_sources",
    "canonical_state_digest",
    "truthful_version_label",
    "unavailable_target_version",
]
