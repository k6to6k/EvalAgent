"""服务端变更单。仅可信 Agent 连接器可登记提案、确认应用及执行回滚。"""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from demo_management_api import ApiError, missing, paginate
from pydantic import BaseModel, ConfigDict, Field

from openkb_eval.security import Actor


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class Proposal(Strict):
    id: str = Field(pattern=r"^[\w-]+$")
    cycle_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    type: str = Field(min_length=1)
    tested_system: str = Field(min_length=1)
    change: dict[str, Any] = Field(min_length=1)
    reason: str = Field(min_length=1)
    expected_benefit: str | dict[str, Any]
    rollback_plan: str | dict[str, Any]
    proposed_by: dict[str, Any]
    evidence: list[dict[str, Any]]
    high_risk: bool = True
    # Only a trusted connector can provide this estimate, in percentage points.
    expected_impact_pp: float | None = Field(default=None, allow_inf_nan=False)
    reversible: bool = False
    security_related: bool = True
    recipe: dict[str, Any] = Field(min_length=1)


class Approval(Strict):
    comment: str = Field(default="", max_length=2000)


class Reason(Strict):
    reason: str = Field(min_length=1, max_length=2000)


def event(actor, action, comment):
    return dict(
        actor=actor.public(),
        decision=action,
        comment=comment,
        at=datetime.now(timezone.utc).isoformat(),
    )


class Changes:
    def __init__(self, path: Path, tasks, rollback=None, *, auto_top_k=False):
        self.auto_top_k = auto_top_k
        self.path, self.tasks, self.rollback = path, tasks, rollback
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS managed_changes (id TEXT PRIMARY KEY, body TEXT NOT NULL)"
            )

    def register(self, proposal: Proposal):
        data = proposal.model_dump()
        if proposal.type not in {
            "configuration",
            "config",
            "rule",
            "prompt",
            "top_k",
            "judge_config",
            "judge_recalibration",
            "threshold",
            "batch",
            "red_team",
            "security",
        }:
            raise ValueError("仅允许登记配置、规则或提示词变更")

        if (
            not data["proposed_by"].get("id")
            or not data["expected_benefit"]
            or not data["rollback_plan"]
        ):
            raise ValueError("提案缺少身份、收益或回滚方案")
        if not isinstance(data["proposed_by"]["id"], str) or not data["proposed_by"]["id"].strip():
            raise ValueError("提案人须提供有效账号")
        data["proposed_by"]["id"] = data["proposed_by"]["id"].strip()
        # Only recognized, narrowly scoped changes may use fewer than two reviewers.
        top_k = (
            proposal.type == "top_k"
            and set(proposal.change) == {"before", "after"}
            and all(type(v) is int and 1 <= v <= 100 for v in proposal.change.values())
            and proposal.change["before"] != proposal.change["after"]
        )
        medium = (
            proposal.type == "judge_config"
            and set(proposal.change) <= {"model", "timeout_ms"}
            and (
                "model" not in proposal.change
                or isinstance(proposal.change["model"], str)
                and proposal.change["model"].strip()
            )
            and (
                "timeout_ms" not in proposal.change
                or type(proposal.change["timeout_ms"]) is int
                and proposal.change["timeout_ms"] > 0
            )
        )
        data["high_risk"] = proposal.high_risk or proposal.security_related or not (top_k or medium)
        data.update(status="pending", approvals=[], history=[], verification=None)
        if (
            self.auto_top_k
            and top_k
            and not data["high_risk"]
            and proposal.reversible
            and callable(self.rollback)
            and proposal.expected_impact_pp is not None
            and abs(proposal.expected_impact_pp) < 1
        ):
            data["status"] = "approved"
            data["auto_approval"] = {
                "rule": "仅非安全类 top_k 微调，可一键回滚，预计影响绝对值小于 1 个百分点",
                "observation_cycles": 2,
                "at": datetime.now(timezone.utc).isoformat(),
            }
            data["history"].append({"decision": "automatic", **data["auto_approval"]})
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO managed_changes VALUES (?,?)", (proposal.id, json.dumps(data)))

    @contextmanager
    def edit(self, key):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT body FROM managed_changes WHERE id=?", (key,)).fetchone()
            if not row:
                raise missing("变更单不存在")
            data = json.loads(row[0])
            yield data
            db.execute("UPDATE managed_changes SET body=? WHERE id=?", (json.dumps(data), key))

    def applied(self, key, reference):
        with self.edit(key) as d:
            votes = [a["actor"] for a in d["approvals"] if a["decision"] == "approve"]
            if d["high_risk"] and (
                len({v["role"] for v in votes}) < 2 or len({v["id"] for v in votes}) < 2
            ):
                raise ValueError("高风险单须两人且角色互异，旧记录须重新提案")
            if d["status"] != "approved" or not isinstance(reference, str) or not reference.strip():
                raise ValueError("须先批准且提供实际生效记录")
            d["status"] = "applied"
            d["history"].append(event(Actor("agent", "EvalAgent", "agent"), "applied", reference))

    def view(self, d, actor):
        out = {k: v for k, v in d.items() if k not in ("recipe", "high_risk")}
        required = 0 if d.get("auto_approval") else 2 if d["high_risk"] else 1
        roles = {a["actor"]["role"] for a in d["approvals"] if a["decision"] == "approve"}
        votes = {a["actor"]["id"] for a in d["approvals"] if a["decision"] == "approve"}
        out["review_requirement"] = dict(
            required_count=required,
            completed_count=len(votes),
            remaining_count=required - len(votes),
            description=(
                "不同人员、不同角色双签"
                if required == 2
                else "独立人工审批"
                if required
                else d["auto_approval"]["rule"]
            ),
        )
        actions = []
        if (
            d["status"] == "pending"
            and actor.allows("reviewer")
            and actor.id not in votes
            and actor.id != d["proposed_by"]["id"]
        ):
            actions = ["reject"] if required == 2 and actor.role in roles else ["approve", "reject"]
        if actor.allows("operator"):
            if d["status"] == "applied" and self.rollback:
                actions.append("revoke")
            if d["status"] in ("applied", "revoked"):
                actions.append("retest")
        out["allowed_actions"] = actions
        if d["verification"]:
            task_id = d["verification"]["task_ids"][-1]
            status = self.tasks.detail(task_id)["task"]["status"]
            out["verification"] = {
                **d["verification"],
                "status": status,
                "summary": "评测任务状态不代表收益已验证",
            }
        return out

    def get(self, key, actor):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT body FROM managed_changes WHERE id=?", (key,)).fetchone()
        if not row:
            raise missing("变更单不存在")
        return self.view(json.loads(row[0]), actor)

    def listing(self, params, actor):
        with closing(sqlite3.connect(self.path)) as db:
            rows = [
                json.loads(r[0])
                for r in db.execute("SELECT body FROM managed_changes ORDER BY rowid DESC")
            ]
        return paginate(
            [
                self.view(d, actor)
                for d in rows
                if all(k in ("cursor", "limit") or d.get(k) == v for k, v in params.items())
            ],
            params,
        )

    def decide(self, key, actor, action, comment):
        if not actor.allows("reviewer"):
            raise ApiError(403, "FORBIDDEN", "无审批权限")
        with self.edit(key) as d:
            if actor.id == d["proposed_by"]["id"]:
                raise ApiError(403, "FORBIDDEN", "提案人不能自行审批")
            prior = next((a for a in d["approvals"] if a["actor"]["id"] == actor.id), None)
            if prior and prior["decision"] == action and prior["comment"] == comment:
                return dict(change_request=self.view(d, actor), decision_recorded=False)
            if prior or d["status"] != "pending":
                raise ApiError(409, "CHANGE_CONFLICT", "决定已记录或变更单已处理")
            if (
                action == "approve"
                and d["high_risk"]
                and any(vote["actor"]["role"] == actor.role for vote in d["approvals"])
            ):
                raise ApiError(409, "ROLE_CONFLICT", "高风险会签须不同账号且角色互异")
            d["approvals"].append(event(actor, action, comment))
            if action == "reject":
                d["status"] = "rejected"
            elif len(d["approvals"]) >= (2 if d["high_risk"] else 1):
                d["status"] = "approved"
            return dict(change_request=self.view(d, actor), decision_recorded=True)

    def execute(self, key, actor, action, reason):
        if not actor.allows("operator"):
            raise ApiError(403, "FORBIDDEN", "无操作权限")
        if action == "revoke":
            with self.edit(key) as d:
                if d["status"] != "applied":
                    raise ApiError(409, "CHANGE_CONFLICT", "只能撤销已生效的变更")
                if not self.rollback:
                    raise ApiError(503, "AGENT_UNAVAILABLE", "未接入回滚执行方")
                try:
                    ref = self.rollback(key, d["rollback_plan"])
                except Exception as exc:
                    raise ApiError(503, "ROLLBACK_UNCONFIRMED", "未确认回滚结果") from exc
                if not isinstance(ref, str) or not ref.strip():
                    raise ApiError(503, "ROLLBACK_UNCONFIRMED", "缺少回滚凭证")
                d["status"] = "revoked"
                d["history"].append({**event(actor, action, reason), "reference": ref})
                d["verification"] = None
        # 先提交撤销事实，复测派发失败也不重复回滚。每个状态绑定一次复测。
        with self.edit(key) as d:
            if d["status"] not in ("applied", "revoked"):
                raise ApiError(409, "CHANGE_CONFLICT", "须先生效或撤销")
            if not d["verification"]:
                try:
                    task = self.tasks.create(d["recipe"], "change:" + key + ":" + d["status"])
                except Exception as exc:
                    raise ApiError(503, "RETEST_PENDING", "复测尚未派发，请重试复测") from exc
                d["verification"] = dict(task_ids=[task["task_id"]], status="queued")
                d["history"].append({**event(actor, "retest", reason), "task_id": task["task_id"]})
        return self.get(key, actor)
