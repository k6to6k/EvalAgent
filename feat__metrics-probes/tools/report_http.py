"""报告中心 HTTP 路由，保留既有批次摘要查询。"""

import json
import re
import time
from pathlib import Path
from uuid import uuid4

from openkb_eval.report.center import TITLES, brief, read, reports
from openkb_eval.report.export import render


def mime(filename):
    return {".md": "text/markdown; charset=utf-8", ".pdf": "application/pdf"}.get(
        Path(filename).suffix,
        "application/x-ndjson; charset=utf-8",
    )


def export_status(h, state, jid, download, api_error):
    if state["owner"] != getattr(h, "actor_id", None):
        raise api_error(403, "FORBIDDEN", "仅导出发起人可访问")
    code = state["error"]
    if state["expires_at"] is not None and state["expires_at"] <= time.time():
        if download:
            raise api_error(410, "FILE_EXPIRED", "下载已过期，请重新导出")
        code = "FILE_EXPIRED"
    if code:
        return dict(
            job_id=jid,
            status="failed",
            progress=None,
            result=None,
            error=dict(code=code, message="请重新导出报告", request_id=jid, details=[]),
        )
    if state["expires_at"] is None:
        return dict(job_id=jid, status="running", progress=None, result=None, error=None)
    return None


def notification_status(provider, jid, api_error):
    try:
        result = provider(jid)
        if result is None:
            return None
        if result["job_id"] != jid or result["status"] not in (
            "queued",
            "running",
            "succeeded",
            "failed",
        ):
            raise ValueError
        if result["status"] == "failed" and not result.get("error", {}).get("message"):
            raise ValueError
        return {key: result.get(key) for key in ("job_id", "status", "progress", "result", "error")}
    except Exception:
        raise api_error(503, "CHANNEL_UNAVAILABLE", "通知状态不可用") from None


def current_review(h, doc, api_error):
    provider = getattr(h.server, "review_status", None)
    if doc["type"] == "R6" and provider:
        from openkb_eval.report.center import review_state

        try:
            latest = provider(doc["id"])
            if latest is not None:
                doc["status"] = review_state(latest)
                doc["review_summary"] = latest
        except Exception:
            raise api_error(503, "CHANNEL_UNAVAILABLE", "复审状态不可用") from None
    return doc


def route(h, path, params, api_error, paginate):
    listing = path in ("/reports/list", "/reports/overview", "/reports/list/export")
    hit = re.fullmatch(
        r"/reports/(R[1-6]-[\w-]+)/(detail|export|notify-oncall|submit-review)", path
    )
    if not listing and not hit:
        raise api_error(404, "NOT_FOUND", "报告接口不存在")
    if h.command == "OPTIONS":
        return 204, None
    method = "GET" if path.endswith(("/list", "/overview", "/detail")) else "POST"
    if h.command != method:
        raise api_error(405, "METHOD_NOT_ALLOWED", "方法错误")
    store = h.server.tasks.store
    if not store:
        raise api_error(409, "STORE_UNAVAILABLE", "未启用档案")
    if path == "/reports/overview":
        if set(params) - {"tested_system", "start_at", "end_at"}:
            raise ValueError("总览筛选错误")
        rows = reports(store, params)
        cards = []
        for kind in TITLES:
            selected = [d for d in rows if d["type"] == kind]
            cards.append(
                {
                    "type": kind,
                    "count": len(selected),
                    "latest_report": brief(current_review(h, selected[0], api_error))
                    if selected
                    else None,
                }
            )
        return 200, {"scope": params, "by_type": cards}
    if path == "/reports/list":
        if "type" not in params or set(params) - {"type", "tested_system", "cursor", "limit"}:
            raise ValueError("请选择报告类型和被测系统")
        page = paginate(reports(store, params), params)
        page["items"] = [brief(current_review(h, d, api_error)) for d in page["items"]]
        return 200, page
    if params and not (hit and hit[2] == "detail" and set(params) == {"evidence_id"}):
        raise ValueError("该报告操作不接受额外查询参数")
    if hit:
        doc = read(store, hit[1])
        if hit[2] in ("detail", "export"):
            doc = current_review(h, doc, api_error)
        if hit[2] == "detail":
            if params:
                from openkb_eval.report.redaction import redact_evidence

                eid = params["evidence_id"]
                if not getattr(h, "actor_id", None):
                    raise api_error(403, "FORBIDDEN", "证据查阅须通过受保护服务")
                if doc["type"] == "R6" or not any(ref.get("id") == eid for ref in doc["evidence"]):
                    raise api_error(404, "NOT_FOUND", "本报告没有该条证据")
                record = store.evidence(eid)
                if record is None:
                    raise api_error(404, "NOT_FOUND", "未找到原始证据记录")
                doc["selected_evidence"] = redact_evidence(record)
            return 200, doc
        if hit[2] in ("notify-oncall", "submit-review"):
            if doc["type"] != ("R5" if hit[2] == "notify-oncall" else "R6"):
                raise ValueError("报告类型不匹配")
            if h.headers.get("Content-Length", "0") != "0" or h.headers.get("Transfer-Encoding"):
                raise ValueError("操作不接收请求体")
            callback = getattr(h.server, "report_dispatch", None)
            if callback is None or (
                hit[2] == "notify-oncall" and not getattr(h.server, "notification_status", None)
            ):
                raise api_error(503, "CHANNEL_UNAVAILABLE", "未配置值班或复审渠道")
            try:
                receipt = callback(hit[2], doc["id"])
            except Exception:
                raise api_error(503, "CHANNEL_UNAVAILABLE", "未收到受理回执") from None
            if not isinstance(receipt, dict) or receipt.get("accepted") is not True:
                raise api_error(503, "CHANNEL_UNAVAILABLE", "渠道未受理")
            if hit[2] == "submit-review":
                return 202, {"report_id": doc["id"], "accepted": True}
            if (
                not isinstance(receipt.get("job_id"), str)
                or not re.fullmatch(r"[\w-]+", receipt["job_id"])
                or not isinstance(receipt.get("notification_id"), str)
                or not receipt["notification_id"].strip()
                or not getattr(h.server, "notification_status", None)
            ):
                raise api_error(503, "CHANNEL_UNAVAILABLE", "缺少可查询的通知作业")
            return 202, dict(
                report_id=doc["id"],
                status="accepted",
                notification_id=receipt["notification_id"],
                job_id=receipt["job_id"],
            )
        body = h.read_json()
        if set(body) != {"format"} or body["format"] not in ("pdf", "markdown"):
            raise ValueError("需要 format=markdown 或 pdf")
        name = doc["id"] + (".pdf" if body["format"] == "pdf" else ".md")
        if getattr(h.server, "async_exports", False):
            jid, fid = "job_" + uuid4().hex, "file_" + uuid4().hex
            store.begin_export(jid, h.actor_id)

            def export_snapshot():
                try:
                    store.save_export(jid, fid, name, render(doc, body["format"]))
                except Exception:
                    store.fail_export(jid)

            try:
                h.server.tasks.executor.submit(export_snapshot)
            except RuntimeError:
                store.fail_export(jid)
                raise api_error(503, "EXPORT_UNAVAILABLE", "导出服务不可用") from None
            return 202, dict(job_id=jid, status="queued", progress=0, result=None, error=None)
        content = render(doc, body["format"])
    else:
        body = h.read_json()
        if (
            body.get("type") != "R1"
            or set(body) - {"type", "tested_system"}
            or (
                "tested_system" in body
                and (
                    not isinstance(body["tested_system"], str) or not body["tested_system"].strip()
                )
            )
        ):
            raise ValueError("仅支持导出 R1 列表")
        name = "R1-list.jsonl"
        content = b"".join(
            (
                json.dumps(
                    {k: d[k] for k in ("id", "change_ref", "gate", "before_after", "generated_at")},
                    ensure_ascii=False,
                )
                + "\n"
            ).encode()
            for d in reports(store, body)
        )
    jid, fid = "job_" + uuid4().hex, "file_" + uuid4().hex
    if getattr(h.server, "async_exports", False):
        store.begin_export(jid, h.actor_id)
    store.save_export(jid, fid, name, content)
    return 202, dict(job_id=jid, status="succeeded", progress=100)
