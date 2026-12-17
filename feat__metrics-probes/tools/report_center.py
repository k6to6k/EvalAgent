"""独立报告任务。复用 --store 指向的评测归档，绝不重跑被测系统。"""

import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.report.agent_inputs import history, sync
from openkb_eval.report.center import ZONE, derive, generate, instant, on_batch, read, scope, window
from openkb_eval.report.export import render


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "action",
        choices=["R2", "R3", "R4", "R5", "R6", "due", "export", "import-agent", "agent-history"],
    )
    p.add_argument("--store", default="runs/management.sqlite3")
    p.add_argument("--shared", help="同步报告索引到已登记来源批次的 v1.3 共用库")
    p.add_argument("--batch-id", help="期内一个批次的编号，R5 取该批次")
    p.add_argument("--source", help="来源报告编号")
    p.add_argument("--input", type=Path, help="受信任的脱敏上下文 JSON")
    p.add_argument("--output", type=Path, help="新建 .md / .pdf 文件")
    p.add_argument("--at", help="定时任务检查时间，含时区")
    p.add_argument("--summary", action="store_true", help="通过配置的模型生成周期报告解读")
    a = p.parse_args()
    if a.summary and a.action not in ("R2", "R3", "R4"):
        p.error("--summary 只适用于 R2–R4")
    if not Path(a.store).is_file():
        p.error("请指定已有评测数据库")
    store = ResultStore(a.store, shared_db=a.shared)
    try:
        extra = json.loads(a.input.read_text(encoding="utf-8-sig")) if a.input else {}
        if not isinstance(extra, dict):
            p.error("输入必须是对象")
        if a.action in ("import-agent", "agent-history"):
            if a.output or a.at:
                p.error("材料操作不接收 --output 或 --at")
            if a.action == "agent-history":
                if not a.batch_id or a.input:
                    p.error("查询历史需 --batch-id，不接收 --input")
                print(json.dumps(history(store, a.batch_id), ensure_ascii=False))
            else:
                if not a.input:
                    p.error("请提供 --input")
                bid = extra.get("batch_id", a.batch_id)
                if not isinstance(bid, str) or not bid or (a.batch_id and bid != a.batch_id):
                    p.error("批次编号缺失或不匹配")
                run = store.load_run(bid)
                if not run:
                    p.error("批次不存在")
                result = sync(store, [run], {"batch_id": bid, **extra}, directory=False)
                print(json.dumps(dict(batch_id=bid, revision=result[bid]["revision"])))
            return
        if a.action == "due":
            if a.output or a.input:
                p.error("due 不接收单份文件或上下文")
            now = instant(a.at) if a.at else datetime.now(ZONE)
            runs = [r for r in store.runs() if r.get("finished_at")]
            # 延迟到达的智能体归因按来源批次补齐，旧快照仍可回查。
            ready = {
                bid
                for bid, item in sync(
                    store, [r for r in runs if instant(r["finished_at"]) <= now]
                ).items()
                if item["material"].get("root_causes")
            }
            for run in runs:
                if run["batch_id"] in ready and instant(run["finished_at"]) <= now:
                    updated = on_batch(store, run["batch_id"])
                    if updated:
                        print(updated["id"])
            for k in ("R2", "R3", "R4"):
                stop = window(now, k)[0]
                first = window(stop - timedelta(seconds=1), k)[0]
                anchors = {scope(r): r for r in runs if first <= instant(r["finished_at"]) < stop}
                for r in anchors.values():
                    print(generate(store, k, r["batch_id"])["id"])
            return
        if a.action == "export":
            if not a.source or not a.output:
                p.error("export 需要 --source 和 --output")
            doc = read(store, a.source)
        elif a.action == "R6":
            if not a.source or not isinstance(extra.get("confirmed"), list):
                p.error("R6 需要来源报告和 confirmed 分项列表")
            doc = derive(store, a.source, extra["confirmed"], extra.get("review"))
        else:
            if not a.batch_id:
                p.error("请提供 --batch-id")
            client = None
            if a.summary:
                from openkb_eval.judge.config import client_from_environment

                client = client_from_environment()
            doc = generate(store, a.action, a.batch_id, extra, summary_client=client)
        if a.output:
            if a.output.suffix not in (".pdf", ".md"):
                p.error("仅支持 .pdf 和 .md")
            raw = render(doc, "pdf" if a.output.suffix == ".pdf" else "markdown")
            with a.output.open("xb") as f:
                f.write(raw)
        print(json.dumps({"report_id": doc["id"], "status": doc["status"]}, ensure_ascii=False))
    except (ValueError, LookupError, TypeError, OSError, ImportError) as e:
        p.error(str(e))


if __name__ == "__main__":
    main()
