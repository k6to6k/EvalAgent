"""Metric 协议:compute(cases, probe_results) -> MetricResult。

确定性约束:同一输入连跑两遍结果逐位相等(CI 断言)。
"""
