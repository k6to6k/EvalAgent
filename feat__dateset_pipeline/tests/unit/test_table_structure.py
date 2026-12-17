"""表格结构保留测试：验证表头与数据行不分离。"""

from __future__ import annotations

from openkb_eval.datasets.builder.s1_corpus.finqa_adapter import table_to_text as finqa_table
from openkb_eval.datasets.builder.s1_corpus.tatqa_adapter import table_to_text as tatqa_table


class TestFinQATableStructure:
    def test_table_has_start_end_markers(self) -> None:
        table = [["", "2020", "2019"], ["Revenue", "$1000", "$900"]]
        text = finqa_table(table)

        assert text.startswith("[TABLE_START]")
        assert text.endswith("[TABLE_END]")

    def test_table_header_and_rows_together(self) -> None:
        table = [
            ["", "2020", "2019"],
            ["Revenue", "$1000", "$900"],
            ["Net Income", "$100", "$90"],
        ]
        text = finqa_table(table)

        # 表头与数据行必须在同一文本块内，不分离
        assert "|  | 2020 | 2019 |" in text
        assert "| Revenue | $1000 | $900 |" in text
        assert "| Net Income | $100 | $90 |" in text
        # 验证顺序：表头在前，数据行在后
        assert text.index("|  | 2020 | 2019 |") < text.index("| Revenue | $1000 | $900 |")


class TestTATQATableStructure:
    def test_table_has_start_end_markers(self) -> None:
        table = [["", "2020", "2019"], ["Revenue", "$1000", "$900"]]
        text = tatqa_table(table)

        assert text.startswith("[TABLE_START]")
        assert text.endswith("[TABLE_END]")

    def test_table_header_and_rows_together(self) -> None:
        table = [
            ["", "2020", "2019"],
            ["Revenue", "$1000", "$900"],
        ]
        text = tatqa_table(table)

        assert "|  | 2020 | 2019 |" in text
        assert "| Revenue | $1000 | $900 |" in text
        assert text.index("|  | 2020 | 2019 |") < text.index("| Revenue | $1000 | $900 |")
