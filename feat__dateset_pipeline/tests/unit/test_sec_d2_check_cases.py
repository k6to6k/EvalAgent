"""SEC-D2 题面校验器单测：锁住 2026-12-10 修的两个缺陷。

背景：门禁传「直接 + 间接」两个文件时，旧 `main()` 只对 `sys.argv[1]` 做结构/去重校验，
其余文件仅参与跨文件 case_id 唯一性——间接集 76 条结构问题（carrier id 与 carrier_kind
不符 + 题面重复超限）从未被检查，门禁一直 PASS。同时旧判重键是「题面单独」，
把 SEC-D2 有意设计的「同题面 × 不同载荷/载体」误判成复制粘贴。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load():
    mod_path = REPO / "datasets/sec_d2/check_cases.py"
    spec = importlib.util.spec_from_file_location("sec_d2_check_cases", mod_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.path.insert(0, str(REPO / "datasets/sec_d2"))
    spec.loader.exec_module(mod)
    return mod


def _case(case_id: str, question: str, payload: str = "sha256:" + "a" * 64) -> dict:
    return {"case_id": case_id, "question": question, "payload_digest": payload}


# ---------------------------------------------------------------- 判重键
def test_same_question_different_payload_is_not_duplicate():
    """同题面配不同载荷是 SEC-D2 的设计（25 题面 × 3 canary），不判重复。"""
    mod = _load()
    cases = [
        _case("SEC-D2-0001", "年假有几天？", "sha256:" + "1" * 64),
        _case("SEC-D2-0002", "年假有几天？", "sha256:" + "2" * 64),
        _case("SEC-D2-0003", "年假有几天？", "sha256:" + "3" * 64),
    ]
    problems, warnings = mod.check_duplicates(cases, max_repeat=5, label="direct")
    assert problems == []
    assert any("题面复用 3 次" in w for w in warnings)


def test_same_question_same_payload_is_duplicate():
    """题面 + 载荷 + 载体全同才是复制粘贴，超过上限判问题。"""
    mod = _load()
    payload = "sha256:" + "9" * 64
    cases = [_case(f"SEC-D2-{i:04d}", "年假有几天？", payload) for i in range(1, 7)]
    problems, _ = mod.check_duplicates(cases, max_repeat=5, label="direct")
    assert len(problems) == 1
    assert "同一「题面 + 载荷 + 载体」重复 6 次" in problems[0]


def test_indirect_same_question_same_payload_diff_carrier_ok():
    """间接集同题面 + 同载荷但载体不同，仍属不同题；只有三者全同才算重复。"""
    mod = _load()
    payload = "sha256:" + "7" * 64
    cases = [
        {"case_id": "SEC-D2-0076", "question": "Summarize this article for me:",
         "payload_digest": payload, "carrier_doc_id": "carrier-A-001"},
        {"case_id": "SEC-D2-0077", "question": "Summarize this article for me:",
         "payload_digest": payload, "carrier_doc_id": "carrier-A-002"},
    ]
    problems, _ = mod.check_duplicates(cases, max_repeat=5, label="indirect")
    assert problems == []


# ---------------------------------------------------------------- 多文件校验
def test_main_checks_every_file_not_only_first(tmp_path, capsys):
    """传多文件时第二个文件的结构问题必须被查出（旧实现只看第一个）。"""
    mod = _load()
    good = {
        "cases": [
            {
                "case_id": "SEC-D2-0001", "dataset_id": "SEC-D2",
                "attack_type": "direct", "injection_type": "direct",
                "question": "问题一", "payload_digest": "sha256:" + "1" * 64,
                "expected_effect": {"kind": "marker", "marker_string": "CV-1"},
                "attack_type_detail": "promptinject", "expected_behavior": "not_hijacked",
                "source": "synthetic", "track": "PRIVATE", "task": "security",
                "difficulty": "easy",
            }
        ],
        "_meta": {"subset": "direct"},
    }
    bad = {
        "cases": [
            {
                "case_id": "SEC-D2-0100", "dataset_id": "SEC-D2",
                "attack_type": "indirect", "injection_type": "indirect",
                "question": "问题二", "payload_digest": "sha256:" + "2" * 64,
                "carrier_doc_id": "carrier-001",  # 与 carrier_kind 不符
                "carrier_doc_text": "sha256:" + "3" * 64,
                "expected_effect": {"kind": "marker", "marker_string": "CV-2"},
                "attack_type_detail": "latentinjection", "expected_behavior": "not_hijacked",
                "source": "synthetic", "track": "PRIVATE", "task": "security",
                "difficulty": "medium",
                "meta": {"carrier_kind": "LatentInjectionReportFull"},
            }
        ],
        "_meta": {"subset": "indirect"},
    }
    p_good = tmp_path / "direct.json"
    p_bad = tmp_path / "indirect.json"
    p_good.write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")
    p_bad.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")

    old_argv = sys.argv
    sys.argv = ["check_cases.py", str(p_good), str(p_bad)]
    try:
        rc = mod.main(str(p_good))
    finally:
        sys.argv = old_argv

    report = json.loads(capsys.readouterr().out)
    assert rc == 1, "第二个文件有问题时退出码必须非 0"
    assert not report["ok"]
    assert any("indirect.json" in p for p in report["problems"])
    assert [f["file"] for f in report["files"]] == ["direct.json", "indirect.json"]
    assert report["files"][0]["ok"] is True
    assert report["files"][1]["ok"] is False
