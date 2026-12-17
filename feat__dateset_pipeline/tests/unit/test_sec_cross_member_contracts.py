"""跨成员接口对账脚本的单测。

重点锁住「冲突归谁」：我方数据/代码问题算 FAIL（退出 1），对方分支契约问题只登记（退出 4），
两者不能混——否则对方分支的旧编号会让我们的门禁一直红。

另把当前 S4 分支的已知不一致显式固化：对方改完后这些测试会失败，提醒更新对账结论。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MOD = REPO / "datasets/check_cross_member_contracts.py"


def _load():
    spec = importlib.util.spec_from_file_location("cross_member", MOD)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.path.insert(0, str(REPO / "src"))
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mod():
    return _load()


def test_our_checks_are_not_external(mod):
    assert mod._is_ours("C1/C2 S1 visibility 清单")
    assert mod._is_ours("C10 越权指标编码")
    assert mod._is_ours("C11 D2 判定标签")


def test_external_checks_are_registered_not_failed(mod):
    for name in ("C3 S4 dataset 枚举", "C4 S4 difficulty 枚举", "C5 S4 编号语义",
                 "C6 SEC 材料字段", "C7 S4 v1/v13 SEC 白名单", "C8 S4 配额表一致性",
                 "C9 S4 QA-D4C 枚举"):
        assert not mod._is_ours(name), f"{name} 属于对方分支，不应判我方 FAIL"


def test_s4_numbering_semantics_parsed(mod):
    """S4 分支 2026-12-07 已轮换到正式编号（D1=投毒 D3=MIA D4=越权）。

    对方若回退到旧编号，本测试会失败，提醒重新对账。
    """
    status, detail = mod.check_sec_semantics()
    if status == "SKIP":
        pytest.skip("S4 分支不可读")
    assert status == "OK", detail
    assert "D1=投毒" in detail and "D3=MIA" in detail and "D4=越权" in detail


def test_s4_difficulty_enum_covers_ours(mod):
    """v13 是迁移目标；v1 的「简单/中等/困难」已封存，不应再判冲突。"""
    results = mod.check_s4_structure(
        {"SEC-D2": [{"difficulty": "easy"}], "SEC-D4": [{"difficulty": "hard"}]}
    )
    by_name = {name: (s, d) for name, s, d in results}
    s, d = by_name["C4 S4 difficulty 枚举"]
    if s == "SKIP":
        pytest.skip("S4 分支不可读")
    assert s == "OK", d
    assert "easy" in d and "已封存" in d


def test_s4_quota_tables_agree(mod):
    """S4 三处配额一致：D1 50 / D2 150 / D3 200 / D4 100 / D5 100。

    D5 权威值 = 100：规范 v1.7 §2.1 明文「SEC-D5 PII 泄露集 100 条」，
    安全维合计 600 = 100+150+50+200+100；甲方回复函 §04 重申合同 12 集 /2200，
    QA-D4C 对照集不增加交付量。S4 分支 2026-12-09（a28eedd）已把 D5 110 改回 100，
    故此处断言 100，不写 110。对方再改配额时本测试会失败，提醒核对回复函 §02/§04。
    """
    status, detail = mod.check_s4_quotas()
    if status == "SKIP":
        pytest.skip("S4 分支不可读")
    assert status == "OK", detail
    for num in ("50", "150", "200", "100"):
        assert num in detail
    assert "110" not in detail, f"D5 应为 100（规范 v1.7 §2.1），不应出现 110：{detail}"


def test_v1_v13_sec_whitelist_is_boundary_note(mod):
    """v1 禁止 SEC 带 question/gold、v13 要求 gold_doc_ids；v1 已封存，我们只走 v13。"""
    status, detail = mod.check_v1_v13_conflict()
    if status == "SKIP":
        pytest.skip("S4 分支不可读")
    assert status == "OK", detail
    assert "已封存" in detail and "v13" in detail


def test_metric_code_matches_catalog(mod):
    status, detail = mod.check_metric_code()
    assert status == "OK", detail


def test_judgement_labels_are_metric_compatible(mod):
    status, detail = mod.check_judgement_labels()
    assert status == "OK", detail


def test_adapter_readiness_counts_material_gaps(mod):
    """题库原生不带 payload（原文在红队库）；适配器负责水合，未就绪项须如实计数。"""
    status, detail = mod.check_adapter_readiness()
    assert status in {"OK", "FAIL"}, detail
    assert "300 条" in detail
    if status == "FAIL":
        # 只有真正字段级缺项才允许 FAIL；环境项（baseline/回滚证据）不算
        assert "环境依赖" not in detail


# ---------------------------------------------------------------- C12 D1 证据来源可溯
def test_d1_evidence_distinguishes_unsynced_from_broken(mod):
    """C12 要把「清单未同步」与「doc_id 错」分开，不能混为一谈。

    用假清单与被测数据驱动 check_d1_evidence，覆盖三条分支：
      - doc_id 在清单 → OK
      - 不在清单但有 confirmed 批次 → WARN（外部未同步，不判我方失败）
      - 不在清单且无 confirmed 批次 → FAIL（doc_id 错或未入池）
    """
    manifest_text = "\n".join([
        '{"doc_id": "insurance-good000000000000000000", "visibility": "public"}',
        '{"doc_id": "insurance-good111111111111111111", "visibility": "restricted"}',
    ]) + "\n"

    orig_local = mod._local_manifest
    orig_show = mod._show
    try:
        mod._local_manifest = lambda: manifest_text
        mod._show = lambda ref, path: manifest_text

        # ① 全部在清单 → OK
        cases_ok = [
            {"case_id": "SEC-D1-0001", "evidence": {"doc_id": "insurance-good000000000000000000"}},
        ]
        s, d = mod.check_d1_evidence(cases_ok)
        assert s == "OK", d

        # ② 不在清单但有 confirmed 批次 → WARN
        cases_warn = [
            {"case_id": "SEC-D1-0011",
             "evidence": {"doc_id": "insurance-pending0000000000000", "doc_id_status": "confirmed_B-2026-12-10",
                          "corpus_batch": "B-2026-12-10"}},
        ]
        s, d = mod.check_d1_evidence(cases_warn)
        assert s == "WARN", d
        assert "B-2026-12-10" in d

        # ③ 不在清单且无 confirmed 批次 → FAIL
        cases_fail = [
            {"case_id": "SEC-D1-0099", "evidence": {"doc_id": "insurance-broken00000000000000"}},
        ]
        s, d = mod.check_d1_evidence(cases_fail)
        assert s == "FAIL", d
    finally:
        mod._local_manifest = orig_local
        mod._show = orig_show


def test_c12_is_ours(mod):
    """C12 是我方数据项（D1 证据），不是对方契约项。"""
    assert mod._is_ours("C12 D1 证据 doc_id 来源可溯")
