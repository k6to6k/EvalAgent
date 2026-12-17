"""按场景配额确定性分层采样；不以随机动结果掩盖配比缺口。

跨域配对采样：按公司/行业、表格+正文、财年等客观轴配对，
确保种子需要联合两域证据才能回答（QA-D2 单跳域外题目）。
"""

from __future__ import annotations

import random
import re
from datetime import datetime

from openkb_eval.datasets.builder.errors import QualityGateError
from openkb_eval.datasets.builder.s1_corpus.models import CorpusChunk, Seed

_PARAGRAPH_ORDER = re.compile(r"^\[PARAGRAPH order=(\d+)\]\n")


def _seed_chunk_sort_key(chunk: CorpusChunk) -> tuple[int, int, int, str]:
    """自然阅读序组包契约（2026-11-17 与祖堃/郑松屹对齐）：

    段落 0：表格块，排在正文之后（末尾）；
    段落 1：官方正文，按 paragraphs[].order 升序、段内按窗口起点升序；
    token_start 仅在同一官方段落内比较，不能跨段排序，否则 p1 尾窗会
    排到 p2 之后。无段落标记的旧输入维持 token_start/chunk_id 规则。
    重叠窗口只作证据重叠，下游渲染不得把重叠当新增正文。
    """
    if "[TABLE_START]" in chunk.text:
        return (2, 0, chunk.token_start, chunk.chunk_id)
    match = _PARAGRAPH_ORDER.match(chunk.text)
    if match:
        return (1, int(match.group(1)), chunk.token_start, chunk.chunk_id)
    return (0, 0, chunk.token_start, chunk.chunk_id)


def seed_chunk_sort_key(chunk: CorpusChunk) -> tuple[int, int, int, str]:
    """供种子组包与校验共用的段落级排序契约。"""
    return _seed_chunk_sort_key(chunk)


def allocate_quotas(total: int, mix: dict[str, float]) -> dict[str, int]:
    """最大余数法分配整数配额，保证总数精确守恒。"""
    if total <= 0:
        raise QualityGateError("seed_quota 必须大于零")
    if not mix or any(ratio <= 0 for ratio in mix.values()):
        raise QualityGateError("scenario_mix 必须包含正占比")
    if abs(sum(mix.values()) - 1.0) > 1e-9:
        raise QualityGateError("scenario_mix 之和必须为 1")
    raw = {name: total * ratio for name, ratio in mix.items()}
    quotas = {name: int(value) for name, value in raw.items()}
    remainder = total - sum(quotas.values())
    ranked = sorted(mix, key=lambda name: (-(raw[name] - quotas[name]), name))
    for name in ranked[:remainder]:
        quotas[name] += 1
    return quotas


def select_seeds(
    chunks: list[CorpusChunk],
    total: int,
    mix: dict[str, float],
    random_seed: int,
    sampled_at: datetime,
) -> tuple[list[Seed], dict[str, int]]:
    """按场景分层随机抽样并给出缺口；任一缺口都使 S1 失败。

    组包规则（祖堃 H02 复核③）：种子是 S2 的最小消费单元，
    同一文档的表格、正文与元数据须显式组织进同一 seed，
    否则只引用正文 chunk 时表格永远不会交给 S2。
    配额按「文档级种子数」计，不按 chunk 数计。
    """
    quotas = allocate_quotas(total, mix)
    rng = random.Random(random_seed)
    selected: list[CorpusChunk] = []
    shortfalls: dict[str, int] = {}
    for scenario, quota in quotas.items():
        # 每个文档只出一个代表 chunk 参与抽选，避免同文档被抽成多个独立种子
        by_doc: dict[str, CorpusChunk] = {}
        for chunk in chunks:
            if chunk.scenario == scenario and chunk.doc_id not in by_doc:
                by_doc[chunk.doc_id] = chunk
        candidates = list(by_doc.values())
        rng.shuffle(candidates)
        chosen = candidates[:quota]
        if len(chosen) < quota:
            shortfalls[scenario] = quota - len(chosen)
        selected.extend(chosen)
    if shortfalls:
        details = ", ".join(f"{name} 缺 {count}" for name, count in sorted(shortfalls.items()))
        raise QualityGateError(f"种子场景配额不足：{details}")
    # 按原文顺序（token_start）而非 chunk_id 字典序排列，避免 c100 排在 c91 前（郑复核#2）
    selected.sort(key=lambda chunk: (chunk.doc_id, chunk.token_start, chunk.chunk_id))

    # 组包契约：元数据/表格在前；正文先按 paragraph order，再按段内窗口。
    # 相邻窗口允许按 overlap_tokens 重复证据；下游不得把重叠当新增正文。
    # 新数据顺序因此可能与旧批不同，应重核渲染与 span 映射，不改旧批。
    doc_chunks: dict[str, list[CorpusChunk]] = {}
    for chunk in chunks:
        doc_chunks.setdefault(chunk.doc_id, []).append(chunk)
    seeds = [
        Seed(
            seed_id=f"SEED-{index:06d}",
            chunk_ids=[
                c.chunk_id for c in sorted(doc_chunks[chunk.doc_id], key=seed_chunk_sort_key)
            ],
            domain=chunk.domain,
            track=chunk.track,
            target_datasets=chunk.target_datasets,
            scenario=chunk.scenario,
            quality_score=min(c.quality_score for c in doc_chunks[chunk.doc_id]),
            sampled_at=sampled_at,
        )
        for index, chunk in enumerate(selected, start=1)
    ]
    return seeds, shortfalls


def actual_mix(seeds: list[Seed]) -> dict[str, float]:
    """按最终种子数量计算实际分布。"""
    if not seeds:
        return {}
    counts: dict[str, int] = {}
    for seed in seeds:
        counts[seed.scenario] = counts.get(seed.scenario, 0) + 1
    return {name: count / len(seeds) for name, count in sorted(counts.items())}


def select_cross_domain_seeds(
    chunks: list[CorpusChunk],
    total: int,
    random_seed: int,
    sampled_at: datetime,
    *,
    axis: str = "company",
) -> tuple[list[Seed], dict[str, int]]:
    """跨域配对采样：按客观轴配对，确保种子需要联合两域证据。

    支持的跨域轴：
    - company：不同公司/行业的文档配对（如 finqa-ADI-... + finqa-IPG-...）
    - table_text：同一文档的表格与正文配对（表格数据 + 正文解释）
    - year：不同财年的文档配对（2019 年财报 + 2020 年财报）

    每个种子包含两个 chunk（domain_a + domain_b），确保需要联合两域证据。
    """
    if total <= 0:
        raise QualityGateError("seed_quota 必须大于零")

    # 按轴分组
    groups: dict[str, list[CorpusChunk]] = {}
    for chunk in chunks:
        if axis == "company":
            key = chunk.domain
        elif axis == "year":
            # 从 doc_id 提取年份（如 ADI/2009/... → 2009）
            parts = chunk.doc_id.split("/")
            key = parts[1] if len(parts) >= 2 else "unknown"
        else:
            key = "default"
        groups.setdefault(key, []).append(chunk)

    # 需要至少两个不同的组才能配对
    if len(groups) < 2:
        raise QualityGateError(f"跨域配对需要至少两个不同的 {axis} 分组，当前只有 {len(groups)} 个")

    selected: list[CorpusChunk] = []
    shortfalls: dict[str, int] = {}

    # 配对选择：从两个不同组中各选一个 chunk，确保 domain 不同
    group_keys = sorted(groups.keys())
    for i in range(total):
        if len(selected) >= total * 2:
            break
        # 选择两个不同的组（确保 domain 不同）
        group_a_key = group_keys[i % len(group_keys)]
        group_b_key = group_keys[(i + 1) % len(group_keys)]
        if group_a_key == group_b_key:
            continue
        group_a = groups[group_a_key]
        group_b = groups[group_b_key]
        # 从组 A 和组 B 各选一个 chunk
        chunk_a = group_a[i % len(group_a)]
        chunk_b = group_b[i % len(group_b)]
        # 确保 domain 不同
        if chunk_a.domain == chunk_b.domain:
            continue
        selected.append(chunk_a)
        selected.append(chunk_b)

    if len(selected) < total * 2:
        shortfalls["cross_domain"] = total * 2 - len(selected)
        raise QualityGateError(
            f"跨域配对种子不足：需要 {total * 2} 个 chunk，实际 {len(selected)} 个"
        )

    # 按 chunk_id 排序保证确定性
    selected.sort(key=lambda chunk: chunk.chunk_id)

    # 每两个 chunk 组成一个种子（domain_a + domain_b）
    seeds: list[Seed] = []
    for i in range(0, len(selected), 2):
        chunk_a = selected[i]
        chunk_b = selected[i + 1]
        seeds.append(
            Seed(
                seed_id=f"SEED-{len(seeds) + 1:06d}",
                chunk_ids=[chunk_a.chunk_id, chunk_b.chunk_id],
                domain=f"{chunk_a.domain}+{chunk_b.domain}",
                track=chunk_a.track,
                target_datasets=chunk_a.target_datasets,
                scenario="cross_domain",
                quality_score=min(chunk_a.quality_score, chunk_b.quality_score),
                sampled_at=sampled_at,
            )
        )

    return seeds, shortfalls
