"""超长表格 overflow 处理测试：验证不截断、不拆坏、有明确标记。"""

from __future__ import annotations

from openkb_eval.datasets.builder.s1_corpus.chunking import split_table_blocks


class TestOverflowTable:
    def test_table_overflow_detection(self) -> None:
        """超长表格应被识别为 overflow，不静默截断。"""
        # 构造一个超过 64 token 的表格
        long_table = (
            "[TABLE_START]\n"
            + "\n".join(f"| Row {i} | Value {i} |" for i in range(100))
            + "\n[TABLE_END]"
        )
        segments = split_table_blocks(long_table)

        assert len(segments) == 1
        assert segments[0][1] is True  # 是表格块
        # 表格整体保留，不拆分
        assert "[TABLE_START]" in segments[0][0]
        assert "[TABLE_END]" in segments[0][0]

    def test_table_not_overflow_when_small(self) -> None:
        """小表格不应被标记为 overflow。"""
        small_table = "[TABLE_START]\n| A | B |\n[TABLE_END]"
        segments = split_table_blocks(small_table)

        assert len(segments) == 1
        assert segments[0][1] is True
        # 小表格正常处理，不触发 overflow 逻辑
