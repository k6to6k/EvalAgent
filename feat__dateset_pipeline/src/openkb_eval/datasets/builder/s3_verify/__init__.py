"""S3 验证管线：S2 候选包 → NLI/反向双验 → 批次门槛 → S4 送审信封。

2026-12-13 由独立交付包并入主仓（原顶层 s3_pipeline/ 布局，统一需求 113450）：

- ``s3_produce`` 七阶段主管线入口（脚本直跑或 ``python -m`` 均可）；
- ``s4_gate`` S4 信封硬门禁；``s4_normalize`` S4 v2 摘要口径等价实现；
- ``adapters/s2_envelope`` S2 信封+侧车布局适配器；
- ``s3_backends/s3_budget/s3_evidence/s3_models/s3_premise_v3/s3_runtime``
  为随管线交付的运行时后端子集（原 vendor/openkb_eval.datasets.builder 子集，
  依赖 pydantic/httpx），仅管线进程内经 ``openkb_eval.datasets.builder.s3_verify``
  命名空间使用；
- 配置样例迁至仓库根 ``configs/s3_probe_v2.json``；
- 开发文档与交付溯源见 ``docs/s3-pipeline/``（SHA256SUMS.txt 为原始交付哈希存档）。
"""
