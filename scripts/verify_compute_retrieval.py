"""离线验证编排层：用已归档的逐题观测冒充 retrieve 回调，不依赖任何服务。

目的只有一个——确认"新编排层 + 切过来的引擎"算出的数，与旧 RUN 是不是同一个数。
检索深度按各卷的 K 截断，与当时评测口径一致。
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "eval/runs/RUN-20261210-0001.cases.jsonl"
QA = ROOT / "eval/datasets/HNU-GRAD-mini/qa.jsonl"
OLD = ROOT / "eval/runs/RUN-20261210-0001.json"

items = [json.loads(l) for l in QA.read_text(encoding="utf-8").splitlines() if l.strip()]
observed = {r["qid"]: r for r in
            (json.loads(l) for l in CASES.read_text(encoding="utf-8").splitlines() if l.strip())}


def retrieve(item: dict, k: int) -> list[dict]:
    """按归档的返回顺序造 chunk 视图。

    只给 doc_id / rank / score（递减占位）——recall 与 nDCG 只依赖**顺序**，
    分数尺度不影响这两项；真实分数要等接上服务才能拿到。
    """
    row = observed.get(str(item.get("qid") or ""), {})
    docs = list(row.get("docs") or [])
    return [{"doc_id": d, "chunk_id": None, "text": "",
             "score": 1.0 - i * 0.001, "rank": i + 1, "source_metadata": {}}
            for i, d in enumerate(docs[:k])]


from openkb_eval.metric_driver.orchestrator import compute  # noqa: E402  依赖上面的假回调

result = compute(items, retrieve=retrieve)

old = json.loads(OLD.read_text(encoding="utf-8"))
old_by = {m["mid"]: m for m in old["metrics"]}

print(f"{'编号':7s} {'新值':>8s} {'旧值':>8s} {'样本':>4s}  判定")
print("-" * 62)
mismatch = 0
for entry in result["metrics"]:
    mid = entry["mid"]
    if mid not in {"M1-01", "M1-02", "M1-03", "M1-04", "M1-05"}:
        continue
    old_value = old_by.get(mid, {}).get("value")
    new_value = entry["value"]
    same = (new_value is None and old_value is None) or (
        new_value is not None and old_value is not None
        and abs(new_value - old_value) < 5e-4)
    if not same:
        mismatch += 1
    print(f"{mid:7s} {str(new_value):>8s} {str(old_value):>8s} {entry['n']:>4d}  "
          f"{'✅' if same else '⚠️ 不同'}  {entry.get('na_reason') or ''}")

print()
print(f"逐题观测 {len(result['cases'])} 条，指标 {result['counts']['total']} 行，"
      f"有值 {result['counts']['computed']} 行")
print(f"差异项：{mismatch}")
