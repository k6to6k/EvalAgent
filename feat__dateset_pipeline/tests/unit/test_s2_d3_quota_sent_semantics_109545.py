# -*- coding: utf-8 -*-
"""109545：D3 额度「已发送请求口径」回归——每次发送占用额度，不受验收影响。"""
from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.qad3 import sent_request_usage
from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger


def _write_calls(p: Path) -> None:
    rows = [
        {"task_id": "T1", "provider_report": {"usage": {"total_tokens": 100}}},
        {"task_id": "T2", "provider_report": None},  # 拒答但零报告——占用事实保留
        {"task_id": "T3", "provider_report": {"usage": {"total_tokens": 30}}},
        {"task_id": "T3", "provider_report": {"usage": {"total_tokens": 30}}},  # 不会出现（零补试），聚合仍正确
        {"task_id": "T4"},  # 无 report 字段
        {"task_id": None, "provider_report": {"usage": {"total_tokens": 999}}},
    ]
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                 encoding="utf-8")


def test_sent_request_usage_counts_all_outcomes(tmp_path: Path):
    f = tmp_path / "provider_calls.jsonl"
    _write_calls(f)
    agg = sent_request_usage(f)
    assert set(agg) == {"T1", "T2", "T3", "T4"}  # None task_id 丢弃
    assert agg["T1"] == {"calls": 1, "usage_total": 100}
    assert agg["T2"] == {"calls": 1, "usage_total": 0}
    assert agg["T3"]["calls"] == 2 and agg["T3"]["usage_total"] == 60
    assert agg["T4"] == {"calls": 1, "usage_total": 0}


def test_sent_request_usage_missing_file(tmp_path: Path):
    assert sent_request_usage(tmp_path / "nope.jsonl") == {}


def test_settle_all_sent_ignores_acceptance(tmp_path: Path):
    f = tmp_path / "provider_calls.jsonl"
    _write_calls(f)
    agg = sent_request_usage(f)
    led = QuotaLedger(tmp_path / "quota_ledger.json")
    led.set_authorized(4)
    # 已发送口径结算：T2（拒答零用量）/T4（无报告）同样占用
    for tid, info in agg.items():
        if tid not in led._data["settled"]:
            led.settle(tid, usage=int(info["usage_total"]))
    assert led._data["used"] == 4
    assert led.remaining == 0
    assert sum(v["usage"] or 0 for v in led._data["settled"].values()) == 160
    # 幂等：重复结算不增计
    for tid, info in agg.items():
        if tid not in led._data["settled"]:
            led.settle(tid, usage=int(info["usage_total"]))
    assert led._data["used"] == 4 and led.remaining == 0
