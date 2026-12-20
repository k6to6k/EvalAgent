"""受信任后台工具。只在空路径初始化，不自动升级或清理现有库。"""

import argparse
import json
from pathlib import Path

from openkb_eval.db.shared import (
    connection,
    initialize,
    instant,
    publish_report,
    publish_run,
    read_logs,
    register,
    timeline,
)
from openkb_eval.engine.changelog import changes
from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.resources import ResourceCatalog


def main():
    p = argparse.ArgumentParser(description=__doc__)
    cmd = p.add_subparsers(required=True, dest="action")
    for name in ("init", "register", "sync-run", "sync-report", "logs", "changelog", "timeline"):
        s = cmd.add_parser(name)
        if name == "changelog":
            for k in ("manifest", "system", "adapter", "since", "until"):
                s.add_argument("--" + k, required=True)
            continue
        s.add_argument("--shared", required=True)
        if name == "timeline":
            s.add_argument("--loop-code", required=True)
        if name.startswith("sync-"):
            s.add_argument("--store", required=True)
        if name in ("sync-run", "logs"):
            s.add_argument("--batch-id", required=True)
        if name == "sync-report":
            s.add_argument("--report-id", required=True)
        if name == "logs":
            s.add_argument("--after", type=int, default=0)
    a = p.parse_args()
    if a.action == "init":
        initialize(a.shared)
    elif a.action == "register":
        with connection(a.shared) as db:
            register(db)
    elif a.action == "timeline":
        print(json.dumps(timeline(a.shared, a.loop_code), ensure_ascii=False))
    elif a.action == "logs":
        print(json.dumps(read_logs(a.shared, a.batch_id, a.after), ensure_ascii=False))
    elif a.action == "changelog":
        print(
            json.dumps(
                changes(
                    ResourceCatalog.from_manifest(a.manifest),
                    a.system,
                    a.adapter,
                    instant(a.since),
                    instant(a.until),
                ),
                ensure_ascii=False,
            )
        )
    else:
        if not Path(a.store).is_file() or Path(a.store).resolve() == Path(a.shared).resolve():
            p.error("请指定独立且已存在的本地档案库")
        store = ResultStore(a.store)
        if a.action == "sync-run":
            print(publish_run(a.shared, store, a.batch_id))
        else:
            print(publish_report(a.shared, store, a.report_id))


if __name__ == "__main__":
    main()
