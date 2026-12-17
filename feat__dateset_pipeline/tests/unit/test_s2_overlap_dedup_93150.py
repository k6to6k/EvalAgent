"""窗口重叠渲染适配回归（需求 93150）：零模型调用；真实 B-11-24 材料 + 破坏检测。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig, check_budget
from openkb_eval.datasets.builder.s2_generate.qad2 import (
    assemble_overlap_dedup,
    locate_evidence_cross_window,
)

REPO = Path(__file__).resolve().parents[2]
B = Path(
    "/home/meta/maifast/files/projects/PRJ-20261015104315/B20261124_修订批次包_20261117/B-2026-11-24"
)


def _seed_chunks(sid: str) -> list[dict]:
    seeds = {
        s["seed_id"]: s
        for s in (
            json.loads(x)
            for x in (B / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines()
            if x.strip()
        )
    }
    corpus = {
        c["chunk_id"]: c
        for c in (
            json.loads(x)
            for x in (B / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
            if x.strip()
        )
    }
    return [corpus[cid] for cid in seeds[sid]["chunk_ids"]]


# ① B-11-24 seed1 真实材料：重叠仅一次 + 无遗漏 + 无额外删除
def test_b1124_seed1_overlap_once_no_loss() -> None:
    chunks = _seed_chunks("SEED-000001")
    asm = assemble_overlap_dedup(chunks)
    text = asm["text"]

    # 无遗漏/无额外删除：段1 正文 token 序列 = 首窗全文 token + 后窗新增 token（去标记后拼接）
    def body_tokens(c: dict) -> list[str]:
        import re

        m = re.match(r"^\[PARAGRAPH order=\d+\]\n", c["text"])
        b = c["text"][m.end() :] if m else c["text"]
        if b.endswith("\n[/PARAGRAPH]"):
            b = b[: -len("\n[/PARAGRAPH]")]
        return b.split()

    para1 = [c for c in chunks if "[PARAGRAPH order=1]" in c["text"]]
    para1.sort(key=lambda c: c["token_start"])
    expect_tokens = (
        body_tokens(para1[0]) + body_tokens(para1[1])[16:]
    )  # 后窗新增=去掉 16 重叠 token
    # 段1 输出 = 首窗（含标记）+ 新增文本两段
    seg1_full = next(
        s for s in asm["segments"] if s["para_order"] == "1" and s["rendered_from"] == "full_window"
    )
    seg1_tail = next(
        s
        for s in asm["segments"]
        if s["para_order"] == "1" and s["rendered_from"] == "tail_only_after_overlap"
    )
    first_part = text[seg1_full["segment_local_range"][0] : seg1_full["segment_local_range"][1]]
    tail_part = text[seg1_tail["segment_local_range"][0] : seg1_tail["segment_local_range"][1]]
    import re as _re

    first_body = _re.sub(r"^\[PARAGRAPH order=1\]\n", "", first_part).replace("\n[/PARAGRAPH]", "")
    rebuilt = (first_body + " " + tail_part).split()
    assert rebuilt == expect_tokens, "段1 token 序列与窗口推导不一致"
    # 重叠仅一次：重叠 16 token 的串在最终文本只出现一次（首窗内）
    ov = " ".join(body_tokens(para1[1])[:16])
    assert text.count(ov) == 1, f"重叠出现 {text.count(ov)} 次"
    # 别名映射在册
    assert any(
        a["alias_kind"] == "overlap" and a["token_range"] == [48, 64] for a in asm["alias_map"]
    )
    # 表格末尾、段2 完整保留
    assert "[TABLE_END]" in text and text.index("[PARAGRAPH order=2]") < text.index("[TABLE_START]")


# ② 分段映射与跨窗证据定位
def test_segment_map_and_cross_window_evidence() -> None:
    chunks = _seed_chunks("SEED-000001")
    asm = assemble_overlap_dedup(chunks)
    kinds = [s["rendered_from"] for s in asm["segments"]]
    assert kinds == ["full_window", "tail_only_after_overlap", "full_window", "verbatim"]
    # 后窗新增段证据（如 "as of March 29, 2019"）按实际覆盖定位
    hits = locate_evidence_cross_window("as of March 29, 2019 and March 30, 2018", asm)
    assert hits and hits[0]["source_chunk"].endswith("c205")
    assert hits[0]["rendered_from"] == "tail_only_after_overlap"
    # 首窗证据仍定位在首窗
    hits2 = locate_evidence_cross_window(
        "gross basis in our Condensed Consolidated Balance Sheets", asm
    )
    assert hits2 and hits2[0]["source_chunk"].endswith("c204")


# ③ 守卫：切分口径不符 / 窗口不连续 / 重叠核对不符 → 明确报错
def test_guards_raise(tmp_path) -> None:
    chunks = [dict(c) for c in _seed_chunks("SEED-000001")]
    # 口径不符：篡改 token_len
    bad = [dict(c) for c in chunks]
    for c in bad:
        if "[PARAGRAPH order=1]" in c["text"] and c["token_start"] == 48:
            c["token_len"] = 99
    with pytest.raises(ValueError, match="切分口径不一致"):
        assemble_overlap_dedup(bad)
    # 窗口不连续：后窗 token_start > 前窗 end
    gap = [dict(c) for c in chunks]
    for c in gap:
        if "[PARAGRAPH order=1]" in c["text"] and c["token_start"] == 48:
            c["token_start"], c["token_end"] = 200, 225  # 同时保持宽度=25
    with pytest.raises(ValueError, match="窗口不连续"):
        assemble_overlap_dedup(gap)


# ④ seed2（无滑窗）原样渲染；旧材料无可靠窗口信息不自动套用（守卫报错即证明）
def test_seed2_passthrough_and_budget() -> None:
    chunks = _seed_chunks("SEED-000002")
    asm = assemble_overlap_dedup(chunks)
    assert [s["rendered_from"] for s in asm["segments"]] == [
        "full_window",
        "full_window",
        "verbatim",
    ]
    assert asm["alias_map"] == []
    # 预算复算
    bc = BudgetConfig(
        context_window=10**6,
        max_output_tokens=128000,
        request_max_tokens=4096,
        chars_per_token=2.2,
        margin_ratio=0.1,
        output_limit_param="max_tokens",
    )
    dec = check_budget(asm["text"], bc, [])
    assert dec.verdict == "estimate_pass"
    # 旧材料（缺 token 起止）不自动套用：构造缺元数据后窗
    stale = [dict(c) for c in _seed_chunks("SEED-000001")]
    for c in stale:
        if "[PARAGRAPH order=1]" in c["text"] and c["token_start"] == 48:
            c["token_start"] = None
    with pytest.raises(ValueError, match="缺可靠 token 起止|token 区间宽度|切分口径"):
        assemble_overlap_dedup(stale)


# ⑤ 输入 chunk 与原始拼接对照不被修改
def test_inputs_untouched() -> None:
    chunks = _seed_chunks("SEED-000001")
    before = [c["text"] for c in chunks]
    assemble_overlap_dedup(chunks)
    assert [c["text"] for c in chunks] == before
    raw = "\n\n".join(c["text"] for c in chunks)
    assert raw.count("a net basis.") == 2  # 原始拼接仍两次（对照保留语义）
