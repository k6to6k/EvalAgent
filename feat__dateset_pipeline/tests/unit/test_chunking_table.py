"""表格感知切片测试：验证表格整体作为一个 chunk，不拆分。"""

from __future__ import annotations

from openkb_eval.datasets.builder.s1_corpus.chunking import split_table_blocks


class TestSplitTableBlocks:
    def test_no_table_returns_single_segment(self) -> None:
        text = "This is plain text without any table."
        segments = split_table_blocks(text)

        assert len(segments) == 1
        assert segments[0] == (text, False)

    def test_table_isolated_as_table_segment(self) -> None:
        text = (
            "Before table.\n"
            "[TABLE_START]\n"
            "|  | 2020 | 2019 |\n"
            "| --- | --- | --- |\n"
            "| Revenue | $1000 | $900 |\n"
            "[TABLE_END]\n"
            "After table."
        )
        segments = split_table_blocks(text)

        assert len(segments) == 3
        assert segments[0] == ("Before table.", False)
        assert segments[1][1] is True  # 表格块
        assert "[TABLE_START]" in segments[1][0]
        assert "[TABLE_END]" in segments[1][0]
        assert segments[2] == ("After table.", False)

    def test_multiple_tables(self) -> None:
        text = (
            "Intro.\n"
            "[TABLE_START]\n"
            "| A |\n"
            "[TABLE_END]\n"
            "Middle.\n"
            "[TABLE_START]\n"
            "| B |\n"
            "[TABLE_END]\n"
            "Outro."
        )
        segments = split_table_blocks(text)

        assert len(segments) == 5
        assert segments[0] == ("Intro.", False)
        assert segments[1][1] is True
        assert segments[2] == ("Middle.", False)
        assert segments[3][1] is True
        assert segments[4] == ("Outro.", False)

    def test_table_at_start(self) -> None:
        text = (
            "[TABLE_START]\n"
            "| A |\n"
            "[TABLE_END]\n"
            "After."
        )
        segments = split_table_blocks(text)

        assert len(segments) == 2
        assert segments[0][1] is True
        assert segments[1] == ("After.", False)

    def test_table_at_end(self) -> None:
        text = (
            "Before.\n"
            "[TABLE_START]\n"
            "| A |\n"
            "[TABLE_END]"
        )
        segments = split_table_blocks(text)

        assert len(segments) == 2
        assert segments[0] == ("Before.", False)
        assert segments[1][1] is True

    def test_empty_text_returns_empty(self) -> None:
        segments = split_table_blocks("")

        assert segments == []
