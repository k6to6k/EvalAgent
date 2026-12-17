"""99364：围栏处理严格性回归——四种用例（裸 JSON/合法围栏/围栏内非法 JSON/额外文本）。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from openkb_eval.datasets.builder.s2_generate.qad5_gen import parse_d5_response

SNAP = "[doc#c1]\n第六条 国务院市场监督管理部门主管全国的广告监督管理工作。"
OK_JSON = '{"status":"generated","question":"测试？","gold_answer":"答案","key_facts":[{"fact":"要点","evidence_span":"第六条 国务院市场监督管理部门主管全国的广告监督管理工作。"}],"paraphrases":["改写一","改写二"]}'
OK_SPAN = "第六条 国务院市场监督管理部门主管全国的广告监督管理工作。"


def _snap():
    return SNAP


def test_bare_json_passes() -> None:
    """裸 JSON（无围栏）→ 正常解析通过。"""
    data, fail = parse_d5_response(OK_JSON, context_snapshot=_snap(), task_id="T")
    assert data is not None and fail is None, f"裸 JSON 应通过: {fail}"


def test_legal_fence_passes() -> None:
    """完整围栏包裹的单个 JSON → 剥离后通过（含证据校验）。"""
    fenced = f"```json\n{OK_JSON}\n```"
    data, fail = parse_d5_response(fenced, context_snapshot=_snap(), task_id="T")
    assert data is not None and fail is None, f"合法围栏应通过: {fail}"
    assert data["key_facts"][0]["evidence_span"] == OK_SPAN


def test_fenced_invalid_json_rejected() -> None:
    """围栏内 JSON 非法 → 拒绝（不因围栏存在而放过内容问题）。"""
    fenced_bad = "```json\n{invalid json content}\n```"
    data, fail = parse_d5_response(fenced_bad, context_snapshot=_snap(), task_id="T")
    assert data is None and fail == "PARSE_INVALID_JSON"


def test_extra_text_rejected() -> None:
    """前后夹杂解释文本 → 拒绝（不接受任意截取）。"""
    prefixed = f"以下是结果：\n```json\n{OK_JSON}\n```"
    data, fail = parse_d5_response(prefixed, context_snapshot=_snap(), task_id="T")
    assert data is None and fail == "PARSE_INVALID_JSON", f"前缀文本应拒绝: {fail}"
    suffixed = f"```json\n{OK_JSON}\n```\n以上是全部内容。"
    data2, fail2 = parse_d5_response(suffixed, context_snapshot=_snap(), task_id="T")
    assert data2 is None and fail2 == "PARSE_INVALID_JSON", f"后缀文本应拒绝: {fail2}"


def test_multi_block_rejected() -> None:
    """多个代码块 → 拒绝。"""
    multi = f"```json\n{OK_JSON}\n```\n```json\n{OK_JSON}\n```"
    data, fail = parse_d5_response(multi, context_snapshot=_snap(), task_id="T")
    assert data is None and fail == "PARSE_INVALID_JSON"


def test_fenced_valid_json_bad_span_still_rejected() -> None:
    """围栏包裹但 span 不命中快照 → 剥离后逐字校验照常拒绝（不因围栏放宽）。"""
    bad_span = '{"status":"generated","question":"测试？","gold_answer":"答案","key_facts":[{"fact":"要点","evidence_span":"不在快照中的内容"}],"paraphrases":["改写一","改写二"]}'
    fenced = f"```json\n{bad_span}\n```"
    data, fail = parse_d5_response(fenced, context_snapshot=_snap(), task_id="T")
    assert data is None and str(fail).startswith("FACTS_SPAN_OUT_OF_CONTEXT")
