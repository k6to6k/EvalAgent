"""进化提案：schema 校验、只追加的审批队列、回滚与收益证伪。

存储（`<home>/proposals/`，`home` 默认 `eval/`）：

    inbox/PROP-YYYYMMDD-NNNN.json   一条提案一份文件，状态在文件里流转
    decisions.jsonl                 每次状态流转一行（只追加，决策留痕）
    applied.jsonl                   applied_change / 回滚记录（只追加）

状态机（与 §4.2 四道护栏对齐）：

    pending --approve（人工）--> approved --verify（达标）--> verified
       |                             |--rollback（人工）--> rolled_back
       |                             `--超过 deadline 未达标--> falsified
       `--reject（人工）--> rejected

纪律：
    * 提案只能由人工 CLI 批准/拒绝/回滚；`by` 必填，留痕；
    * 证据里没有 `CHG-`（被测系统变更）时，`confidence` 强制降为 low 并加
      `evidence_insufficient`；批准此类提案需要 `--force`；
    * `approve` **只登记 applied_change，不自动改被测系统**；配置变更由人工按
      提案执行，随后 `snapshot export` + `evolve verify` 复测确认；
    * 超过 `verification_deadline` 仍未达预期 → `falsified`，显式作废，不静默遗忘。
"""
from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..agent import paths, schemas
from ..report import snapshot

SCHEMA_VERSION = "1.0"
_ID_PREFIX = "PROP"
_CHANGE_PREFIX = "APL"
_DEFAULT_DAYS = 14
_MAX_DAYS = 90


class ProposalError(ValueError):
    """提案不合法或状态不允许；`problems` 一次列出全部原因。"""

    def __init__(self, message: str, problems: list[str] | None = None):
        super().__init__(message)
        self.problems = problems or []


class ProposalNotFound(ProposalError):
    """提案编号不存在。"""


def _inbox(home: str | Path | None) -> Path:
    return paths.inbox_dir(home)


def _path_for(proposal_id: str, home: str | Path | None) -> Path:
    try:
        sid = paths.safe_id(proposal_id)
    except ValueError as exc:
        raise ProposalError(str(exc)) from exc
    return _inbox(home) / f"{sid}.json"


def _load(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProposalError(f"提案文件读不出来：{path}（{exc}）") from exc
    if not isinstance(payload, dict):
        raise ProposalError(f"提案文件不是对象：{path}")
    return payload


def _today() -> date:
    return datetime.now(timezone.utc).astimezone().date()


def _parse_date(value: Any) -> date | None:
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _deadline(payload: dict, today: date) -> date:
    raw = payload.get("verification_deadline")
    if raw in (None, ""):
        return today + timedelta(days=_DEFAULT_DAYS)
    parsed = _parse_date(raw)
    if parsed is None:
        raise ProposalError("verification_deadline 必须是 YYYY-MM-DD")
    if parsed <= today:
        raise ProposalError(f"verification_deadline 必须晚于今天（{today.isoformat()}）")
    if parsed > today + timedelta(days=_MAX_DAYS):
        raise ProposalError(f"verification_deadline 最多 {_MAX_DAYS} 天")
    return parsed


def _metric_direction(metric_id: str) -> str:
    try:
        from ..metrics.stats import RULES

        rule = RULES.get(metric_id)
    except Exception:  # pragma: no cover - numpy 缺失时退回默认
        rule = None
    return getattr(rule, "direction", ">=") if rule else ">="


def _refs(proposal: dict) -> list[str]:
    refs = list((proposal.get("trigger") or {}).get("evidence_refs") or [])
    refs += list((proposal.get("root_cause") or {}).get("evidence_refs") or [])
    return list(dict.fromkeys(str(ref) for ref in refs if ref))


def _assemble(payload: dict, *, kb: str, now: str,
              home: str | Path | None = None) -> dict:
    problems = schemas.validate(payload, schemas.PROPOSAL_INPUT_SCHEMA)
    if problems:
        raise ProposalError("提案不合法", problems)

    proposal = copy.deepcopy(payload)
    proposal.setdefault("schema_version", SCHEMA_VERSION)
    proposal["kb"] = str(proposal.get("kb") or kb or "").strip()
    if not proposal["kb"]:
        raise ProposalError("提案缺 kb（可用 --kb 指定）")

    trigger = proposal["trigger"]
    expected = proposal["change"]["expected_outcome"]
    if expected["metric_id"] not in trigger["metrics"]:
        raise ProposalError(
            f"expected_outcome.metric_id={expected['metric_id']} 不在 trigger.metrics 里；"
            "提案要改善的指标必须就是触发立案的指标之一")
    expected.setdefault("direction", _metric_direction(expected["metric_id"]))

    flags: list[str] = list(proposal.get("flags") or [])
    refs = _refs(proposal)
    if not any(ref.startswith("CHG-") for ref in refs):
        proposal["confidence"] = "low"
        if "evidence_insufficient" not in flags:
            flags.append("evidence_insufficient")
    proposal["flags"] = flags

    deadline = _deadline(proposal, (paths.parse_ts(now) or datetime.now(
        timezone.utc)).date())
    proposal["verification_deadline"] = deadline.isoformat()
    proposal["proposal_id"] = paths.next_file_id(_ID_PREFIX, _inbox(home), now=now)
    proposal["status"] = "pending"
    proposal["created_at"] = now
    proposal["approved_by"] = None
    proposal["approved_at"] = None
    proposal["applied_change_id"] = None
    proposal["decision_note"] = ""
    proposal["verified_at"] = None
    proposal["falsified_at"] = None
    proposal["rolled_back_at"] = None
    proposal["history"] = []

    check = schemas.validate(proposal, schemas.PROPOSAL_SCHEMA)
    if check:
        raise ProposalError("生成的提案不合法（内部错误）", check)
    return proposal


def _decide(home: str | Path | None, row: dict) -> None:
    paths.append_jsonl(paths.decisions_path(home), row)


def _transition(proposal: dict, action: str, to: str, by: str, note: str,
                at: str, home: str | Path | None) -> dict:
    old = str(proposal.get("status") or "")
    proposal["status"] = to
    proposal.setdefault("history", []).append({
        "at": at, "action": action, "from": old, "to": to, "by": by, "note": note,
    })
    check = schemas.validate(proposal, schemas.PROPOSAL_SCHEMA)
    if check:
        raise ProposalError("状态流转后的提案不合法（内部错误）", check)
    paths.write_json_atomic(_path_for(proposal["proposal_id"], home), proposal)
    _decide(home, {
        "at": at, "proposal_id": proposal["proposal_id"], "action": action,
        "from": old, "to": to, "by": by, "note": note,
    })
    return proposal


def draft(payload: dict, *, home: str | Path | None = None, kb: str = "",
          now: str | None = None) -> dict:
    """校验并写入一条 pending 提案；返回完整记录。"""
    if not isinstance(payload, dict):
        raise ProposalError("提案必须是 JSON 对象")
    stamp = now or paths.now_iso()
    proposal = _assemble(payload, kb=kb, now=stamp, home=home)
    path = paths.write_json_atomic(_path_for(proposal["proposal_id"], home), proposal)
    _decide(home, {
        "at": stamp, "proposal_id": proposal["proposal_id"], "action": "draft",
        "from": None, "to": "pending", "by": "agent", "note": "",
        "path": str(path).replace("\\", "/"),
    })
    return proposal


def get(proposal_id: str, *, home: str | Path | None = None) -> dict:
    path = _path_for(proposal_id, home)
    if not path.is_file():
        raise ProposalNotFound(f"提案不存在：{proposal_id}")
    return _load(path)


def list_proposals(*, home: str | Path | None = None, status: str = "",
                   kb: str = "", limit: int = 100) -> list[dict]:
    items: list[dict] = []
    for path in sorted(_inbox(home).glob("PROP-*.json")):
        try:
            item = _load(path)
        except ProposalError:
            continue
        if status and item.get("status") != status:
            continue
        if kb and item.get("kb") != kb:
            continue
        items.append(item)
    items.sort(key=lambda p: str(p.get("created_at") or ""), reverse=True)
    return items[:max(1, int(limit))] if limit else items


def decisions(*, home: str | Path | None = None, limit: int = 50) -> list[dict]:
    rows = paths.read_jsonl(paths.decisions_path(home))
    rows.reverse()
    return rows[:max(1, int(limit))]


def stats(*, home: str | Path | None = None) -> dict:
    items = list_proposals(home=home, limit=0)
    by_status: dict[str, int] = {}
    by_kb: dict[str, int] = {}
    overdue = 0
    for item in items:
        by_status[item.get("status")] = by_status.get(item.get("status"), 0) + 1
        by_kb[item.get("kb")] = by_kb.get(item.get("kb"), 0) + 1
        if item.get("status") == "approved":
            deadline = _parse_date(item.get("verification_deadline"))
            if deadline and deadline < _today():
                overdue += 1
    return {
        "total": len(items),
        "by_status": by_status,
        "by_kb": by_kb,
        "overdue": overdue,
        "pending_insufficient": sum(
            1 for item in items if item.get("status") == "pending"
            and "evidence_insufficient" in (item.get("flags") or [])),
        "inbox": str(_inbox(home)).replace("\\", "/"),
    }


def approve(proposal_id: str, *, by: str, note: str = "", force: bool = False,
            home: str | Path | None = None, now: str | None = None) -> dict:
    """人工批准：登记 applied_change，提案进入 approved（待复测）。"""
    approver = str(by or "").strip()
    if not approver:
        raise ProposalError("批准必须登记审批人（--by）")
    stamp = now or paths.now_iso()
    proposal = get(proposal_id, home=home)
    if proposal.get("status") != "pending":
        raise ProposalError(f"只有 pending 提案能批准，当前状态 {proposal.get('status')}")
    deadline = _parse_date(proposal.get("verification_deadline"))
    today = (paths.parse_ts(stamp) or datetime.now(timezone.utc)).date()
    if deadline and deadline < today:
        raise ProposalError("verification_deadline 已过，请重新起草提案")
    if "evidence_insufficient" in (proposal.get("flags") or []) and not force:
        raise ProposalError(
            "提案证据不足（没有 CHG- 变更证据），按纪律需 --force 才能批准", [])

    change_id = paths.next_log_id(_CHANGE_PREFIX, paths.applied_path(home), now=stamp)
    applied = {
        "schema_version": SCHEMA_VERSION,
        "change_id": change_id,
        "proposal_id": proposal["proposal_id"],
        "kb": proposal["kb"],
        "kind": "apply",
        "status": "applied",
        "target": proposal["change"]["target"],
        "summary": proposal["change"]["summary"],
        "rollback_plan": proposal["change"]["rollback_plan"],
        "applied_at": stamp,
        "approved_by": approver,
        "note": note,
        "rollback_of": None,
        "verified_effect": None,
    }
    check = schemas.validate(applied, schemas.APPLIED_CHANGE_SCHEMA)
    if check:
        raise ProposalError("applied_change 不合法（内部错误）", check)
    paths.append_jsonl(paths.applied_path(home), applied)
    proposal["approved_by"] = approver
    proposal["approved_at"] = stamp
    proposal["applied_change_id"] = change_id
    proposal["decision_note"] = note
    return _transition(proposal, "approve", "approved", approver, note, stamp, home)


def reject(proposal_id: str, *, by: str, note: str = "",
           home: str | Path | None = None, now: str | None = None) -> dict:
    approver = str(by or "").strip()
    if not approver:
        raise ProposalError("拒绝必须登记审批人（--by）")
    stamp = now or paths.now_iso()
    proposal = get(proposal_id, home=home)
    if proposal.get("status") != "pending":
        raise ProposalError(f"只有 pending 提案能拒绝，当前状态 {proposal.get('status')}")
    proposal["decision_note"] = note
    return _transition(proposal, "reject", "rejected", approver, note, stamp, home)


def rollback(proposal_id: str, *, by: str, note: str = "",
             home: str | Path | None = None, now: str | None = None) -> dict:
    """人工回滚：登记回滚记录，提案进入 rolled_back（复测由外部触发）。"""
    operator = str(by or "").strip()
    if not operator:
        raise ProposalError("回滚必须登记操作人（--by）")
    stamp = now or paths.now_iso()
    proposal = get(proposal_id, home=home)
    if proposal.get("status") not in {"approved", "verified", "falsified"}:
        raise ProposalError(
            f"只有 approved/verified/falsified 提案能回滚，当前状态 {proposal.get('status')}")
    change_id = paths.next_log_id(_CHANGE_PREFIX, paths.applied_path(home), now=stamp)
    record = {
        "schema_version": SCHEMA_VERSION,
        "change_id": change_id,
        "proposal_id": proposal["proposal_id"],
        "kb": proposal["kb"],
        "kind": "rollback",
        "status": "rolled_back",
        "target": proposal["change"]["target"],
        "summary": proposal["change"]["summary"],
        "rollback_plan": proposal["change"]["rollback_plan"],
        "applied_at": stamp,
        "approved_by": operator,
        "note": note,
        "rollback_of": proposal.get("applied_change_id"),
        "verified_effect": None,
    }
    check = schemas.validate(record, schemas.APPLIED_CHANGE_SCHEMA)
    if check:
        raise ProposalError("回滚记录不合法（内部错误）", check)
    paths.append_jsonl(paths.applied_path(home), record)
    proposal["rolled_back_at"] = stamp
    proposal["decision_note"] = note
    return _transition(proposal, "rollback", "rolled_back", operator, note, stamp, home)


def _log_verification(home: str | Path | None, proposal: dict, action: str,
                      effect: dict, at: str) -> None:
    """把 verify 结果追加到 applied.jsonl（不改历史 apply 行）。"""
    record = {
        "schema_version": SCHEMA_VERSION,
        "change_id": paths.next_log_id(_CHANGE_PREFIX, paths.applied_path(home), now=at),
        "proposal_id": proposal["proposal_id"],
        "kb": proposal["kb"],
        "kind": "verify",
        "status": "verified" if action == "verified" else "falsified",
        "target": proposal["change"]["target"],
        "summary": proposal["change"]["summary"],
        "rollback_plan": proposal["change"]["rollback_plan"],
        "applied_at": at,
        "approved_by": "auto",
        "note": proposal.get("decision_note") or "",
        "rollback_of": proposal.get("applied_change_id"),
        "verified_effect": effect,
    }
    check = schemas.validate(record, schemas.APPLIED_CHANGE_SCHEMA)
    if check:
        raise ProposalError("收益核对记录不合法（内部错误）", check)
    paths.append_jsonl(paths.applied_path(home), record)


def _met(point: float, target: float, direction: str) -> bool:
    return point <= target if direction == "<=" else point >= target


def verify(proposal_id: str, *, home: str | Path | None = None,
           now: str | None = None) -> dict:
    """核对生效后是否达标：verified / falsified / waiting。"""
    stamp = now or paths.now_iso()
    moment = paths.parse_ts(stamp) or datetime.now(timezone.utc)
    proposal = get(proposal_id, home=home)
    if proposal.get("status") != "approved":
        raise ProposalError(f"只有 approved 提案能核对收益，当前状态 {proposal.get('status')}")

    expected = proposal["change"]["expected_outcome"]
    metric_id = expected["metric_id"]
    target = float(expected["target"])
    direction = str(expected.get("direction") or ">=")
    approved_at = paths.parse_ts(proposal.get("approved_at"))
    rows = snapshot.read(proposal["kb"], home=home, metric_id=metric_id, limit=0)

    after = [row for row in rows
             if approved_at and (paths.parse_ts(row.get("run_at")) or moment) > approved_at
             and row.get("point") is not None]
    before = [row for row in rows
              if not approved_at or (paths.parse_ts(row.get("run_at")) or moment) <= approved_at]
    baseline = before[0] if before else None
    latest = after[0] if after else None
    deadline = _parse_date(proposal.get("verification_deadline"))
    overdue = bool(deadline and deadline < moment.date())

    if latest is not None:
        point = float(latest["point"])
        effect = {
            "metric_id": metric_id,
            "before": (baseline or {}).get("point"),
            "after": point,
            "target": target,
            "direction": direction,
            "met": _met(point, target, direction),
            "snapshot_id": latest.get("snapshot_id"),
            "run_id": latest.get("run_id"),
            "run_at": latest.get("run_at"),
        }
        if effect["met"]:
            proposal["verified_at"] = stamp
            proposal["verified_effect"] = effect
            proposal["decision_note"] = f"{metric_id} 达到目标 {target}"
            _transition(proposal, "verify", "verified", "auto", "达标", stamp, home)
            _log_verification(home, proposal, "verified", effect, stamp)
            return {"proposal_id": proposal_id, "action": "verified",
                    "proposal": proposal, "effect": effect}
        if overdue:
            proposal["falsified_at"] = stamp
            proposal["verified_effect"] = effect
            proposal["decision_note"] = (
                f"超过 {proposal.get('verification_deadline')} 未达标："
                f"{point} vs 目标 {target}")
            _transition(proposal, "falsify", "falsified", "auto",
                        proposal["decision_note"], stamp, home)
            _log_verification(home, proposal, "falsified", effect, stamp)
            return {"proposal_id": proposal_id, "action": "falsified",
                    "proposal": proposal, "effect": effect}
        return {"proposal_id": proposal_id, "action": "waiting", "proposal": proposal,
                "effect": effect,
                "reason": f"已生效但未达标（{point} vs {target}），deadline "
                          f"{proposal.get('verification_deadline')} 前继续观察"}

    if overdue:
        proposal["falsified_at"] = stamp
        proposal["verified_effect"] = {"metric_id": metric_id, "met": False,
                                       "reason": "生效后没有新的指标快照"}
        proposal["decision_note"] = "生效后没有新的指标快照，无法证明收益"
        _transition(proposal, "falsify", "falsified", "auto",
                    proposal["decision_note"], stamp, home)
        _log_verification(home, proposal, "falsified", proposal["verified_effect"], stamp)
        return {"proposal_id": proposal_id, "action": "falsified",
                "proposal": proposal, "effect": proposal["verified_effect"]}
    return {"proposal_id": proposal_id, "action": "waiting", "proposal": proposal,
            "effect": None, "reason": "生效后还没有该指标的新快照"}


def check_due(*, home: str | Path | None = None, now: str | None = None) -> dict:
    """扫描 approved 提案：达标的置 verified，过期未达标的置 falsified。"""
    stamp = now or paths.now_iso()
    items: list[dict] = []
    counts = {"verified": 0, "falsified": 0, "waiting": 0, "error": 0}
    for proposal in list_proposals(home=home, status="approved", limit=0):
        try:
            outcome = verify(proposal["proposal_id"], home=home, now=stamp)
        except ProposalError as exc:
            counts["error"] += 1
            items.append({"proposal_id": proposal["proposal_id"], "action": "error",
                          "reason": str(exc)})
            continue
        counts[outcome["action"]] = counts.get(outcome["action"], 0) + 1
        items.append({k: v for k, v in outcome.items() if k != "proposal"})
    return {"checked_at": stamp, "counts": counts, "items": items}
