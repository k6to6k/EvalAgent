"""公共基线集门面：保留 `openkb_eval.datasets.benchmark` 这个稳定入口。

实现拆分在：
  * `datasets/validator.py` —— 加载与指纹校验
  * `metrics/retrieval.py` —— 检索指标（**直接调组员的指标引擎，不经驱动层**）
  * `engine/runner.py` —— 跑分主循环
  * `report/r1_ci.py` —— 报告

[本仓改动 2026-12-12] 检索公式以前取自 `metric_driver.legacy_retrieval`（我们自研
那一份）。按要求"指标口径以组员为准、仓里不留第二套公式"，改为直接调
`metrics.retrieval` 的纯函数，并去掉组员指标集里没有的 MRR。
"""
from ..engine.runner import evaluate
from ..metric_driver.stats_rules import bootstrap_ci
from ..metrics.retrieval import dedup_docs, hit_at_k, ndcg_at_k, recall_at_k
from ..report.r1_ci import render_markdown, write_report
from .validator import HASHED_FILES, Benchmark, BenchmarkError, Qrel, Query, load_benchmark

__all__ = [
    "HASHED_FILES", "Benchmark", "BenchmarkError", "Qrel", "Query", "load_benchmark",
    "evaluate", "dedup_docs", "hit_at_k", "ndcg_at_k", "recall_at_k", "bootstrap_ci",
    "render_markdown", "write_report",
]
