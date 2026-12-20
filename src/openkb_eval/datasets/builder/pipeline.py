"""出题管线 S1–S5（骨架）。

规划：S1 选源 → S2 切块与候选 → S3 生成题面 → S4 人审与去重 → S5 打指纹发布。
现有可用的部分是 `datasets/benchmark.py` 的 `make_public_bench` 脚本（S2–S5 的简化版）。

状态：0.1.0 未实现。
"""
from __future__ import annotations


def s1_select(sources: list[dict]) -> list[dict]:
    raise NotImplementedError("datasets.builder.s1_select 尚未实现，见 ROADMAP.md")


def s2_chunk(docs: list[dict], **options) -> list[dict]:
    raise NotImplementedError("datasets.builder.s2_chunk 尚未实现，见 ROADMAP.md")


def s3_generate(chunks: list[dict], **options) -> list[dict]:
    raise NotImplementedError("datasets.builder.s3_generate 尚未实现，见 ROADMAP.md")


def s4_review(cases: list[dict]) -> list[dict]:
    raise NotImplementedError("datasets.builder.s4_review 尚未实现，见 ROADMAP.md")


def s5_seal(dataset_dir: str) -> dict:
    raise NotImplementedError("datasets.builder.s5_seal 尚未实现，见 ROADMAP.md")
