"""复测状态摘要：管理端 API 与 R5 归因材料共用的同一份提取逻辑。

按当前复测周期关联 REQUEST → TASK → OBSERVATION → VERDICT，避免多周期混用，
也避免把一个周期的 task_id / rollback_ref 与另一个周期的结论拼接。
"""
from __future__ import annotations

from openkb_eval.evolve.proposal_store import ProposalRecord


def verification_summary(record: ProposalRecord) -> dict[str, object] | None:
    """按当前复测周期提取摘要；无复测事件时返回 None。"""
    events = [
        event for event in record.history
        if event.event_type == "VERIFICATION" and event.detail is not None
    ]
    if not events:
        return None

    # 当前周期：最后一个 REQUEST 的 cycle_id；无 REQUEST 时取最后一个事件
    requests = [event for event in events if event.detail.get("phase") == "REQUEST"]
    current_cycle = (
        requests[-1].detail.get("cycle_id") if requests else events[-1].detail.get("cycle_id")
    )
    in_cycle = [event for event in events if event.detail.get("cycle_id") == current_cycle]

    def find(phase: str):
        return next(
            (event for event in reversed(in_cycle) if event.detail.get("phase") == phase), None
        )

    plan_ev = find("PLAN")
    request_ev = find("REQUEST")
    task_ev = find("TASK")
    observation_ev = find("OBSERVATION")
    verdict_ev = find("VERDICT")

    # 真实任务号：TASK 事件的 task_id；无 TASK 时回退 OBSERVATION.batch.task_id
    #（不拿 request_id 冒充）
    task_id: str | None = None
    if task_ev is not None:
        task_id = task_ev.detail.get("task_id")
    elif observation_ev is not None and isinstance(observation_ev.detail.get("batch"), dict):
        task_id = observation_ev.detail["batch"].get("task_id")

    summary: dict[str, object] = {
        "request_id": request_ev.detail.get("request_id") if request_ev else None,
        "task_id": task_id,
        "rollback_ref": request_ev.detail.get("rollback_ref") if request_ev else None,
        "cycle_id": current_cycle,
    }

    if verdict_ev is not None:
        summary["phase"] = "VERDICT"
        summary["verdict"] = verdict_ev.resulting_status
        summary["reason"] = verdict_ev.detail.get("reason")
    elif observation_ev is not None:
        summary["phase"] = "OBSERVATION"
        summary["issues"] = observation_ev.detail.get("issues")
    elif task_ev is not None:
        summary["phase"] = "TASK"
    elif request_ev is not None:
        summary["phase"] = "REQUEST"
    elif plan_ev is not None:
        summary["phase"] = "PLAN"
    else:
        summary["phase"] = "REQUEST"

    return summary
