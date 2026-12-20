"""评测助手接口（Web 管理端 `POST /assistant/copilot/chat`）的确定性投影。

依据：《OpenKB-Eval_Web管理端接口设计说明书.md》§12.1、§4.10、§15.3。

边界：
- 职责为问数据（指标口径）、查编号（数据集/运行/事件/报告/变更单等）与发指令；
- 发指令属于写操作，一律返回 ``needs_confirmation=true`` + ``pending_action``，
  不调用业务写接口、不替用户按下提交；
- 不接记忆层、不调用模型；只读当前管理端 SQLite 中已有事实，查不到即如实说明。
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from openkb_eval.evolve.management.common import ApiError, require_object
from openkb_eval.evolve.metric_ids import KNOWN_METRICS, to_code

_ID_DATASET = re.compile(r"(?<![A-Za-z0-9_-])(?:QA|SEC)-D\d+[A-Za-z]?(?![A-Za-z0-9_-])", re.IGNORECASE)
_ID_RUN = re.compile(r"(?<![A-Za-z0-9_-])(?:RUN|ROLLBACK)-[A-Za-z0-9_-]+")
_ID_EVENT = re.compile(r"(?<![A-Za-z0-9_-])(?:EVT|INC)-[A-Za-z0-9_-]+")
_ID_CHANGE = re.compile(r"(?<![A-Za-z0-9_:-])(?:CHG-[A-Za-z0-9_-]+|proposal:[0-9a-f]{64})(?![A-Za-z0-9_-])")
_ID_REPORT = re.compile(r"(?<![A-Za-z0-9_-])R[1-6]-[A-Za-z0-9_.-]*[A-Za-z0-9_-]")
_ID_LOOP = re.compile(r"#\s*([0-9]+)|(?<![A-Za-z0-9_-])LOOP-[A-Za-z0-9_-]+")
_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9_:-][A-Za-z0-9_:.@-]{0,159}")

_WRITE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("rollback", ("回滚", "撤销变更", "执行回滚")),
    ("reject_change", ("驳回", "拒绝变更", "拒绝审批")),
    ("approve_change", ("批准", "审批通过", "同意变更")),
    ("ack_event", ("关闭事件", "关单", "确认关闭", "关闭 EVT", "关闭事件 ")),
    ("pause_run", ("暂停评测", "暂停任务", "暂停运行", "暂停")),
    ("resume_run", ("恢复评测", "恢复任务", "恢复运行", "恢复")),
    ("delete_run", ("删除评测", "删除任务", "删除批次", "删除")),
    ("export_cases", ("导出失败用例", "导出用例", "导出")),
    ("start_run", ("启动评测", "新增评测", "发起评测", "开始评测", "跑评测")),
)

_PAGE_LINKS: dict[str, list[dict[str, str]]] = {
    "metric_detail": [{"label": "指标详情", "path": "/metrics"}],
    "report_center": [{"label": "报告中心", "path": "/reports"}],
    "report": [{"label": "报告中心", "path": "/reports"}],
    "water_level": [{"label": "水位看板", "path": "/metrics/water-level"}, {"label": "报告中心", "path": "/reports"}],
    "runs": [{"label": "评测运行", "path": "/runs"}],
    "run": [{"label": "评测运行", "path": "/runs"}],
    "evolution": [{"label": "进化中心", "path": "/evolution"}],
    "change_requests": [{"label": "变更单", "path": "/change-requests"}],
}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


class Assistant:
    """确定性的评测助手：只读事实 + 写指令二次确认。"""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    # -- 入口 -------------------------------------------------------------

    def chat(self, payload: Any, *, prefix: str = "/api/v1", can_write: bool = False) -> dict[str, Any]:
        body = require_object(payload)
        message = body.get("message")
        if not isinstance(message, str) or not message.strip():
            raise ApiError(1002, "message 不能为空")
        message = message.strip()
        if len(message) > 2000:
            raise ApiError(1002, "message 不得超过 2000 字")
        page_context = body.get("page_context")
        if not isinstance(page_context, dict):
            raise ApiError(1002, "page_context 必填且必须是对象")
        page = _text(page_context.get("page"))
        if not page:
            raise ApiError(1002, "page_context.page 不能为空")

        for key in ("metric_code", "run_id", "dataset_id", "event_id", "report_id", "chg_id", "adapter_id", "loop_id"):
            if key in page_context:
                raw = page_context[key]
                if key == "loop_id" and isinstance(raw, str):
                    raw = raw.removeprefix("#")
                if not isinstance(raw, str) or not _SAFE_SEGMENT.fullmatch(raw):
                    raise ApiError(1002, f"page_context.{key} 不是有效的业务编号")
        links = self._links(page, page_context)

        write = self._detect_write(message, page_context, links, prefix=prefix, can_write=can_write)
        if write is not None:
            return write

        metric_code = self._metric_code(message, page_context)
        if metric_code is not None and self._asks_metric(message):
            reply, links = self._answer_metric(metric_code, links)
            return self._result(reply, "metric_definition", links=links)

        if metric_code is not None and any(
            word in message for word in ("分数", "指标值", "结果", "失败数", "水位", "置信区间")
        ):
            run_id = self._match(_ID_RUN, message) or _text(page_context.get("run_id"))
            reply = self._answer_metric_result(metric_code, run_id)
            return self._result(reply, "metric_result", links=links)

        identifiers = self._identifiers(message, page_context)
        if identifiers:
            reply, links = self._answer_identifier(identifiers, links)
            return self._result(reply, "lookup", links=links)

        if metric_code is not None:
            reply, links = self._answer_metric(metric_code, links)
            return self._result(reply, "metric_definition", links=links)

        return self._result(
            "暂未匹配到可查询的数据或编号，请补充指标编码、批次号或数据集编号，例如 QA-D2。",
            "unknown",
            links=links,
        )

    # -- 写指令（必须二次确认） -------------------------------------------

    def _detect_write(
        self, message: str, page_context: dict[str, Any], links: list[dict[str, str]],
        *, prefix: str, can_write: bool,
    ) -> dict[str, Any] | None:
        if any(word in message for word in ("不要", "别", "取消操作", "不执行", "是否", "吗", "？", "?")):
            return None
        intents = [kind for kind, words in _WRITE_KEYWORDS if any(word in message for word in words)]
        if not intents:
            return None
        if len(intents) != 1:
            return self._result("请每次只指定一个操作。", "clarify", links=links)
        if not can_write:
            raise ApiError(1004, "当前角色只读，不能发起写操作")
        action_type = intents[0]
        required_fields: list[str] = []

        params: dict[str, Any] = {}
        endpoint = ""
        label = ""
        if action_type == "rollback":
            loop_id = self._loop_ref(message, page_context)
            if not loop_id:
                return self._result(
                    "回滚需要指定进化循环编号（例如 #1 或 LOOP-1）。",
                    "rollback", links=links, needs_confirmation=False,
                )
            params = {"loop_id": loop_id}
            endpoint = f"{prefix}/evolution/loops/{loop_id}/rollback"
            label = "回滚"
        elif action_type in ("approve_change", "reject_change"):
            chg_id = self._match(_ID_CHANGE, message) or _text(page_context.get("chg_id"))
            if not chg_id:
                return self._result(
                    "审批变更单需要指定变更单编号（例如 CHG-20260928-017）。",
                    action_type, links=links, needs_confirmation=False,
                )
            params = {"chg_id": chg_id}
            if action_type == "reject_change":
                required_fields = ["reason"]
            endpoint = f"{prefix}/change-requests/{chg_id}/{'approve' if action_type == 'approve_change' else 'reject'}"
            label = "批准变更单" if action_type == "approve_change" else "驳回变更单"
        elif action_type == "ack_event":
            event_id = self._match(_ID_EVENT, message) or _text(page_context.get("event_id"))
            if not event_id:
                return self._result(
                    "关闭事件需要指定事件编号（例如 EVT-20260929-012）。",
                    "ack_event", links=links, needs_confirmation=False,
                )
            params = {"event_id": event_id, "action": "close"}
            endpoint = f"{prefix}/events/{event_id}/ack"
            label = "关闭事件"
        elif action_type in ("pause_run", "resume_run", "delete_run"):
            run_id = self._match(_ID_RUN, message) or _text(page_context.get("run_id"))
            if not run_id:
                return self._result(
                    "该操作需要指定评测批次号（例如 RUN-20260929-0142）。",
                    action_type, links=links, needs_confirmation=False,
                )
            params = {"run_id": run_id}
            verb = "pause" if action_type == "pause_run" else "resume" if action_type == "resume_run" else ""
            endpoint = f"{prefix}/runs/{run_id}" if action_type == "delete_run" else f"{prefix}/runs/{run_id}/{verb}"
            label = {"pause_run": "暂停批次", "resume_run": "恢复批次", "delete_run": "删除批次"}[action_type]
        elif action_type == "export_cases":
            metric_code = self._metric_code(message, page_context)
            if not metric_code:
                return self._result(
                    "导出失败用例需要指标编码或从指标详情页发起。",
                    "export_cases", links=links, needs_confirmation=False,
                )
            params = {"metric_code": metric_code}
            run_id = self._match(_ID_RUN, message) or _text(page_context.get("run_id"))
            if not run_id:
                return self._result("导出失败用例需要评测批次号。", action_type, links=links)
            params.update(run_id=run_id, result="fail", format="xlsx")
            endpoint = f"{prefix}/metrics/{metric_code}/export"
            label = "导出失败用例"
        elif action_type == "start_run":
            params = {
                key: page_context.get(key)
                for key in ("adapter_id", "dataset_ids", "level", "report_format")
                if page_context.get(key) is not None
            }
            if "dataset_ids" in params:
                datasets = params["dataset_ids"]
                if not isinstance(datasets, list) or not 1 <= len(datasets) <= 200 or any(
                    not isinstance(item, str) or not _SAFE_SEGMENT.fullmatch(item) for item in datasets
                ):
                    raise ApiError(1002, "dataset_ids 必须是非空的有效编号数组")
            if "level" in params and params["level"] not in ("T0", "T1", "T2", "T3"):
                raise ApiError(1002, "level 不是有效评测级别")
            if "report_format" in params and params["report_format"] not in ("markdown", "pdf"):
                raise ApiError(1002, "report_format 不是有效格式")
            required_fields = [key for key in ("adapter_id", "dataset_ids", "level") if key not in params]
            endpoint = f"{prefix}/runs"
            label = "启动评测"

        return self._result(
            f"这是写操作（{label}），需要人工确认后由前端调用业务接口提交；助手不会代为提交。",
            action_type,
            links=links,
            needs_confirmation=True,
            pending_action={
                "type": action_type, "label": label, "method": self._method(action_type),
                "endpoint": endpoint, "params": params, "required_fields": required_fields,
            },
        )

    @staticmethod
    def _method(action_type: str) -> str:
        if action_type == "delete_run":
            return "DELETE"
        return "POST"

    # -- 查询：编号 -------------------------------------------------------

    def _identifiers(self, message: str, page_context: dict[str, Any]) -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        for kind, pattern in (
            ("run", _ID_RUN),
            ("report", _ID_REPORT),
            ("event", _ID_EVENT),
            ("change", _ID_CHANGE),
            ("dataset", _ID_DATASET),
        ):
            match = self._match(pattern, message)
            if match:
                found.append((kind, match))
        if found:
            return found
        for key in ("run_id", "report_id", "event_id", "chg_id", "dataset_id"):
            value = _text(page_context.get(key))
            if not value:
                continue
            kind = {"run_id": "run", "report_id": "report", "event_id": "event",
                    "chg_id": "change", "dataset_id": "dataset"}.get(key)
            if kind is not None and not any(item[0] == kind for item in found):
                found.append((kind, value))
        return found

    def _answer_identifier(
        self, identifiers: list[tuple[str, str]], links: list[dict[str, str]],
    ) -> tuple[str, list[dict[str, str]]]:
        replies: list[str] = []
        for kind, value in identifiers:
            if kind == "dataset":
                row = self.db.execute(
                    "SELECT * FROM dataset WHERE dataset_code = ? AND is_current = 1 LIMIT 1",
                    (value.upper(),),
                ).fetchone()
                if row is None:
                    replies.append(f"未找到数据集 {value}。")
                else:
                    replies.append(
                        f"数据集 {row['dataset_code']} 当前版本 {row['version']}（{row['name']}，"
                        f"轨 {row['track']}，共 {row['total_cases']} 题，已标注 {row['annotated_cases']}）。"
                    )
            elif kind == "run":
                row = self.db.execute(
                    "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
                    "WHERE r.run_code = ? AND m.deleted_at IS NULL", (value,),
                ).fetchone()
                if row is None:
                    replies.append(f"未找到评测批次 {value}。")
                else:
                    replies.append(
                        f"批次 {row['run_code']}：状态 {row['status']}，级别 {row['level']}，"
                        f"适配器 {row['adapter_name_snapshot']}，指标 {row['metric_done']}/{row['metric_total']}。"
                    )
            elif kind == "report":
                row = self.db.execute(
                    "SELECT * FROM report WHERE report_code = ?", (value,),
                ).fetchone()
                if row is None:
                    replies.append(f"未找到报告 {value}。")
                else:
                    replies.append(
                        f"报告 {row['report_code']}（{row['report_type']}）：{row['title']}，"
                        f"状态 {row['status']}，结论 {row['verdict'] or '无'}，摘要：{row['summary'] or '无'}。"
                    )
            elif kind == "event":
                row = self.db.execute(
                    "SELECT * FROM event WHERE event_code = ?", (value,),
                ).fetchone()
                if row is None:
                    replies.append(f"未找到异常事件 {value}。")
                else:
                    replies.append(
                        f"事件 {row['event_code']}：指标 {row['metric_code']} 值 {row['metric_value']}，"
                        f"{row['breach_desc']}，状态 {row['status']}。"
                    )
            elif kind == "change":
                row = self.db.execute(
                    "SELECT * FROM change_request WHERE chg_code = ?", (value,),
                ).fetchone()
                if row is None:
                    replies.append(f"未找到变更单 {value}。")
                else:
                    replies.append(
                        f"变更单 {row['chg_code']}：{row['title']}，风险 {row['risk_level']}，"
                        f"状态 {row['status']}，会签 {row['current_approvals']}/{row['required_approvals']}。"
                    )
        if not replies:
            return "未找到对应记录。", links
        return "；".join(replies), links

    # -- 查询：指标口径 ---------------------------------------------------

    def _asks_metric(self, message: str) -> bool:
        return any(word in message for word in (
            "怎么算", "口径", "公式", "定义", "什么指标", "由什么计算", "判分",
            "样本要求", "触发级别", "依赖",
        ))

    def _metric_code(self, message: str, page_context: dict[str, Any]) -> str | None:
        lowered = message.lower()
        for alias in sorted(KNOWN_METRICS, key=len, reverse=True):
            entry = KNOWN_METRICS[alias]
            if alias.lower() in lowered or entry.web_id.lower() in lowered:
                return alias
        for code, row in self.db.execute(
            "SELECT metric_code, name FROM metric_definition"
        ):
            if str(code) in message or (row and str(row) in message):
                return str(code)
        context_metric = _text(page_context.get("metric_code"))
        return to_code(context_metric) if context_metric else None

    def _answer_metric(
        self, metric_code: str, links: list[dict[str, str]],
    ) -> tuple[str, list[dict[str, str]]]:
        row = self.db.execute(
            "SELECT * FROM metric_definition WHERE metric_code = ?", (metric_code,),
        ).fetchone()
        if row is None:
            return f"未找到指标 {metric_code} 的注册定义。", links
        return (
            f"指标 {row['metric_code']}（{row['name']}）：{row['layer']} 层 / {row['dimension']} 维，"
            f"公式：{row['formula']}（来源：{row['formula_source']}），"
            f"依赖探针：{row['depends_probes']}，判分方式：{row['backend_type']}，"
            f"适用触发级别：{row['trigger_levels']}，最小样本：{row['min_sample_size']}。"
        ), links

    def _answer_metric_result(self, metric_code: str, run_id: str) -> str:
        if not run_id:
            return "查询指标结果需要评测批次号，或从带有批次的指标详情页发起。"
        row = self.db.execute(
            "SELECT m.value, m.value_unit, m.sample_size, m.failed_count, m.status_light, "
            "m.ci_lower, m.ci_upper, m.na_reason FROM run_metric m "
            "JOIN run r ON r.id = m.run_id JOIN management_run_meta v ON v.run_id = r.id "
            "WHERE r.run_code = ? AND v.deleted_at IS NULL AND m.metric_code = ?",
            (run_id, metric_code),
        ).fetchone()
        if row is None:
            return "未找到该批次的指标结果。"
        if row["value"] is None or row["status_light"] == "na":
            return f"该指标暂无可用结果。{row['na_reason'] or ''}"
        reply = (f"{run_id} 的 {metric_code}：{row['value']}（{row['value_unit']}），"
                 f"样本 {row['sample_size']}，失败 {row['failed_count']}。")
        if row["ci_lower"] is not None and row["ci_upper"] is not None:
            reply += f"置信区间 [{row['ci_lower']}, {row['ci_upper']}]。"
        return reply

    # -- 工具 -------------------------------------------------------------

    @staticmethod
    def _match(pattern: re.Pattern[str], text: str) -> str | None:
        match = pattern.search(text)
        if not match:
            return None
        return match.group(0)

    def _loop_ref(self, message: str, page_context: dict[str, Any]) -> str | None:
        match = _ID_LOOP.search(message)
        if match:
            return match.group(1) or match.group(0)
        return _text(page_context.get("loop_id")).removeprefix("#") or None

    @staticmethod
    def _links(page: str, page_context: dict[str, Any]) -> list[dict[str, str]]:
        links = list(_PAGE_LINKS.get(page, []))
        if not links:
            links = [{"label": "报告中心", "path": "/reports"}]
        metric_code = _text(page_context.get("metric_code"))
        if metric_code and all(item["path"] != "/metrics" for item in links):
            links.append({"label": "指标详情", "path": "/metrics"})
        return links

    @staticmethod
    def _result(
        reply: str,
        intent: str,
        *,
        links: list[dict[str, str]] | None = None,
        needs_confirmation: bool = False,
        pending_action: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "reply": reply,
            "intent": intent,
            "action": None,
            "links": links or [],
            "needs_confirmation": needs_confirmation,
        }
        if pending_action is not None:
            data["pending_action"] = pending_action
        return data


__all__ = ["Assistant"]
