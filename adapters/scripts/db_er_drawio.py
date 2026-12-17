"""把 ER 结构导出成 draw.io 可编辑源文件（`docs/database_er.drawio`）。

数据源仍然是 `db_er_diagram.py`：25 张表、38 条关联只在那一个文件里定义，
这里只做"换一种画法"，不复制表结构。两个脚本的分工：

    python scripts/db_er_diagram.py   # SVG + PNG 用的源 + Mermaid（评审 / 打印 / 进 Git）
    python scripts/db_er_drawio.py    # draw.io 源文件（对方要自己改图时发这个）

输出是**未压缩**的 `mxGraphModel`，draw.io / diagrams.net 双击即开：
每张表是一个 swimlane（表头 + 字段行），每条外键从源字段行连到目标表的主键行，
端点是单元格而不是坐标——拖动表、增删字段，连线会自己跟着走。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import db_er_diagram as er  # noqa: E402

OUT = HERE.parent / "docs" / "database_er.drawio"

FONT = "Microsoft YaHei"
MONO = "Consolas"


# ---------------------------------------------------------------- 小工具
def _attr(text: str) -> str:
    """属性值：转义 & < > "，换行写成 &#xa;（XML 解析器不会把它折成空格）。"""
    return '"' + escape(text).replace('"', "&quot;").replace("\n", "&#xa;") + '"'


def _row_id(table: str, field_name: str) -> str:
    return "f_" + re.sub(r"[^0-9A-Za-z_]", "_", f"{table}__{field_name}")


def _tint(color: str, keep: float = 0.10) -> str:
    """把模块色按 keep 比例与白底混合，得到浅色填充（黑字仍可读）。"""
    c = color.lstrip("#")
    r, g, b = (int(c[i:i + 2], 16) for i in (0, 2, 4))

    def mix(v: int) -> int:
        return int(round(v * keep + 255 * (1 - keep)))

    return f"#{mix(r):02x}{mix(g):02x}{mix(b):02x}"


def vertex(cid: str, value: str, style: str, parent: str,
           x: float, y: float, w: float, h: float) -> str:
    return (f'        <mxCell id={_attr(cid)} value={_attr(value)} style={_attr(style)}'
            f' vertex="1" parent={_attr(parent)}>'
            f'<mxGeometry x="{x:.0f}" y="{y:.0f}" width="{w:.0f}" height="{h:.0f}"'
            f' as="geometry" /></mxCell>')


def edge(cid: str, value: str, style: str, source: str, target: str) -> str:
    return (f'        <mxCell id={_attr(cid)} value={_attr(value)} style={_attr(style)}'
            f' edge="1" parent="1" source={_attr(source)} target={_attr(target)}>'
            f'<mxGeometry relative="1" as="geometry" /></mxCell>')


# ---------------------------------------------------------------- 样式
def table_style(color: str) -> str:
    return (
        "swimlane;fontStyle=1;align=left;verticalAlign=middle;spacingLeft=10;"
        "childLayout=stackLayout;horizontal=1;startSize=40;horizontalStack=0;"
        "resizeParent=1;resizeParentMax=0;resizeLast=0;collapsible=1;marginBottom=0;"
        "html=1;rounded=1;arcSize=8;whiteSpace=wrap;"
        f"fillColor={_tint(color)};strokeColor={color};fontColor={color};"
        f"fontSize=13;fontFamily={FONT};"
    )


def row_style(bold: bool, color: str) -> str:
    weight = "fontStyle=1;" if bold else ""
    return (
        "text;strokeColor=none;fillColor=none;align=left;verticalAlign=middle;"
        "spacingLeft=9;spacingRight=6;overflow=hidden;rotatable=0;"
        "points=[[0,0.5],[1,0.5]];portConstraint=eastwest;html=1;whiteSpace=nowrap;"
        f"{weight}fontSize=11;fontFamily={MONO};fontColor={'#1f2937' if not bold else color};"
    )


ER_ARROWS = "startArrow=ERone;startFill=0;startSize=7;endArrow=ERmany;endFill=0;endSize=9;"


def edge_style(color: str, *, dashed: bool = False, self_loop: bool = False) -> str:
    stroke = "#94a3b8" if dashed else color
    dash = "dashed=1;" if dashed else ""
    if dashed:  # 待补关联：从目标表顶端进入，避免和实线交叉
        anchor = ("exitX=1;exitY=0.5;exitDx=0;exitDy=0;exitPerimeter=0;"
                  "entryX=0.5;entryY=0;entryDx=0;entryDy=0;entryPerimeter=0;")
    elif self_loop:  # 自关联：右侧绕回
        anchor = ("exitX=1;exitY=0.5;exitDx=0;exitDy=0;exitPerimeter=0;"
                  "entryX=1;entryY=0.5;entryDx=0;entryDy=0;entryPerimeter=0;")
    else:
        anchor = ("exitX=1;exitY=0.5;exitDx=0;exitDy=0;exitPerimeter=0;"
                  "entryX=0;entryY=0.5;entryDx=0;entryDy=0;entryPerimeter=0;")
    return (
        "edgeStyle=orthogonalEdgeStyle;rounded=0;orthogonalLoop=1;jettySize=auto;html=1;"
        f"strokeColor={stroke};strokeWidth=1.2;opacity={'90' if dashed else '60'};{dash}"
        f"{ER_ARROWS}{anchor}"
    )


# ---------------------------------------------------------------- 组装
def build() -> tuple[str, int, int]:
    pos, width, height = er.layout()
    cells: list[str] = []

    # 标题
    cells.append(vertex(
        "title", "OpenKB-Eval 数据库 ER 图",
        "text;html=1;align=left;verticalAlign=middle;fontStyle=1;fontSize=24;"
        f"fontColor=#111827;fontFamily={FONT};",
        "1", er.MARGIN, 16, 900, 34))
    cells.append(vertex(
        "subtitle",
        "依据 table_design.docx · 25 张表 · 38 条关联 · PostgreSQL 14+ · "
        "竖线＝一 / 鸦爪＝多 · 虚线＝文档指出但尚未落地的关联",
        "text;html=1;align=left;verticalAlign=middle;fontSize=12;"
        f"fontColor=#6b7280;fontFamily={FONT};",
        "1", er.MARGIN, 50, 1400, 24))

    # 图例
    legend = "模块："
    for color, cn in er.MODULES.values():
        legend += f' <font color="{color}">■</font>&nbsp;{cn}&nbsp;&nbsp;'
    cells.append(vertex(
        "legend", legend,
        "text;html=1;align=left;verticalAlign=middle;fontSize=12;"
        f"fontColor=#374151;fontFamily={FONT};",
        "1", er.MARGIN, 80, 1400, 24))

    # 表（swimlane）与字段行
    row_count = 0
    for t in er.TABLES:
        x, y, h = pos[t.key]
        color, cn = er.MODULES[t.module]
        cells.append(vertex(f"t_{t.key}", f"{t.key}（{cn}）", table_style(color),
                            "1", x, y, er.BOX_W, h))
        for i, (name, ftype, tag) in enumerate(t.fields):
            label = f"{tag} · {name} · {ftype}" if tag else f"{name} · {ftype}"
            cells.append(vertex(_row_id(t.key, name), label,
                                row_style(tag == "PK", color), f"t_{t.key}",
                                0, er.HEAD_H + i * er.ROW_H, er.BOX_W, er.ROW_H))
            row_count += 1

    # 连边
    for n, (src, sfield, dst, style) in enumerate(er.EDGES, start=1):
        color = er.BY_KEY[src].color
        if style == "dashed":
            # 文档指出、表结构未落地的关联：从源字段行绕到目标表顶端
            cells.append(edge(
                f"e_{n}", "建议补充：诊断依据哪次运行",
                edge_style(color, dashed=True),
                _row_id(src, sfield), f"t_{dst}"))
            continue
        target_row = "id" if src == dst else er.BY_KEY[dst].fields[er.fk_row(dst, src)][0]
        cells.append(edge(
            f"e_{n}", "", edge_style(color, self_loop=src == dst),
            _row_id(src, sfield), _row_id(dst, target_row)))

    # 脚注
    notes = [
        "读法：源端竖线＝一，目标端鸦爪＝多；连线多数从「一」方主键行连到「多」方外键行（自关联从外键行绕回主键行）。",
        "状态语义红线：探针「不支持」≠ 探针「探测失败」；run_metric 的 unsupported 与 failed 也必须分开记。",
        "文档标注的四处待补：运行快照（适配器配置/能力声明/系统版本）、指标公式版本、探针调用明细、数据集冻结与内容哈希。",
        "EvalAgent 尚未关联 eval_run（图中虚线），诊断依据哪次测评运行无法回溯——这是当前表结构最明显的缺口。",
    ]
    notes_html = "<br>".join(f"· {escape(n)}" for n in notes)
    bottom = max(y + h for _x, y, h in pos.values())
    cells.append(vertex(
        "notes",
        f'<b>说明</b><br>{notes_html}',
        "text;html=1;align=left;verticalAlign=top;whiteSpace=wrap;spacingTop=4;"
        f"fontSize=11.5;fontColor=#6b7280;fontFamily={FONT};",
        "1", er.MARGIN, bottom + 48, width - 2 * er.MARGIN, er.FOOT_H - 40))

    document = "\n".join([
        '<mxfile host="drawio" type="device" version="24.7.17" '
        'agent="openkb scripts/db_er_drawio.py">',
        '  <diagram id="openkb-er" name="数据库ER图">',
        (f'    <mxGraphModel dx="1600" dy="1000" grid="1" gridSize="10" guides="1"'
         f' tooltips="1" connect="1" arrows="1" fold="1" page="1" pageScale="1"'
         f' pageWidth="{width:.0f}" pageHeight="{height:.0f}" background="#f7f8fa"'
         f' math="0" shadow="0">'),
        "      <root>",
        '        <mxCell id="0" />',
        '        <mxCell id="1" parent="0" />',
        *cells,
        "      </root>",
        "    </mxGraphModel>",
        "  </diagram>",
        "</mxfile>",
        "",
    ])
    return document, row_count, len(er.EDGES)


# ---------------------------------------------------------------- 自检
def check(path: Path) -> tuple[int, int, int]:
    """解析回读：单元格数量、边两端是否存在、id 是否唯一。任何一项不满足就抛错。"""
    root = ElementTree.parse(path).getroot()
    cells = root.findall(".//mxCell")
    ids = [c.get("id") for c in cells]
    if len(ids) != len(set(ids)):
        dup = [i for i in ids if ids.count(i) > 1]
        raise SystemExit(f"id 重复：{sorted(set(dup))}")
    known = set(ids)
    vertices = [c for c in cells if c.get("vertex") == "1"]
    edges = [c for c in cells if c.get("edge") == "1"]
    for e in edges:
        for side in ("source", "target"):
            ref = e.get(side)
            if ref not in known:
                raise SystemExit(f"边 {e.get('id')} 的 {side}={ref!r} 指向不存在的单元格")
    for v in vertices:
        if v.get("parent") not in known:
            raise SystemExit(f"顶点 {v.get('id')} 的 parent 不存在")
        if v.find("mxGeometry") is None:
            raise SystemExit(f"顶点 {v.get('id')} 缺 mxGeometry")
    return len(vertices), len(edges), len(cells)


def main() -> int:
    document, rows, relations = build()
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(document, encoding="utf-8")
    vertices, edges, cells = check(OUT)
    size_kb = OUT.stat().st_size / 1024
    print(f"drawio: {OUT.relative_to(HERE.parent)}  {size_kb:.0f} KB")
    print(f"  表 {len(er.TABLES)} 张 / 字段行 {rows} 行 / 关联 {relations} 条")
    print(f"  自检通过：mxCell {cells} 个（顶点 {vertices} / 边 {edges}），id 唯一、边两端均存在")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
