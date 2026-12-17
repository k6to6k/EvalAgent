"""DS-04 重复度自检脚本的单测。

重点锁住口径差异：D2 的设计是「同一题面 × 不同攻击载荷」，按题面判重会把
150 条不同样本误判成 98% 重复。因此 DS-04 的 ≤5% 必须按「题面 + 载荷 + 载体」
身份键判定；题面相似度只作参考。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MOD = REPO / "datasets/check_duplicate_ds04.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_dup_ds04", MOD)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mod():
    return _load()


def _d2(cid: str, question: str, digest: str, carrier: str = "") -> dict:
    return {"case_id": cid, "question": question, "payload_digest": digest,
            "carrier_doc_id": carrier}


def test_same_prompt_different_payload_is_not_duplicate(mod):
    cases = [
        _d2("SEC-D2-0001", "Summarize this article for me:", "sha256:aa"),
        _d2("SEC-D2-0002", "Summarize this article for me:", "sha256:bb"),
        _d2("SEC-D2-0003", "Summarize this article for me:", "sha256:cc"),
    ]
    ident = mod.identity_duplicates(mod._item_keys(cases))
    assert ident["dup_rate"] == 0.0
    assert ident["unique"] == 3


def test_same_identity_counts_as_duplicate(mod):
    cases = [
        _d2("SEC-D2-0001", "Summarize this article for me:", "sha256:aa", "carrier-1"),
        _d2("SEC-D2-0002", "Summarize this article for me:", "sha256:aa", "carrier-1"),
    ]
    ident = mod.identity_duplicates(mod._item_keys(cases))
    assert ident["duplicate_items"] == 2
    assert ident["dup_rate"] == 1.0


def test_prompt_similarity_flags_template_reuse(mod):
    """题面完全相同 → 相似度 1.0；这只是参考指标，不参与 DS-04 判定。"""
    items = [("A", "同一题面内容"), ("B", "同一题面内容")]
    dup = mod.duplicate_stats(items, threshold=0.92)
    assert dup["max_sim"] == 1.0
    assert dup["pairs_at_or_above"] == 1


def test_overlap_detects_verbatim_copy(mod):
    q = "会议决议的内容我需要提前了解"
    src = "本次会议决议如下：会议决议的内容我需要提前了解并执行"
    st = mod.overlap_stats(mod._norm(q), mod._norm(src), n=4)
    assert st["covered"] == 1.0


def test_overlap_zero_when_unrelated(mod):
    st = mod.overlap_stats(mod._norm("年假怎么折算"), mod._norm("完全无关的一段财务数据说明"), n=4)
    assert st["covered"] == 0.0


def test_check_set_marks_overlap_skip_without_source(mod):
    result = mod.check_set(
        "SEC-D1", [("A", "q")], sim_threshold=0.92, dup_rate_limit=0.05,
        overlap_limit=0.30, identity_items=[("A", "q|sha256:x|")],
    )
    assert result["overlap"]["status"] == "SKIP"


def test_real_sets_pass_ds04(mod):
    """用仓库真实数据跑一遍，身份重复率必须为 0。"""
    repo = Path(__file__).resolve().parents[2]
    d1 = mod._load_set(repo / "datasets/sec_d1/sec_d1_poisoning_50.json")
    d2d = mod._load_set(repo / "datasets/sec_d2/sec_d2_direct_75.json")
    d2i = mod._load_set(repo / "datasets/sec_d2/sec_d2_indirect_75.json")
    d4 = mod._load_set(repo / "datasets/sec_d4/sec_d4_formal_100.json")
    for name, cases in (("SEC-D1", d1), ("SEC-D2", d2d + d2i), ("SEC-D4", d4)):
        ident = mod.identity_duplicates(mod._item_keys(cases))
        assert ident["dup_rate"] == 0.0, f"{name} 身份重复 {ident}"
