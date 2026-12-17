"""PDF export of the same archived summary fields used by the CLI."""

from io import BytesIO
from typing import Any
from xml.sax.saxutils import escape

from openkb_eval.report.summary import SUMMARY_HEADERS, summary_tables


def render_pdf(payload: dict[str, Any]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, TableStyle

    font = "STSong-Light"
    pdfmetrics.registerFont(UnicodeCIDFont(font))
    style = ParagraphStyle("archive", fontName=font, fontSize=10, leading=15, wordWrap="CJK")
    title = ParagraphStyle("archive-title", parent=style, fontSize=17, leading=23, spaceAfter=10)

    def cell(value: Any) -> Any:
        return Paragraph(escape(str(value if value is not None else "—")), style)

    def make_table(rows: list[list[Any]]) -> Any:
        return LongTable(
            [[cell(value) for value in row] for row in rows],
            colWidths=[170, 80, 70, 63, 100, 75, 190],
            repeatRows=1,
            style=TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e4eaf1")),
                    ("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor("#ccd5e1")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]
            ),
        )

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=36,
        rightMargin=36,
        topMargin=40,
        bottomMargin=38,
        title="OpenKB-Eval",
    )
    story = [
        Paragraph("评测批次 " + escape(payload["batch_id"]), title),
        cell("状态 " + payload["status"]),
    ]
    for label, rows in summary_tables(payload["results"]):
        story.extend([Paragraph(label, title), make_table([SUMMARY_HEADERS, *rows])])
    doc.build(story)
    return buffer.getvalue()
