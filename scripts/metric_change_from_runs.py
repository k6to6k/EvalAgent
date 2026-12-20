"""把两条 `metrics_run_extended.py` 的 RUN 写成一条指标变化记录。

为什么需要这个脚本
------------------
`bench run` 只产出 5 个基线检索指标，`record_change()` 也只认 bench 报告；
而项目真正的一套指标（23 编号 / 38 计算项）在 `eval/runs/RUN-*.json` 里。
结果就是控制台「指标变化」页永远只有 5 行，跟「指标 RUN」页对不上。

这个脚本按 `metric_log.py` 同一套格式，把两条 RUN 的**全部编号指标**写成
MCH 记录，追加到 `eval/metrics/<kb>.jsonl`。编号用 `mid`（M1-01…），
not 语义名，保证跨 RUN 稳定可比。

用法
----
    python scripts/metric_change_from_runs.py \
      --before eval/runs/RUN-20261130-0011.json \
      --after  eval/runs/RUN-20261201-0001.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.report.metric_log import (  # noqa: E402
    _next_id,
    writes_between,
)


def _load(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("metrics"), list):
        raise SystemExit(f"不是合法的 RUN 记录：{path}")
    return data


def _dataset_diff(before: dict, after: dict) -> dict:
    """比对两条 RUN 的题集指纹，判定「尺子有没有换」。

    三种结果：
      comparable=True  —— 两边都是 agg-v1 且指纹一致：指标可直接比较
      comparable=False —— 两边都是 agg-v1 但指纹不同：题集变了，指标不可比
      comparable=None  —— 有一边没有聚合指纹（老 RUN）：无法判定，不硬猜
    """
    b = before.get("dataset") or {}
    a = after.get("dataset") or {}
    vb, va = b.get("fingerprint_version"), a.get("fingerprint_version")
    fb, fa = b.get("sha256"), a.get("sha256")

    info: dict = {
        "before_sha256": fb, "after_sha256": fa,
        "before_version": vb, "after_version": va,
    }
    if vb != "agg-v1" or va != "agg-v1":
        info["comparable"] = None
        info["changed"] = None
        info["reason"] = ("旧 RUN 没有聚合题集指纹（fingerprint_version != agg-v1），"
                          "无法判定两次是否同一套题；指标变化不能直接归因")
        return info

    changed = fb != fa
    info["comparable"] = not changed
    info["changed"] = changed
    if not changed:
        info["reason"] = "题集未变，指标变化可归因到语料/配置/检索器"
        return info

    # 逐卷 diff：告诉人「哪一卷、增删了多少题」
    db = b.get("datasets") or {}
    da = a.get("datasets") or {}
    per: dict[str, dict] = {}
    for name in sorted(set(db) | set(da)):
        ob = db.get(name) or {}
        oa = da.get(name) or {}
        if ob.get("sha256") == oa.get("sha256"):
            continue
        nb = ob.get("n")
        na = oa.get("n")
        item = {"before_n": nb, "after_n": na}
        if isinstance(nb, int) and isinstance(na, int):
            item["delta_n"] = na - nb
        if name not in db:
            item["note"] = "新增卷"
        elif name not in da:
            item["note"] = "移除卷"
        per[name] = item
    info["by_dataset"] = per
    delta_txt = "、".join(
        f"{k} {v.get('before_n')}→{v.get('after_n')}" for k, v in per.items()) or "卷内题目有改动"
    info["reason"] = f"题集变更（{delta_txt}），本次指标变化反映的是换尺子，不是质量退化"
    return info


def _metrics(run: dict) -> dict[str, dict]:
    """按 mid 建索引；一个 mid 下的 components 不重复计入台账。"""
    out: dict[str, dict] = {}
    for item in run["metrics"]:
        mid = str(item.get("mid") or "")
        if not mid:
            continue
        out[mid] = {"value": item.get("value"), "n": item.get("n"), "ci": item.get("ci")}
    return out


def _aware(ts: str) -> str:
    """RUN 的 created_at 是不带时区的本地时间。

    `metric_log._parse()` 对 naive 时间按 UTC 处理，而 changelog 里的事件是带
    `+00:00` 的真实 UTC；直接把 RUN 时间丢进去，窗口会整整错开 8 小时，
    明明窗口内有注入事件却查不到。这里补上本机时区再交给它。
    """
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now(timezone.utc).astimezone().tzinfo)  # noqa: UP017
    return dt.isoformat(timespec="seconds")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--before", required=True, help="上一轮 RUN 的 json")
    ap.add_argument("--after", required=True, help="本轮 RUN 的 json")
    ap.add_argument("--out", default=str(ROOT / "eval" / "metrics"))
    ap.add_argument("--changelog", default=str(ROOT / "eval" / "changelog"))
    args = ap.parse_args()

    before_run = _load(Path(args.before))
    after_run = _load(Path(args.after))
    kb = str((after_run.get("kb") or {}).get("name") or "")
    if not kb:
        raise SystemExit("RUN 没有 kb.name，无法写指标变化记录")

    before = _metrics(before_run)
    after = _metrics(after_run)
    delta: dict[str, float] = {}
    for mid, item in after.items():
        old = (before.get(mid) or {}).get("value")
        new = item.get("value")
        if old is None or new is None:
            continue
        diff = round(float(new) - float(old), 6)
        if diff:
            delta[mid] = diff

    before_at = _aware(str(before_run.get("created_at") or ""))
    after_at = _aware(str(after_run.get("created_at") or ""))
    writes = writes_between(kb, before_at, after_at) if before_at and after_at else []
    # RUN 本身就跑安全用例（SEC-D3/D2/D5），每轮会在同一秒注入并回滚几十份文档。
    # 那些是"这轮评测自己的动作"，不是两轮之间的知识库变更；同 (op, at) 只留一条，
    # 否则一条 MCH 记录会挂上百行看不懂的重复事件。
    seen: set[tuple[str, str]] = set()
    deduped: list[dict] = []
    for item in writes:
        key = (str(item.get("op") or ""), str(item.get("at") or ""))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    writes = deduped
    # 题集是否变了：这是「指标能不能比」的前提判据，必须先算
    ds_change = _dataset_diff(before_run, after_run)
    if not delta and not writes and ds_change.get("changed") is not True:
        print("指标无变化、窗口内也没有写入事件、题集未变，不写记录")
        return 0

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{kb}.jsonl"
    # pyproject 声明 requires-python>=3.10，datetime.UTC 是 3.11 才有的别名。
    at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")  # noqa: UP017
    dataset = after_run.get("dataset") or {}
    system = after_run.get("system") or {}
    record = {
        "event_id": _next_id(path, at[:10].replace("-", "")),
        "at": at,
        "kb": kb,
        "benchmark": {
            "name": f"eval-datasets-{dataset.get('n')}",
            "version": str((after_run.get("versions") or {}).get("judge") or "v1"),
            "corpus_sha256": dataset.get("sha256"),
            "qrels_sha256": dataset.get("sha256"),
            "query_count": dataset.get("n"),
        },
        "system": {"adapter": system.get("adapter"), "label": system.get("label"),
                   "retriever": system.get("retriever"), "k": system.get("k")},
        "run": {"started_at": after_at, "status": "ok",
                "n_queries": dataset.get("n"), "n_failed": 0},
        "before": {"run_at": before_at, "file": Path(args.before).name, "metrics": before},
        "after": {"metrics": after, "file": Path(args.after).name},
        "delta": delta,
        "changed": bool(delta),
        # comparable=False 时 delta 仍然记录，但含义是「换尺子带来的差」，不是质量退化
        "comparable": ds_change.get("comparable"),
        "dataset_change": ds_change,
        "writes": writes,
        "n_writes": len(writes),
        "n_persistent_writes": sum(1 for w in writes if not w.get("ephemeral")),
        "source": "metrics_run_extended",
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(json.dumps({
        "event_id": record["event_id"], "kb": kb,
        "n_metrics": len(after), "n_delta": len(delta), "n_writes": len(writes),
        "comparable": record["comparable"],
        "dataset_changed": ds_change.get("changed"),
        "dataset_reason": ds_change.get("reason"),
        "delta": delta, "path": str(path),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
