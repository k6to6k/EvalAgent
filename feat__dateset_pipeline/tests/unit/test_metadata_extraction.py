"""元数据提取测试：验证标题、单位、年份、附注正确提取，不臆造。"""

from __future__ import annotations

from openkb_eval.datasets.builder.s1_corpus.finqa_adapter import (
    _extract_notes,
    _extract_title,
    _extract_unit,
    _extract_year,
    entry_to_text,
)


class TestExtractTitle:
    def test_title_from_last_pre_text(self) -> None:
        pre_text = ["Revenue increased.", "Interest Rate Exposure"]
        assert _extract_title(pre_text) == "Interest Rate Exposure"

    def test_long_text_not_title(self) -> None:
        long_text = "A" * 130
        pre_text = [long_text]
        assert _extract_title(pre_text) is None

    def test_empty_pre_text(self) -> None:
        assert _extract_title([]) is None


class TestExtractUnit:
    def test_unit_from_scale(self) -> None:
        qa = {"scale": "million"}
        assert _extract_unit(qa) == "million"

    def test_scale_none_returns_none(self) -> None:
        qa = {"scale": "None"}
        assert _extract_unit(qa) is None

    def test_missing_scale(self) -> None:
        qa = {}
        assert _extract_unit(qa) is None


class TestExtractYear:
    def test_year_from_header(self) -> None:
        table = [["", "2020", "2019"], ["Revenue", "$1000", "$900"]]
        assert _extract_year(table, "TEST/2020/page_1.pdf-1") == "2020"

    def test_year_from_id(self) -> None:
        table = [["", "Revenue"], ["$1000"]]
        assert _extract_year(table, "ADI/2009/page_49.pdf-1") == "2009"

    def test_no_year_returns_none(self) -> None:
        table = [["", "Revenue"], ["$1000"]]
        assert _extract_year(table, "TEST/page_1.pdf-1") is None


class TestExtractNotes:
    def test_note_keyword_detected(self) -> None:
        post_text = ["Note that this is important.", "Other text."]
        assert _extract_notes(post_text) == "Note that this is important."

    def test_no_note_returns_none(self) -> None:
        post_text = ["Just normal text.", "No notes here."]
        assert _extract_notes(post_text) is None

    def test_empty_post_text(self) -> None:
        assert _extract_notes([]) is None


class TestEntryToTextMetadata:
    def test_metadata_included_in_text(self) -> None:
        entry = {
            "id": "TEST/2020/page_1.pdf-1",
            "pre_text": ["Interest Rate Exposure"],
            "post_text": ["Note that rates may vary."],
            "table": [["", "2020", "2019"], ["Revenue", "$1000", "$900"]],
            "qa": {"scale": "million"},
        }
        text = entry_to_text(entry)

        # 上下文摘录标注来源位置，不冒充原始表名（祖堃 H02 复核④）
        assert "Context(pre_text[-1]): Interest Rate Exposure" in text
        assert "Unit: million" in text
        # 跨年表保留全部年份，不取单一年份（祖堃 H02 复核⑤）
        assert "Years: 2020, 2019" in text
        assert "Note: Note that rates may vary." in text
        assert "[TABLE_START]" in text
        assert "[TABLE_END]" in text

    def test_multi_year_table_keeps_all_years(self) -> None:
        entry = {
            "id": "TEST/2014/page_1.pdf-1",
            "pre_text": [],
            "post_text": [],
            "table": [["", "2010", "2011", "2012", "2013", "2014", "thereafter", "total"]],
            "qa": {},
        }
        text = entry_to_text(entry)
        assert "Years: 2010, 2011, 2012, 2013, 2014" in text
        assert "Year: 2012" not in text

    def test_missing_metadata_not_fabricated(self) -> None:
        entry = {
            "id": "TEST/page_1.pdf-1",
            "pre_text": ["Just some text."],
            "post_text": [],
            "table": [],
            "qa": {},
        }
        text = entry_to_text(entry)

        assert "Context(" not in text
        assert "Unit:" not in text
        assert "Years:" not in text
        assert "ReportYear:" not in text
        assert "Note:" not in text
