"""数据集生产管线的局部异常；错误信息不得携带语料原文。"""

from __future__ import annotations


class PipelineError(Exception):
    """管线可预期失败的基类。"""


class ConfigurationError(PipelineError):
    """配置缺失或不合法。"""


class BatchStateError(PipelineError):
    """批次状态冲突或状态文件损坏。"""


class CorpusIngestError(PipelineError):
    """语料输入、许可或溯源校验失败。"""


class QualityGateError(PipelineError):
    """语料或采样质量门未通过。"""


class ArtifactWriteError(PipelineError):
    """产物无法安全落盘。"""
