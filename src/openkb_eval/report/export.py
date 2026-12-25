"""从保存的快照生成 Markdown/PDF；对外包使用独立字段白名单。"""

from __future__ import annotations

from io import BytesIO
from typing import Any
from xml.sax.saxutils import escape

from openkb_eval.report.center import Row, judge_majority


def value(v: Any, unit: str = "") -> str:
    if v is None:
        return "—"
    if unit == "ratio" and type(v) in (float, int):
        return f"{v:.2%}"
    if isinstance(v, list):
        return "；".join(value(x) for x in v) or "无记录"
    if isinstance(v, dict):
        return "，".join(f"{k}={value(x)}" for k, x in v.items()) or "无记录"
    return str(v)


def lines(doc: Row) -> list[str]:
    if doc["type"] == "R6":
        state = {
            "pending_review": "待双审",
            "reviewed": "已有双审通过记录",
            "rejected": "未通过双审",
        }[doc["status"]]
        return [
            "# 客户 A · 知识服务评估",
            f"{state} · 未发布",
            f"统计期 {doc['period_start'][:10]} 至 {doc['period_end'][:10]}（不含结束日）",
            "## 评估结果",
            *[
                f"{m['public_term']}　{m['public_value']}　样本规模 {m['sample_band']}"
                for m in doc["public_summary"]
            ],
            "## 阅读说明",
            "档位按五个百分点向下取整。样本数只显示范围，安全检查不披露具体比率。下载不代表批准发布。",
        ]
    run_map = doc.get("batch_run_ids") or {}

    def run_label(batch_id: Any) -> str:
        run_id = run_map.get(str(batch_id))
        return str(run_id) if run_id else "未关联 RUN"

    out = [
        f"# {doc['title']}",
        f"{doc['tested_system']} / {doc['adapter_id']}　{doc['scope']['track']}　{doc['status']}",
        *(
            [f"来源 RUN {value(doc['source_run_ids'])}"]
            if doc.get("source_run_ids")
            else []
        ),
        f"报告编号 {doc['id']}",
        f"统计期 {doc['period_start']} 至 {doc['period_end']}",
        f"生成于 {doc['generated_at']}",
        doc["summary"],
    ]
    if doc.get("narrative"):
        out.extend(["## 解读", doc["narrative"]["text"] or doc["narrative"]["reason"]])
    if "gate" in doc:
        gate = doc["gate"]
        out.extend(
            [
                "## 门禁判定",
                f"门禁 {gate['status']}　退出码 {gate['exit_code']}",
                gate.get("reason") or "全部通过",
            ]
        )
        for item in gate.get("metric_checks", []):
            out.append(
                f"{item.get('metric_run_id') or item['metric_id']}　{item['status']}　{item.get('reason') or '—'}"
            )
        if gate.get("missing_metric_ids"):
            out.append("缺少分项 " + value(gate["missing_metric_ids"]))
        for item in gate["blocking_reasons"]:
            out.append(f"{item['clause_id']}　{item['reason']}")
    for k, title in [
        ("change_ref", "触发变更"),
        ("before_after", "前后对比"),
        ("reproduction_command", "复测命令"),
        ("phenomenon", "异常现象"),
        ("evidence_chain", "证据链"),
        ("root_causes", "智能体归因"),
        ("suggestions", "建议动作"),
        ("verification_plan", "验证计划"),
        ("verification_result", "复测结果"),
        ("top_degradations", "劣化前三项"),
        ("change_request_refs", "进化提案"),
        ("dataset_change_summary", "评测集变更"),
        ("disclosure_scope", "披露范围"),
    ]:
        if k in doc:
            items = doc[k] if isinstance(doc[k], list) else [doc[k]]
            if (
                k == "evidence_chain"
                and items
                and all(isinstance(item, dict) and set(item) <= {"id", "kind"} for item in items)
            ):
                out.extend(
                    [
                        "## " + title,
                        f"证据 {len(items)} 条；逐题证据见报告 JSON 的 case_links。",
                    ]
                )
                continue
            out.extend(["## " + title, *[value(x) for x in items or ["未提供"]]])
    if "anomalies" in doc:
        out.extend(
            [
                "## 异常分项",
                *[
                    f"{r['name']}　{r['status']}　{r.get('reason') or '见分项'}"
                    for r in doc["anomalies"] or []
                ],
            ]
        )
        if not doc["anomalies"]:
            out.append("没有记录到黄灯、红灯或执行失败。")
    if doc.get("performance"):
        out.append("## 性能观测")
        for key, label in [("query", "问答"), ("retrieve", "检索")]:
            stat = doc["performance"][key]
            decision = (
                "仅观测"
                if stat["exceeded"] is None
                else "超过服务目标"
                if stat["exceeded"]
                else "符合服务目标"
            )
            out.append(
                f"{label}　有效 {stat['count']} 次，剔除冷启动 {stat['cold_starts']} 次，缺耗时 {stat['missing']} 次"
            )
            out.append(
                f"P95 {value(stat['p95_ms'])} ms　上期 {value(stat['previous_ms'])} ms　变化 {value(stat['change_percent'])}%　目标 {value(stat['sla_ms'])} ms　{stat['reason'] or decision}"
            )
    if "business_review" in doc:
        out.append("## 业务指标复盘")
        out.extend(
            [
                f"{r['name']}　{value(r['value'], r['unit'])}　{r['status']}"
                for r in doc["business_review"]
                if r.get("unit") != "events/month"
            ]
            or ["本期缺少业务反馈，无法给出正式业务结论。"]
        )
        for month in doc["incident_months"]:
            amount = f"{month['count']} 起" if month["count"] is not None else "N/A（未提供）"
            out.append(f"{month['month']} 已确认线上安全事件　{amount}")
    active_section = None
    for r in sorted(doc["metric_rows"], key=judge_majority):
        separate = judge_majority(r)
        if active_section != separate:
            out.append("## 裁判判定占比超过 50% 的指标" if separate else "## 指标明细")
            active_section = separate
        comp = r.get("comparison") or {}
        unit = r.get("unit", "")
        ci = r.get("confidence_interval")
        delta = (
            f"{comp['delta_pp']:+.1f} 个百分点"
            if "delta_pp" in comp
            else value(comp.get("delta") if comp.get("comparable") else comp.get("reason"))
        )
        out.extend(
            [
                f"### {r['name']}　{value(r.get('value'), unit)}　{r['status']} / {r.get('record_kind')}",
                f"分项 {r.get('metric_run_id')}　有效样本 {r['sample']['valid_count']}　目标 {value(r.get('target'))}",
                f"统计区间 {value(ci)}　上期 {value(comp.get('previous_value'), unit)}　变化 {delta}",
                f"题库 {value(r['datasets'])}　上期题库 {value(comp.get('previous_datasets'))}",
                f"来源 {run_label(r.get('batch_id'))}　证据 {len(r.get('evidence_refs', []))} 条",
            ]
        )
        if r.get("reason"):
            out.append(r["reason"])
        provenance = r.get("provenance") or {}
        if provenance.get("calibration_status"):
            out.append(provenance["calibration_status"])
        if provenance.get("refusal_rule_version"):
            out.append("拒答规则版本 " + value(provenance["refusal_rule_version"]))
        if any(
            provenance.get(k) is not None
            for k in (
                "judge_case_share",
                "judge_entity_share",
                "judge_versions",
                "judge_participation",
            )
        ):
            out.append(
                "裁判版本 "
                + value(provenance.get("judge_versions"))
                + "　提示词版本 "
                + value(provenance.get("prompt_versions"))
                + "　参与比例 "
                + value(
                    provenance.get("judge_entity_share", provenance.get("judge_case_share")),
                    "ratio",
                )
            )
    for r in doc.get("missing_metrics", []):
        out.append(f"{r['name']}　N/A　{r['reason']}")
    if "trends" in doc:
        for separate in (False, True):
            selected = [
                r for r in doc["trends"] if bool(r.get("separate_judge_section")) == separate
            ]
            if not selected:
                continue
            out.append("## 年内记录（裁判判定占比超过 50%）" if separate else "## 年内记录")
            for point in selected:
                marker = "　趋势断点" if point.get("trend_break") else ""
                out.append(
                    f"{point['finished_at']}　{point['metric_id']}　{value(point['value'])}　{point['status']}　{point['record_kind']}　{run_label(point.get('batch_id'))}{marker}"
                )
    appendix = doc["appendices"]
    missing = appendix.get("metadata_missing") or []
    changelog_missing = any(str(x.get("field")) == "changelog" for x in missing)
    if appendix.get("missing_dataset_records") and not appendix.get("dataset_records"):
        out.append("题库元数据未交付，不能据此判断是否有版本变更。")
    if appendix.get("dataset_records"):
        out.append("## 题库版本与变更")
        for item in appendix["dataset_records"]:
            out.append(
                f"{item['dataset_id']}　{item['version']}　标注一致性 κ {value(item['iaa_kappa'])}"
            )
        for item in appendix["refresh_by_dataset"]:
            out.append(
                f"{item['dataset_id']}　替换 {item['replaced']} 题　换题比例 {item['reason'] or value(item['ratio'], 'ratio')}"
            )
            if item["monthly_limit_exceeded"]:
                out.append("数据事故：本月换题比例超过 20% 上限。")
        if appendix.get("missing_dataset_records"):
            out.append(
                "变更统计仅含已交付版本，缺少元数据：" + value(appendix["missing_dataset_records"])
            )
        if changelog_missing:
            out.append("题库变更记录未提供，新增/退役/修订统计不输出。")
        else:
            totals = appendix["change_totals"]
            out.append(
                f"新增 {totals['added']} 题，退役 {totals['retired']} 题，修订 {totals['revised']} 题"
            )
    if missing:
        out.append("## 报告材料完整性")
        for item in missing:
            if item.get("dataset_id"):
                out.append(
                    f"题库 {item.get('dataset_id')} 版本 {item.get('version')} "
                    f"未提供 {item.get('field')}"
                )
            elif item.get("tested_system"):
                out.append(
                    f"系统 {item.get('tested_system')} / {item.get('adapter_id')} "
                    f"未提供 {item.get('field')}"
                )
            else:
                out.append(str(item))
    out.extend(
        [
            "## 口径与来源",
            doc["methodology"]["statement"],
            *(
                ["置信度降级，受影响的结果不得作为正式结论。"]
                if doc["methodology"].get("confidence_degraded")
                else []
            ),
            *[f"锚定集 {value(item)}" for item in doc["methodology"].get("calibration", [])],
            doc["appendices"]["baseline_reference"],
            f"标注一致性 κ {value(doc['methodology'].get('iaa_kappa'))}　裁判状态 {value(doc['methodology']['judge_health'])}",
            f"换题比例 {value(doc['appendices']['refresh_ratio'], 'ratio')}",
            f"数据集变更 {value(doc['appendices']['changelog'])}",
            "逐题证据可按报告编号查询详情中的 case_links。",
            "任务 " + value(doc["source_task_ids"]),
            "来源 RUN " + value(doc.get("source_run_ids") or "未关联 RUN"),
        ]
    )
    return out


def render(doc: Row, fmt: str) -> bytes:
    text = lines(doc)
    if fmt == "markdown":
        return ("\n\n".join(escape(t) for t in text) + "\n").encode()
    if fmt != "pdf":
        raise ValueError("格式仅支持 markdown 和 pdf")
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    data = BytesIO()
    styles = [
        ParagraphStyle(
            str(i),
            fontName="STSong-Light",
            fontSize=size,
            leading=size * 1.5,
            spaceBefore=10 if i else 2,
            wordWrap="CJK",
            textColor="#163954" if i else "#253648",
            keepWithNext=bool(i),
        )
        for i, size in enumerate([10, 18, 14, 12])
    ]
    story = []
    for line in text:
        level = min(3, len(line) - len(line.lstrip("#")))
        story.append(Paragraph(escape(line[level:].strip()), styles[level]))
    SimpleDocTemplate(
        data, title=doc["title"], leftMargin=40, rightMargin=40, topMargin=40, bottomMargin=40
    ).build(story)
    return data.getvalue()
