"""根据 table_design.docx 的 25 张表生成 ER 图（SVG + Mermaid 源）。

单一数据源：TABLES / EDGES 在本文件里定义，同时产出
  * docs/database_er.svg  —— 手排版的实体关系图（浏览器可直接打开，可缩放）
  * docs/数据库ER图.md    —— Mermaid erDiagram 源（只画主键/外键，便于版本管理）

布局：按"接入 → 数据集 → 指标 → 执行 → 结果 → 报告 → Agent"分成 9 个纵向列，
每个外键从**它所在字段的行**连出，落到目标表的**主键行**，符合 ER 图惯例。
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field as dc_field
from pathlib import Path
from xml.sax.saxutils import escape

# ---------------------------------------------------------------- 模块配色
MODULES: dict[str, tuple[str, str]] = {
    "access": ("#2563eb", "接入管理"),
    "dataset": ("#0d9488", "数据集管理"),
    "metric": ("#7c3aed", "指标定义"),
    "run": ("#d97706", "测评执行"),
    "result": ("#e11d48", "结果与分析"),
    "report": ("#16a34a", "报告"),
    "agent": ("#475569", "EvalAgent"),
}


@dataclass
class Table:
    key: str
    cn: str
    module: str
    col: int
    fields: list[tuple[str, str, str]] = dc_field(default_factory=list)  # (名, 类型, 标记)

    @property
    def color(self) -> str:
        return MODULES[self.module][0]


def T(key, cn, module, col, *fields):
    return Table(key, cn, module, col, [tuple(f) for f in fields])


TABLES: list[Table] = [
    # ------------------------------------------------------------ 接入
    T("app_user", "平台用户", "access", 0,
      ("id", "BIGSERIAL", "PK"), ("username", "VARCHAR(64)", ""),
      ("display_name", "VARCHAR(128)", ""), ("role", "VARCHAR(32)", ""),
      ("created_at", "TIMESTAMPTZ", ""), ("updated_at", "TIMESTAMPTZ", "")),
    T("tested_system", "被测系统", "access", 1,
      ("id", "BIGSERIAL", "PK"), ("name", "VARCHAR(128)", ""), ("icon", "VARCHAR(64)", ""),
      ("status", "VARCHAR(32)", ""), ("version", "VARCHAR(64)", ""), ("description", "TEXT", ""),
      ("created_at", "TIMESTAMPTZ", ""), ("updated_at", "TIMESTAMPTZ", "")),
    T("adapter", "适配器", "access", 2,
      ("id", "BIGSERIAL", "PK"), ("system_id", "BIGINT", "FK"), ("name", "VARCHAR(128)", ""),
      ("version", "VARCHAR(64)", ""), ("access_mode", "VARCHAR(16)", ""),
      ("health_status", "VARCHAR(32)", ""), ("success_rate", "NUMERIC(6,4)", ""),
      ("conformance_result", "VARCHAR(64)", ""), ("capability_status", "VARCHAR(64)", ""),
      ("endpoint_config", "JSONB", ""), ("probe_capabilities", "JSONB", ""),
      ("degraded_reason", "TEXT", ""), ("created_at", "TIMESTAMPTZ", ""),
      ("updated_at", "TIMESTAMPTZ", "")),
    T("adapter_probe", "适配器探针能力", "access", 2,
      ("id", "BIGSERIAL", "PK"), ("adapter_id", "BIGINT", "FK"),
      ("probe_name", "VARCHAR(32)", ""), ("status", "VARCHAR(32)", ""), ("detail", "TEXT", ""),
      ("metric_value", "NUMERIC(10,4)", ""), ("created_at", "TIMESTAMPTZ", ""),
      ("updated_at", "TIMESTAMPTZ", "")),
    # ------------------------------------------------------------ 数据集
    T("corpus", "语料仓", "dataset", 1,
      ("id", "BIGSERIAL", "PK"), ("name", "VARCHAR(256)", ""), ("type", "VARCHAR(16)", ""),
      ("status", "VARCHAR(16)", ""), ("file_ref", "VARCHAR(512)", ""),
      ("doc_count", "INTEGER", ""), ("created_at", "TIMESTAMPTZ", ""),
      ("updated_at", "TIMESTAMPTZ", "")),
    T("dataset", "数据集", "dataset", 1,
      ("id", "BIGSERIAL", "PK"), ("code", "VARCHAR(32)", ""), ("name", "VARCHAR(128)", ""),
      ("capability_domain", "VARCHAR(32)", ""), ("description", "TEXT", ""),
      ("question_count", "INTEGER", ""), ("created_at", "TIMESTAMPTZ", ""),
      ("updated_at", "TIMESTAMPTZ", "")),
    T("dataset_version", "数据集版本", "dataset", 2,
      ("id", "BIGSERIAL", "PK"), ("dataset_id", "BIGINT", "FK"), ("version", "VARCHAR(32)", ""),
      ("status", "VARCHAR(16)", ""), ("change_summary", "TEXT", ""),
      ("question_count", "INTEGER", ""), ("parent_version_id", "BIGINT", "FK"),
      ("created_at", "TIMESTAMPTZ", "")),
    T("dataset_change_log", "数据集变更日志", "dataset", 3,
      ("id", "BIGSERIAL", "PK"), ("dataset_id", "BIGINT", "FK"),
      ("version_id", "BIGINT", "FK"), ("change_date", "DATE", ""),
      ("action", "VARCHAR(32)", ""), ("detail", "TEXT", ""), ("created_at", "TIMESTAMPTZ", "")),
    T("question", "测试题目", "dataset", 2,
      ("id", "BIGSERIAL", "PK"), ("dataset_id", "BIGINT", "FK"), ("code", "VARCHAR(64)", ""),
      ("content", "TEXT", ""), ("difficulty", "VARCHAR(16)", ""),
      ("answerability", "VARCHAR(32)", ""), ("standard_answer", "TEXT", ""),
      ("relevance_grades", "JSONB", ""), ("standard_evidence", "JSONB", ""),
      ("annotation_status", "VARCHAR(16)", ""), ("status", "VARCHAR(16)", ""),
      ("created_at", "TIMESTAMPTZ", ""), ("updated_at", "TIMESTAMPTZ", "")),
    T("question_source", "题目来源", "dataset", 3,
      ("id", "BIGSERIAL", "PK"), ("question_id", "BIGINT", "FK"),
      ("corpus_id", "BIGINT", "FK"), ("doc_ref", "VARCHAR(256)", ""),
      ("weight", "NUMERIC(6,4)", ""), ("created_at", "TIMESTAMPTZ", "")),
    T("dataset_version_question", "版本题目关联", "dataset", 3,
      ("dataset_version_id", "BIGINT", "PK,FK"), ("question_id", "BIGINT", "PK,FK"),
      ("membership_status", "VARCHAR(16)", "")),
    # ------------------------------------------------------------ 指标
    T("metric_definition", "指标定义", "metric", 1,
      ("id", "BIGSERIAL", "PK"), ("code", "VARCHAR(64)", ""), ("name", "VARCHAR(128)", ""),
      ("dimension", "VARCHAR(16)", ""), ("description", "TEXT", ""), ("unit", "VARCHAR(32)", ""),
      ("target_line", "NUMERIC(10,4)", ""), ("higher_is_better", "BOOLEAN", ""),
      ("support_status", "VARCHAR(16)", ""), ("support_note", "TEXT", ""),
      ("formula", "TEXT", ""), ("created_at", "TIMESTAMPTZ", ""),
      ("updated_at", "TIMESTAMPTZ", "")),
    # ------------------------------------------------------------ 执行
    T("eval_task", "测评任务", "run", 3,
      ("id", "BIGSERIAL", "PK"), ("system_id", "BIGINT", "FK"), ("adapter_id", "BIGINT", "FK"),
      ("name", "VARCHAR(128)", ""), ("level", "VARCHAR(4)", ""),
      ("report_format", "VARCHAR(16)", ""), ("status", "VARCHAR(16)", ""),
      ("created_by", "BIGINT", "FK"), ("created_at", "TIMESTAMPTZ", ""),
      ("updated_at", "TIMESTAMPTZ", "")),
    T("eval_run_dataset", "运行数据集关联", "run", 4,
      ("run_id", "BIGINT", "PK,FK"), ("dataset_id", "BIGINT", "PK,FK"),
      ("dataset_version_id", "BIGINT", "FK")),
    T("eval_run", "测评运行", "run", 4,
      ("id", "BIGSERIAL", "PK"), ("task_id", "BIGINT", "FK"), ("system_id", "BIGINT", "FK"),
      ("adapter_id", "BIGINT", "FK"), ("batch_no", "VARCHAR(64)", ""), ("mode", "VARCHAR(16)", ""),
      ("level", "VARCHAR(4)", ""), ("status", "VARCHAR(16)", ""),
      ("progress_percent", "NUMERIC(5,2)", ""), ("total_count", "INTEGER", ""),
      ("completed_count", "INTEGER", ""), ("running_count", "INTEGER", ""),
      ("queued_count", "INTEGER", ""), ("estimated_remaining_seconds", "INTEGER", ""),
      ("triggered_by", "VARCHAR(16)", ""), ("trigger_rule", "VARCHAR(128)", ""),
      ("started_at", "TIMESTAMPTZ", ""), ("finished_at", "TIMESTAMPTZ", ""),
      ("created_at", "TIMESTAMPTZ", ""), ("updated_at", "TIMESTAMPTZ", "")),
    T("run_log", "运行日志", "run", 5,
      ("id", "BIGSERIAL", "PK"), ("run_id", "BIGINT", "FK"), ("ts", "TIMESTAMPTZ", ""),
      ("level", "VARCHAR(8)", ""), ("message", "TEXT", "")),
    # ------------------------------------------------------------ 结果与分析
    T("run_metric", "运行指标", "result", 5,
      ("run_id", "BIGINT", "PK,FK"), ("metric_id", "BIGINT", "PK,FK"),
      ("status", "VARCHAR(16)", ""), ("progress_done", "INTEGER", ""),
      ("progress_total", "INTEGER", ""), ("score", "NUMERIC(10,4)", ""),
      ("score_ci_lower", "NUMERIC(10,4)", ""), ("score_ci_upper", "NUMERIC(10,4)", ""),
      ("sample_count", "INTEGER", ""), ("failed_count", "INTEGER", ""),
      ("dataset_version_id", "BIGINT", "FK"), ("error_message", "TEXT", ""),
      ("started_at", "TIMESTAMPTZ", ""), ("finished_at", "TIMESTAMPTZ", ""),
      ("updated_at", "TIMESTAMPTZ", "")),
    T("question_result", "逐题测评结果", "result", 5,
      ("id", "BIGSERIAL", "PK"), ("run_id", "BIGINT", "FK"), ("metric_id", "BIGINT", "FK"),
      ("question_id", "BIGINT", "FK"), ("dataset_version_id", "BIGINT", "FK"),
      ("verdict", "VARCHAR(16)", ""), ("score", "NUMERIC(10,4)", ""),
      ("confidence", "NUMERIC(6,4)", ""), ("latency_ms", "INTEGER", ""),
      ("error_message", "TEXT", ""), ("request_payload", "JSONB", ""),
      ("response_payload", "JSONB", ""), ("retrieved_evidence", "JSONB", ""),
      ("judge_detail", "JSONB", ""), ("created_at", "TIMESTAMPTZ", "")),
    T("anomaly_event", "异常事件", "report", 6,
      ("id", "BIGSERIAL", "PK"), ("run_id", "BIGINT", "FK"), ("metric_id", "BIGINT", "FK"),
      ("system_id", "BIGINT", "FK"), ("detected_at", "TIMESTAMPTZ", ""),
      ("severity", "VARCHAR(16)", ""), ("deviation", "NUMERIC(10,4)", ""),
      ("duration_days", "INTEGER", ""), ("related_change", "TEXT", ""),
      ("attribution_class", "VARCHAR(64)", ""), ("status", "VARCHAR(16)", ""),
      ("created_at", "TIMESTAMPTZ", "")),
    T("report", "测评报告", "report", 6,
      ("id", "BIGSERIAL", "PK"), ("report_no", "VARCHAR(64)", ""),
      ("report_type", "VARCHAR(16)", ""), ("system_id", "BIGINT", "FK"),
      ("title", "VARCHAR(256)", ""), ("format", "VARCHAR(16)", ""),
      ("content_ref", "VARCHAR(512)", ""), ("summary", "JSONB", ""),
      ("generated_at", "TIMESTAMPTZ", ""), ("created_at", "TIMESTAMPTZ", "")),
    T("report_run", "报告运行关联", "report", 6,
      ("report_id", "BIGINT", "PK,FK"), ("run_id", "BIGINT", "PK,FK")),
    # ------------------------------------------------------------ EvalAgent
    T("evalagent_loop", "诊断循环", "agent", 7,
      ("id", "BIGSERIAL", "PK"), ("loop_no", "INTEGER", ""), ("level", "VARCHAR(4)", ""),
      ("status", "VARCHAR(16)", ""), ("stage", "SMALLINT", ""),
      ("problem_title", "VARCHAR(256)", ""), ("llm_calls_used", "INTEGER", ""),
      ("llm_calls_limit", "INTEGER", ""), ("benefit_pp", "NUMERIC(6,2)", ""),
      ("conclusion", "VARCHAR(64)", ""), ("started_at", "TIMESTAMPTZ", ""),
      ("finished_at", "TIMESTAMPTZ", ""), ("created_at", "TIMESTAMPTZ", "")),
    T("evalagent_change_order", "变更单", "agent", 8,
      ("id", "BIGSERIAL", "PK"), ("loop_id", "BIGINT", "FK"), ("change_no", "VARCHAR(64)", ""),
      ("risk_level", "VARCHAR(16)", ""), ("change_target", "VARCHAR(256)", ""),
      ("summary", "TEXT", ""), ("content", "TEXT", ""), ("rationale", "TEXT", ""),
      ("expected_benefit", "TEXT", ""), ("rollback_plan", "TEXT", ""),
      ("status", "VARCHAR(24)", ""), ("approver_id", "BIGINT", "FK"),
      ("approved_at", "TIMESTAMPTZ", ""), ("evidence_refs", "JSONB", ""),
      ("created_at", "TIMESTAMPTZ", "")),
    T("evalagent_activity", "活动记录", "agent", 8,
      ("id", "BIGSERIAL", "PK"), ("loop_id", "BIGINT", "FK"), ("ts", "TIMESTAMPTZ", ""),
      ("stage", "SMALLINT", ""), ("task_type", "VARCHAR(32)", ""), ("description", "TEXT", "")),
    T("evalagent_archive", "进化档案", "agent", 8,
      ("id", "BIGSERIAL", "PK"), ("loop_id", "BIGINT", "FK"),
      ("archived_at", "TIMESTAMPTZ", ""), ("benefit_pp", "NUMERIC(6,2)", ""),
      ("conclusion", "VARCHAR(64)", ""), ("status", "VARCHAR(32)", "")),
]

BY_KEY = {t.key: t for t in TABLES}

_PREFIXES = ("tested_", "evalagent_", "eval_", "dataset_")
_SUFFIXES = ("_definition",)

# 少数外键名按约定推不出来，显式登记
_EXPLICIT_FK = {
    ("eval_task", "app_user"): "created_by",
    ("evalagent_change_order", "app_user"): "approver_id",
}


def fk_row(child: str, parent: str) -> int:
    """子表里指向 parent 的外键所在行号；推不出来就退回首个外键、再退回首行。"""
    table = BY_KEY[child]
    names = [n for n, _t, _g in table.fields]
    explicit = _EXPLICIT_FK.get((child, parent))
    if explicit in names:
        return names.index(explicit)
    base = parent
    for pre in _PREFIXES:
        if base.startswith(pre):
            base = base[len(pre):]
    for suf in _SUFFIXES:
        if base.endswith(suf):
            base = base[: -len(suf)]
    for cand in (f"{base}_id", f"{parent}_id"):
        if cand in names:
            return names.index(cand)
    for i, (_n, _t, tag) in enumerate(table.fields):
        if "FK" in tag:
            return i
    return 0


# (源表, 源字段, 目标表, 线型)  —— 全部是 1:N，源端一、目标端多
EDGES: list[tuple[str, str, str, str]] = [
    ("app_user", "id", "eval_task", "solid"),
    ("app_user", "id", "evalagent_change_order", "solid"),
    ("tested_system", "id", "adapter", "solid"),
    ("tested_system", "id", "eval_task", "solid"),
    ("tested_system", "id", "eval_run", "solid"),
    ("tested_system", "id", "report", "solid"),
    ("tested_system", "id", "anomaly_event", "solid"),
    ("adapter", "id", "adapter_probe", "solid"),
    ("adapter", "id", "eval_task", "solid"),
    ("adapter", "id", "eval_run", "solid"),
    ("corpus", "id", "question_source", "solid"),
    ("dataset", "id", "dataset_version", "solid"),
    ("dataset", "id", "dataset_change_log", "solid"),
    ("dataset", "id", "question", "solid"),
    ("dataset_version", "id", "dataset_version_question", "solid"),
    ("dataset_version", "id", "dataset_change_log", "solid"),
    ("dataset_version", "id", "eval_run_dataset", "solid"),
    ("dataset_version", "id", "run_metric", "solid"),
    ("dataset_version", "id", "question_result", "solid"),
    ("dataset_version", "parent_version_id", "dataset_version", "solid"),
    ("question", "id", "dataset_version_question", "solid"),
    ("question", "id", "question_source", "solid"),
    ("question", "id", "question_result", "solid"),
    ("metric_definition", "id", "run_metric", "solid"),
    ("metric_definition", "id", "question_result", "solid"),
    ("metric_definition", "id", "anomaly_event", "solid"),
    ("eval_task", "id", "eval_run", "solid"),
    ("eval_run", "id", "eval_run_dataset", "solid"),
    ("eval_run", "id", "run_log", "solid"),
    ("eval_run", "id", "run_metric", "solid"),
    ("eval_run", "id", "question_result", "solid"),
    ("eval_run", "id", "report_run", "solid"),
    ("eval_run", "id", "anomaly_event", "solid"),
    ("report", "id", "report_run", "solid"),
    ("evalagent_loop", "id", "evalagent_change_order", "solid"),
    ("evalagent_loop", "id", "evalagent_activity", "solid"),
    ("evalagent_loop", "id", "evalagent_archive", "solid"),
    ("evalagent_loop", "id", "eval_run", "dashed"),  # 文档指出的缺口：建议补充关联
]

# ---------------------------------------------------------------- 布局常量
BOX_W = 392
HEAD_H = 40
ROW_H = 22
PAD_B = 6
GAP_X = 120
GAP_Y = 30
MARGIN = 48
HEADER_H = 148
FOOT_H = 150

FONT = '"Microsoft YaHei", "Segoe UI", "PingFang SC", sans-serif'


def col_x(col: int) -> float:
    return MARGIN + col * (BOX_W + GAP_X)


def layout() -> tuple[dict[str, tuple[float, float, float]], float, float]:
    """返回 {表名: (x, y, h)} 与画布尺寸。"""
    pos: dict[str, tuple[float, float, float]] = {}
    columns: dict[int, list[Table]] = {}
    for t in TABLES:
        columns.setdefault(t.col, []).append(t)
    tallest = 0.0
    heights: dict[int, float] = {}
    for col, tables in columns.items():
        h = sum(HEAD_H + len(t.fields) * ROW_H + PAD_B for t in tables) + GAP_Y * (len(tables) - 1)
        heights[col] = h
        tallest = max(tallest, h)
    for col, tables in columns.items():
        y = HEADER_H + (tallest - heights[col]) / 2
        for t in tables:
            h = HEAD_H + len(t.fields) * ROW_H + PAD_B
            pos[t.key] = (col_x(col), y, h)
            y += h + GAP_Y
    width = col_x(max(columns)) + BOX_W + MARGIN
    height = HEADER_H + tallest + MARGIN + FOOT_H
    return pos, width, height


def field_row(table: Table, name: str) -> int:
    for i, (fname, _t, _tag) in enumerate(table.fields):
        if fname == name:
            return i
    raise KeyError(f"{table.key} 没有字段 {name}")


def render_svg() -> str:
    pos, width, height = layout()
    out: list[str] = []
    add = out.append
    add(f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" '
        f'viewBox="0 0 {width:.0f} {height:.0f}" font-family=\'{FONT}\'>')
    add(f'<rect width="100%" height="100%" fill="#f7f8fa"/>')

    # ---------------- 标题
    add(f'<text x="{MARGIN}" y="{MARGIN + 4}" font-size="26" font-weight="700" fill="#111827">'
        'OpenKB-Eval 数据库 ER 图</text>')
    add(f'<text x="{MARGIN}" y="{MARGIN + 30}" font-size="13" fill="#6b7280">'
        f'依据 table_design.docx · 25 张表 · 38 条关联 · PostgreSQL 14+ · 主键 PK / 外键 FK</text>')

    # ---------------- 模块图例
    lx = MARGIN
    for module, (color, cn) in MODULES.items():
        add(f'<rect x="{lx}" y="{MARGIN + 52}" width="11" height="11" rx="2" fill="{color}"/>')
        add(f'<text x="{lx + 17}" y="{MARGIN + 62}" font-size="12" fill="#374151">{escape(cn)}</text>')
        lx += 17 + 12 * len(cn) + 22
    add(f'<text x="{lx}" y="{MARGIN + 62}" font-size="12" fill="#9ca3af">'
        '虚线＝文档指出的待补关联（diagnostic → run）</text>')

    # ---------------- 连边（先画，压在框下面）
    for src, sfield, dst, style in EDGES:
        sx, sy, sh = pos[src]
        dx_, dy, dh = pos[dst]
        srow = field_row(BY_KEY[src], sfield)
        if src == dst:  # 自关联：右侧绕一个回路
            y1 = sy + HEAD_H + srow * ROW_H + ROW_H / 2
            y2 = sy + HEAD_H + field_row(BY_KEY[dst], "id") * ROW_H + ROW_H / 2
            x1 = sx + BOX_W
            bx = x1 + 42
            add(f'<path d="M {x1} {y1} C {bx} {y1}, {bx} {y2}, {x1 + 2} {y2}" fill="none" '
                f'stroke="{BY_KEY[src].color}" stroke-width="1.4" opacity="0.75"/>')
            add(f'<path d="M {x1} {y1 - 5} L {x1} {y1 + 5}" stroke="{BY_KEY[src].color}" stroke-width="1.8"/>')
            add(f'<path d="M {x1 + 2} {y2} l 12 -7 M {x1 + 2} {y2} l 12 0 M {x1 + 2} {y2} l 12 7" '
                f'fill="none" stroke="{BY_KEY[src].color}" stroke-width="1.4" opacity="0.75"/>')
            continue
        y1 = sy + HEAD_H + srow * ROW_H + ROW_H / 2
        y2 = dy + HEAD_H + fk_row(dst, src) * ROW_H + ROW_H / 2
        x1 = sx + BOX_W
        x2 = dx_
        color = BY_KEY[src].color
        dash = ' stroke-dasharray="7 5"' if style == "dashed" else ""
        if style == "dashed":  # 待补关联：从底部绕行，从下方进入目标表
            ybot = HEADER_H + max(y + h for _x, y, h in pos.values()) + 30
            tx = x2 + BOX_W / 2
            ty = dy + dh
            path = (f"M {x1} {y1} L {x1 + 38} {y1} L {x1 + 38} {ybot} "
                    f"L {tx} {ybot} L {tx} {ty}")
            add(f'<path d="{path}" fill="none" stroke="#94a3b8" stroke-width="1.6" '
                f'stroke-linejoin="round"{dash} opacity="0.9"/>')
            add(f'<path d="M {tx} {ty} l -7 10 M {tx} {ty} l 0 10 M {tx} {ty} l 7 10" '
                'fill="none" stroke="#94a3b8" stroke-width="1.4"/>')
            add(f'<text x="{tx + 14}" y="{ty + 24}" font-size="11" fill="#64748b">'
                '建议补充：诊断依据哪次运行</text>')
            continue
        dxv = x2 - x1
        c1 = x1 + max(60, dxv * 0.45)
        c2 = x2 - max(60, dxv * 0.45)
        add(f'<path d="M {x1} {y1} C {c1} {y1}, {c2} {y2}, {x2} {y2}" fill="none" '
            f'stroke="{color}" stroke-width="1.3" opacity="0.55"/>')
        # 源端"一"
        add(f'<path d="M {x1 + 3} {y1 - 5} L {x1 + 3} {y1 + 5}" stroke="{color}" '
            'stroke-width="1.9" opacity="0.85"/>')
        # 目标端"多"（鸦爪）
        add(f'<path d="M {x2} {y2} l -11 -6 M {x2} {y2} l -11 0 M {x2} {y2} l -11 6" '
            f'fill="none" stroke="{color}" stroke-width="1.4" opacity="0.85"/>')

    # ---------------- 表
    for t in TABLES:
        x, y, h = pos[t.key]
        color, cn = MODULES[t.module]
        add(f'<g><rect x="{x}" y="{y}" width="{BOX_W}" height="{h}" rx="7" fill="#ffffff" '
            f'stroke="{color}" stroke-width="1.6"/>')
        add(f'<path d="M {x} {y + 7} a 7 7 0 0 1 7 -7 h {BOX_W - 14} a 7 7 0 0 1 7 7 '
            f'v {HEAD_H - 7} h {-BOX_W} z" fill="{color}" opacity="0.10"/>')
        add(f'<text x="{x + 12}" y="{y + 19}" font-size="13.5" font-weight="700" fill="{color}">'
            f'{escape(t.key)}</text>')
        add(f'<text x="{x + 12}" y="{y + 33}" font-size="10.5" fill="#6b7280">{escape(t.cn)}</text>')
        for i, (fname, ftype, tag) in enumerate(t.fields):
            ry = y + HEAD_H + i * ROW_H
            mid = ry + ROW_H / 2 + 4
            if tag:
                tag_color = color if tag == "PK" else "#b45309"
                add(f'<text x="{x + 12}" y="{mid}" font-size="8.5" font-weight="700" '
                    f'fill="{tag_color}">{escape(tag)}</text>')
            weight = ' font-weight="600"' if "PK" in tag else ""
            add(f'<text x="{x + 52}" y="{mid}" font-size="11.5" fill="#1f2937"{weight}>'
                f'{escape(fname)}</text>')
            add(f'<text x="{x + BOX_W - 12}" y="{mid}" font-size="10" fill="#9ca3af" '
                f'text-anchor="end">{escape(ftype)}</text>')
            if i:
                add(f'<path d="M {x + 1} {ry} H {x + BOX_W - 1}" stroke="#eef0f3" stroke-width="1"/>')
        add('</g>')

    # ---------------- 脚注
    fy = height - FOOT_H + 12
    notes = [
        "读法：源端竖线＝一，目标端鸦爪＝多；连线多数从「一」方主键行连到「多」方外键行（自关联从外键行绕回主键行）。",
        "状态语义红线：探针「不支持」≠ 探针「探测失败」；run_metric 的 unsupported 与 failed 也必须分开记。",
        "文档标注的四处待补：运行快照（适配器配置/能力声明/系统版本）、指标公式版本、探针调用明细、数据集冻结与内容哈希。",
        "EvalAgent 尚未关联 eval_run（图中虚线），诊断依据哪次测评运行无法回溯——这是当前表结构最明显的缺口。",
    ]
    add(f'<text x="{MARGIN}" y="{fy}" font-size="12" font-weight="700" fill="#374151">说明</text>')
    for i, note in enumerate(notes):
        add(f'<text x="{MARGIN}" y="{fy + 20 + i * 20}" font-size="11.5" fill="#6b7280">· {escape(note)}</text>')

    add('</svg>')
    return "\n".join(out)


def render_mermaid() -> str:
    lines = ["```mermaid", "erDiagram"]
    for t in TABLES:
        lines.append(f"  {t.key} {{")
        for fname, ftype, tag in t.fields:
            if not tag:
                continue
            base = ftype.split("(")[0].lower()
            label = "PK" if tag == "PK" else ("FK" if tag == "FK" else "PK")
            lines.append(f"    {base} {fname} {label}")
        lines.append("  }")
    for src, sfield, dst, style in EDGES:
        rel = "}o..o{" if style == "dashed" else "||--o{"
        if style == "dashed":
            note = "待补充：诊断依据哪次运行"
        elif src == dst:
            note = sfield
        else:
            note = BY_KEY[dst].fields[fk_row(dst, src)][0]
        lines.append(f'  {src} {rel} {dst} : "{note}"')
    lines.append("```")
    return "\n".join(lines)


def main() -> int:
    docs = Path("docs")
    docs.mkdir(exist_ok=True)
    svg = render_svg()
    (docs / "database_er.svg").write_text(svg, encoding="utf-8")

    md = [
        "# OpenKB-Eval 数据库 ER 图",
        "",
        "> 依据 `table_design.docx`（25 张表 / 38 条关联）绘制。图形版见 `docs/database_er.svg`、"
        "`docs/database_er.png`；可编辑源见 `docs/database_er.drawio`（draw.io / diagrams.net 双击即开）；"
        "本文件是同一份结构的 Mermaid 源，只保留主键与外键，便于评审与版本管理。",
        "",
        "## 关系读法",
        "",
        "- `||--o{`：左端「一」，右端「多」，与图中「竖线＝一、鸦爪＝多」一致；",
        "- `..` 表示文档指出但尚未建的关系（EvalAgent 诊断依据哪次运行）；",
        "- 完整字段清单见图形版，本文件不重复列非键字段。",
        "",
        "## 主键 / 外键关系",
        "",
        render_mermaid(),
        "",
        "## 表清单",
        "",
        "| 模块 | 表 | 中文 | 字段数 | 键 |",
        "|---|---|---|---|---|",
    ]
    for t in TABLES:
        keys = "、".join(f"{n}({tag})" for n, _ty, tag in t.fields if tag)
        cn = MODULES[t.module][1]
        md.append(f"| {cn} | `{t.key}` | {t.cn} | {len(t.fields)} | {keys} |")
    md += [
        "",
        "## 结构缺口（文档已指出，图中以虚线或脚注标注）",
        "",
        "1. `eval_run` 缺少运行快照：适配器配置、能力声明、被测系统版本、指标规则版本；",
        "2. `metric_definition.formula` 可被覆盖，历史结果无法复现，建议加不可变版本；",
        "3. `question_result` 内嵌请求/响应/证据，缺独立探针调用明细表（重试与清理记录无处安放）；",
        "4. `dataset_version` 缺内容哈希与冻结时间，跨版本复现不严格；",
        "5. `evalagent_loop` 未关联 `eval_run`，诊断循环无法回溯依据的测评批次。",
        "",
    ]
    (docs / "数据库ER图.md").write_text("\n".join(md), encoding="utf-8")

    pos, width, height = layout()
    print(f"SVG: docs/database_er.svg  {width:.0f} x {height:.0f}")
    print(f"MD : docs/数据库ER图.md   表 {len(TABLES)} / 关联 {len(EDGES)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
