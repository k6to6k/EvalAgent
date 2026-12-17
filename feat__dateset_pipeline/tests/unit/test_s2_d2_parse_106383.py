# -*- coding: utf-8 -*-
"""106383：D2 解析层修复回归（真实反例 + 已接受正例 + 构造反例）。

修复内容：模型在字符串值内输出未转义控制字符（QAD2-0056 raw，
evidence_span 内含 \\n）——strict JSON 判非法导致 106381 批暂停。
修复=公共入口 parse_model_json：fence 剥离 + json.loads(strict=False)。

回归面：
1. 真实反例：QAD2-0056 已保全 raw——修复前语义（strict）失败、修复后通过且字段完整；
2. 真实正例：106381 批 9 个已接受 raw——两版解析均通过且结果对象全等（零行为漂移）；
3. 构造截断反例：截断后的 JSON 修复后仍失败（不放宽截断检测）；
4. 构造 fence+控制字符：fence 剥离与 strict=False 叠加正确。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ENTRY = REPO / "scripts" / "batch_exec_d2_106378.py"
RUN = Path.home() / ("maifast/files/projects/PRJ-20261015104315/"
                     "customer-private/gen_run/batch_exec_d2_106378")

_spec = importlib.util.spec_from_file_location("batch_exec_d2_106378", ENTRY)
mod = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("batch_exec_d2_106378", mod)
_spec.loader.exec_module(mod)  # noqa: PLC2801
parse_model_json = mod.parse_model_json


def _strict(raw: str):
    """修复前语义复刻（99836/106381 当时的解析路径）。"""
    import re
    fence = re.match(r"^```[a-zA-Z0-9_-]*\s*\n(.*?)\n?```\s*$", raw.strip(), re.S)
    candidate = fence.group(1) if fence else raw
    return json.loads(candidate)  # strict 默认 True


def _accepted_raws() -> list[tuple[str, str]]:
    out = []
    for d in sorted(RUN.glob("QAD2-*")):
        f = d / "provider_calls.jsonl"
        c = d / "candidates.jsonl"
        if f.exists() and c.exists():  # accepted 才有 candidates
            rec = json.loads(c.read_text(encoding="utf-8").strip())
            if (rec.get("case", {}).get("metadata", {})
                    .get("recovered_offline")):
                continue  # 离线回收件归专项反例测试，不入 strict 正例面
            out.append((d.name, json.loads(f.read_text(encoding="utf-8").strip())
                        ["raw_response_full"]))
    return out


def test_real_counterexample_0056_recovered():
    """真实反例：0056 raw 在 strict 下失败（复现 106381 暂停因），修复后通过。"""
    f = RUN / "QAD2-0056" / "provider_calls.jsonl"
    if not f.exists():
        pytest.skip("QAD2-0056 原始响应不在本机")
    raw = json.loads(f.read_text(encoding="utf-8").strip())["raw_response_full"]
    with pytest.raises(json.JSONDecodeError):
        _strict(raw)  # 修复前语义必须失败——锁住根因
    obj = parse_model_json(raw)
    assert obj["status"] == "generated"
    assert obj["question"] and obj["gold_answer"]
    assert obj["answer_points"] and len(obj["paraphrases"]) == 2
    assert obj["evidence_span"] and "\n" in obj["evidence_span"]  # 控制字符就在该字段


def test_accepted_positives_unchanged():
    """真实正例：已接受 9 题 raw 两版解析均通过且结果全等（零行为漂移）。"""
    raws = _accepted_raws()
    if not raws:
        pytest.skip("106381 批已接受原始响应不在本机")
    assert len(raws) >= 9
    for case_id, raw in raws:
        assert _strict(raw) == parse_model_json(raw), case_id


def test_truncated_still_rejected():
    """构造截断反例：修复不得放宽截断/结构错误检测。"""
    raw = ('{"status": "generated",\n"question": "测试问题",\n'
           '"paraphrases": ["改写一", "改写二"],\n"gold_answer": "答案前半')
    with pytest.raises(json.JSONDecodeError):
        parse_model_json(raw)
    with pytest.raises(json.JSONDecodeError):
        parse_model_json('{"status": "generated",}')  # 结构残缺


def test_fence_and_control_chars():
    """构造例：fence 剥离 + 字符串值内真实控制字符（换行/制表符）叠加。"""
    note_val = "含" + "\n" + "换行与" + "\t" + "制表符"  # 字符串值内的真实控制字符
    payload = '{"status": "generated", "note": "' + note_val + '"}'
    raw = "```json\n" + payload + "\n```"
    obj = parse_model_json(raw)
    assert obj["status"] == "generated" and "\n" in obj["note"] and "\t" in obj["note"]
    with pytest.raises(json.JSONDecodeError):
        _strict(payload)  # 修复前语义同样应失败——反例可复现性
