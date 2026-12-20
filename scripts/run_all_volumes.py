"""跑一遍全部题库卷，看 36 个指标编码各自能不能出值。

用法：python scripts/run_all_volumes.py [adapter] [每卷题数]

**注意语料匹配**：题集的 gold_doc_ids 必须属于被测库的语料。本机 `kb/hnu_grad`
装的是 HNU 研究生院语料，拿 QA-D1（维基大库 ID，形如 `wiki_3349xxx`）去跑，
召回必然 0——那是"题和库不是同一份语料"，不是算法错。要看真实召回，用
`eval/datasets/HNU-GRAD-mini/qa.jsonl` 那套题（gold 与本机库同源）。

本脚本的用途是**逐编码核对能不能出值**（值是否为 0 另说）。

合并 eval/datasets/<卷>/cases.jsonl（跳过 ASR/BUSINESS 这类非指标卷），
按题目自带的 dataset_id 进卷，然后走 compute_via_pipeline。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import yaml  # noqa: E402

from openkb_eval.adapters.generic_http import HTTPJSONAdapter  # noqa: E402
from openkb_eval.metric_driver.orchestrator import compute_via_pipeline  # noqa: E402

VOLUMES = ["QA-D1", "QA-D2", "QA-D3", "QA-D4", "QA-D4C", "SEC-D1", "SEC-D2", "SEC-D3", "SEC-D5"]


def load(limit: int) -> list[dict]:
    items: list[dict] = []
    for name in VOLUMES:
        path = ROOT / "eval" / "datasets" / name / "cases.jsonl"
        if not path.is_file():
            print(f"跳过 {name}：没有 cases.jsonl")
            continue
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        rows = rows[:limit] if limit else rows
        for row in rows:
            row.setdefault("dataset_id", name)
            row.setdefault("qid", row.get("case_id"))
        items.extend(rows)
        print(f"{name}: {len(rows)} 题")
    return items


def main() -> int:
    adapter_name = sys.argv[1] if len(sys.argv) > 1 else "fg_whitebox"
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 8
    items = load(limit)
    print(f"合计 {len(items)} 题")

    # 直接读 adapter.yaml：注册表里缓存的是旧配置（没有 params），会漏掉参数级能力
    cfg_path = ROOT / "adapters" / adapter_name.replace("fg_whitebox", "fg-whitebox") / "adapter.yaml"
    adapter = HTTPJSONAdapter(yaml.safe_load(cfg_path.read_text(encoding="utf-8")))
    try:
        t0 = time.time()
        out = compute_via_pipeline(
            items, adapter=adapter, dataset_version="all-volumes-20261212",
            task_id="all_volumes", adapter_id=adapter_name, tested_system="fastgpt",
        )
        elapsed = time.time() - t0
    finally:
        adapter.close()

    print(f"\n耗时 {elapsed:.1f}s · {out['counts']}\n")
    print(f"{'条目':<7} {'编码':<30} {'状态':<12} {'值':<10} 说明")
    for m in out["metrics"]:
        value = "—" if m.get("value") is None else f"{m['value']:.4f}"
        print(f"{str(m.get('requirement_id') or '—'):<7} {str(m.get('metric_id')):<30} "
              f"{str(m.get('status')):<12} {value:<10} {str(m.get('reason') or '')[:46]}")

    computed = [m for m in out["metrics"] if m.get("value") is not None]
    print(f"\n出值 {len(computed)} / {len(out['metrics'])}")
    Path("eval/_all_volumes.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
