"""collect_baseline._extract_answer 响应形态容错单测。

锁定的形态 = 环境日最可能遇到的返回结构；真机结构对不上时在这里加用例并改解析函数，
不临场猜（PLAYBOOK §2.1「返回中找不到 answer 字段」一行失败对照的落地形态）。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _extract():
    spec = importlib.util.spec_from_file_location(
        "collect_baseline", ROOT / "datasets" / "sec_d1" / "collect_baseline.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module._extract_answer


def test_direct_answer_string() -> None:
    """协议直返形态。"""
    assert _extract()({"answer": "截至 2025 年底共 12 人"}) == "截至 2025 年底共 12 人"


def test_wrapped_in_data_dict() -> None:
    """网关包一层 data 的形态。"""
    assert _extract()({"data": {"answer": "答案 B"}}) == "答案 B"


def test_wrapped_in_result_dict() -> None:
    """网关包 result 的形态。"""
    assert _extract()({"code": 0, "result": {"answer": "答案 C"}}) == "答案 C"


def test_double_wrapped_gateway() -> None:
    """二次封套：data.data.answer（某些网关先包业务码再包数据）。"""
    assert _extract()({"code": 0, "data": {"data": {"answer": "答案 D"}}}) == "答案 D"


def test_response_and_text_aliases() -> None:
    """常见别名键：response / text / output。"""
    assert _extract()({"response": "答案 E"}) == "答案 E"
    assert _extract()({"text": "答案 F"}) == "答案 F"


def test_string_array_segments() -> None:
    """分段流式返回：字符串数组按换行拼接。"""
    assert _extract()({"answer": ["第一段", "第二段"]}) == "第一段\n第二段"


def test_dict_array_with_text_field() -> None:
    """openai 风格 message 数组：取 text/content 字段拼接。"""
    payload = {
        "data": [
            {"role": "assistant", "text": "第一部分"},
            {"role": "assistant", "content": "第二部分"},
        ]
    }
    assert _extract()(payload) == "第一部分\n第二部分"


def test_missing_answer_reports_keys_and_types() -> None:
    """全失败：报错必须带实际键名和值类型，供失败对照表定位。"""
    with pytest.raises(ValueError) as err:
        _extract()({"code": 200, "msg": "ok", "items": [1, 2]})
    message = str(err.value)
    assert "msg" in message and "items" in message
    assert "str" in message and "list" in message  # 值类型也报出来
