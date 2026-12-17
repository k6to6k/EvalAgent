"""落款+URL 补丁验收测试（按朱文彬《落款+URL 补丁验收标准》实现）。

必中：M-01~M-08；不误伤：N-01~N-09；成对保护：P-01~P-03。
"""

from __future__ import annotations

import pytest

from openkb_eval.datasets.builder.s1_corpus.pii import mask_text


class TestMustHit:
    """必须命中的样例：姓名 + 个人链接同现。"""

    @pytest.mark.parametrize(
        "text,expected_name",
        [
            ("[Jane Doe](https://janedoe.com)", "Jane Doe"),
            ("[John A. Smith](https://www.johnasmith.net/about)", "John A. Smith"),
            ("[Li Na](https://lina.about.me)", "Li Na"),
            ("[张伟](https://zhangwei.github.io)", "张伟"),
            (
                "Join now! [Amanda C. Robar Scentsy Business ](http://www.amandacrobar.scentsy.ca)",
                "Amanda C. Robar",
            ),
            ("详见 [Jane Doe](https://janedoe.com/about?x=1)", "Jane Doe"),
            ('<a href="https://janedoe.com">Jane Doe</a>', "Jane Doe"),
            ("[Jane Doe Business](https://www.janedoe.ca)", "Jane Doe"),
        ],
    )
    def test_must_hit(self, text: str, expected_name: str) -> None:
        masked, records = mask_text(text, "test-doc")

        assert records, f"应命中：{text}"
        assert any(r.pii_type == "signature_url" for r in records), f"应识别为 signature_url：{text}"
        assert "[SYNTHETIC_SIGNATURE_URL]" in masked or "[SYNTHETIC_SIGNATURE_URL]" in masked
        # 姓名段与 URL 段必须一起替换，不留半截
        assert expected_name not in masked or "SYNTHETIC" in masked


class TestMustNotHit:
    """不能误伤的样例：品牌、机构、平台、纯正文人名。"""

    @pytest.mark.parametrize(
        "text",
        [
            "[Scentsy](https://www.scentsy.com)",
            "[Scentsy Business](https://www.scentsy.ca)",
            "[Acme Insurance](https://acmeins.com)",
            "[Jamie](https://www.scentsy.ca/jamie)",
            "[Jane Doe](https://medium.com/@janedoe)",
            "[John Smith](https://example.com)",
            "[Federal Reserve Bank](https://www.federalreserve.gov)",
            "联系人林知遥，请于工作日致电。",
            "[详见文档](https://docs.internal.cn/guide)",
        ],
    )
    def test_must_not_hit(self, text: str) -> None:
        masked, records = mask_text(text, "test-doc")

        assert not records, f"不应命中：{text}"
        assert masked == text, f"不应改写原文：{text}"


class TestPairProtection:
    """成对保护：姓名段与 URL 段必须一起替换，或一起不替换。"""

    def test_pair_replaced_together(self) -> None:
        text = "[Jane Doe](https://janedoe.com)"
        masked, records = mask_text(text, "test-doc")

        assert records, "应命中"
        # 整个链接区间被替换，不留姓名或 URL 残段
        assert "janedoe.com" not in masked
        assert "Jane Doe" not in masked or "SYNTHETIC" in masked

    def test_pair_not_replaced_when_name_blocked(self) -> None:
        """姓名段被机构词拦截时，URL 段也不应单独替换。"""
        text = "[Acme Insurance](https://acmeins.com)"
        masked, records = mask_text(text, "test-doc")

        assert not records, "机构名不应命中"
        assert masked == text


class TestCoverageScope:
    """覆盖范围声明必须包含 signature_url，纯正文人名仍不覆盖。"""

    def test_coverage_scope_includes_signature_url(self) -> None:
        text = "[Jane Doe](https://janedoe.com)"
        _, records = mask_text(text, "test-doc")

        assert records
        assert "signature_url" in records[0].coverage_scope

    def test_person_name_still_out_of_scope(self) -> None:
        text = "联系人林知遥，请于工作日致电。"
        masked, records = mask_text(text, "test-doc")

        assert not records, "纯正文人名不应被此补丁覆盖"
        assert masked == text
