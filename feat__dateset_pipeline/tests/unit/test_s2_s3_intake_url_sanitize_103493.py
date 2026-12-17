"""103493：s3_intake generator.repository 凭据脱敏回归（零调用）。

背景：origin remote URL 内嵌访问令牌（https://ai_user:glpat-…@host/repo.git），
送审材料的 generator.repository 此前原样输出——凭据泄露。修复=剥除凭据段+
assert_no_credentials 断言兜底。
"""
from __future__ import annotations

import pytest

from openkb_eval.datasets.builder.s2_generate.s3_intake import (
    _sanitize_remote_url,
    assert_no_credentials,
)

CASES = [
    ("https://testuser:glpat-XXXXXXXXXXXXXXXXXXXXTEST@gitlab.metaglobal.cn/mai/openkb-eval.git",
     "https://gitlab.metaglobal.cn/mai/openkb-eval.git"),
    ("https://glpat-XXXXXXXXXXXXXXXXXXXXTEST@host/repo.git", "https://host/repo.git"),
    ("https://user@host/repo.git", "https://host/repo.git"),
    ("https://gitlab.example.com/group/repo.git", "https://gitlab.example.com/group/repo.git"),
    ("git@gitlab.example.com:group/repo.git", "git@gitlab.example.com:group/repo.git"),
    ("ssh://git@host:22/group/repo.git", "ssh://host:22/group/repo.git"),
]


@pytest.mark.parametrize("raw,expected", CASES)
def test_remote_url_credentials_stripped(raw, expected):
    out = _sanitize_remote_url(raw)
    assert out == expected
    assert "glpat-" not in out and ":glpat" not in out
    assert_no_credentials(out, "test")  # 脱敏后须通过凭据断言


def test_sanitized_form_would_fail_assert_before_fix():
    # 修复前形态（含令牌）必须被断言拦截——防止回归
    with pytest.raises(ValueError):
        assert_no_credentials(
            "https://ai_user:glpat-XXXXXXXXXXXXXXXXXXXXTEST@gitlab.metaglobal.cn/mai/x.git", "test")
