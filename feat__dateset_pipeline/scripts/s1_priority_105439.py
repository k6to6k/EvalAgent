# -*- coding: utf-8 -*-
"""105439 任务 3：S1 补源清单按预计可解锁独立链排优先级，给陈宇首批短清单。

数据源：d3_gap_audit_105413.zip 的 s1_sourcing_list.json（37 个缺 A 侧法规）
+ 105439 新发现（消保法语料 doc 56 条缺（八）项原文——K8 链待解锁）。

优先级维度（按预计可解锁独立链降序）：
  1) 被引条号数（每个独立条号≈1 条潜在转致链的上限）；
  2) 引用方数量与规范性（规章引用>指引/案例引用）；
  3) 类型：缺正文（新采集）vs 节选残缺（完整版替换）vs 语料缺行修复。
实际可解锁数以补源后逐链消融为准（105413 经验：转致链约 1/3 通过消融），
清单只给上限估计，不预支。

12 条「有条号但未复核」的弱链维持待核（对账 weak:article-unreviewed，不因
本清单改变状态）。零模型调用。
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

HOME = Path.home()
AUDIT_ZIP = HOME / "maifast/files/projects/PRJ-20261015104315/d3_gap_audit_105413.zip"
OUT_ZIP = HOME / "maifast/files/projects/PRJ-20261015104315/s1_first_batch_105439.zip"

#: 首批短清单（人工判定）：法规名 / 类型 / 被引条款 / 引用出处 / 所需版本 /
#: 预计解锁链上限。引用出处与被引条款来自 s1_sourcing_list.json 实测。
FIRST_BATCH = [
    {
        "doc": "中华人民共和国反恐怖主义法", "type": "缺正文（新采集）",
        "cited_articles": ["第八十六条", "第八十八条", "第九十一条"],
        "cited_by": "铁路实名制管理办法（86/91 条）、铁路安监办法（91 条）、飞行安保"
                    "规则（88 条）等 10 篇引用",
        "version_needed": "2018 修正版全文（86/88/91 条处罚条款完整）",
        "chain_upper_bound": 3,
    },
    {
        "doc": "中华人民共和国邮政法", "type": "缺正文（新采集）",
        "cited_articles": ["第五十二条", "第五十三条", "第二十四条", "第六十一条",
                            "第十一条", "第七十三条"],
        "cited_by": "快递业务经营许可管理办法、快递市场管理办法等 8 篇引用",
        "version_needed": "2015 修正版全文（52/53 条快递许可、73 条罚则完整）",
        "chain_upper_bound": 3,
    },
    {
        "doc": "中华人民共和国消防法", "type": "缺正文（新采集）",
        "cited_articles": ["第五十九条", "第六十五条", "第六十九条", "第六十条"],
        "cited_by": "消防产品监督管理规定、消防监督检查规定、公共娱乐场所消防"
                    "管理规定等 8 篇引用",
        "version_needed": "2021 修正版全文（59/65(2)/69 条处罚条款完整）",
        "chain_upper_bound": 3,
    },
    {
        "doc": "中华人民共和国食品安全法", "type": "缺正文（新采集）",
        "cited_articles": ["第一百三十一条", "第一百三十二条", "第一百二十六条",
                            "第一百二十五条", "第一百二十四条", "第一百二十二条"],
        "cited_by": "网络食品/网络餐饮主体责任规定等 6 篇引用",
        "version_needed": "2021 修正版全文（122-132 条罚则完整）",
        "chain_upper_bound": 2,
    },
    {
        "doc": "中华人民共和国消费者权益保护法", "type": "语料缺行修复（非新采）",
        "cited_articles": ["第五十六条第一款第（八）项"],
        "cited_by": "网络购买商品七日无理由退货暂行办法 30 条（B 侧完好）；"
                    "语料内 doc 56 条清单缺（八）项原文（（七）直接跳（九））",
        "version_needed": "2013 修正版完整正文，或修复该 doc 56 条缺行——"
                          "K8 链（105413 判 keep）已就绪，修复即入规格",
        "chain_upper_bound": 1,
    },
    {
        "doc": "安全生产许可证条例", "type": "节选残缺（完整版替换）",
        "cited_articles": ["（被 5 部许可证实施办法规则性引用，条号随版本）"],
        "cited_by": "危化品/煤矿/非煤矿山/烟花爆竹/民爆 5 部安全生产许可证实施办法",
        "version_needed": "2014 修订完整版（语料内 2878 字 doc 为节选，被引条号缺失）",
        "chain_upper_bound": 2,
    },
    {
        "doc": "医疗保障基金使用监督管理条例", "type": "缺正文（新采集）",
        "cited_articles": ["第三十八条", "第四十一条", "第十五条", "第十九条", "第十七条"],
        "cited_by": "北京市医保局政策文件等 5 篇引用（部分引用方为政务发布页，"
                    "规范性弱于规章）",
        "version_needed": "2021 国务院令第735号全文",
        "chain_upper_bound": 2,
    },
    {
        "doc": "中华人民共和国矿山安全法", "type": "版本核对（非新采）",
        "cited_articles": ["（语料内 1992 版已用于 N10；其余引用随版本）"],
        "cited_by": "语料内已有本体（1992）——本项仅提示：若 S1 补 2009 修订版，"
                    "需同步核对实施条例版本配套",
        "version_needed": "可选：2009 修订版（与实施条例配套核对后替换）",
        "chain_upper_bound": 0,
    },
]


def main() -> None:
    with zipfile.ZipFile(AUDIT_ZIP) as zf:
        s1 = json.loads(zf.read("s1_sourcing_list.json"))
    listed = {e["missing_doc"] for e in s1["list"]}
    residual = {"安全生产许可证条例", "煤矿安全监察行政处罚办法"}  # 节选残缺（residual_docs_note）
    for item in FIRST_BATCH:
        assert item["doc"] in listed or item["doc"] in residual \
            or item["type"].startswith(("语料缺行", "版本核对")), \
            f"首批清单项不在 105413 缺失/残缺清单内: {item['doc']}"
    total_bound = sum(i["chain_upper_bound"] for i in FIRST_BATCH)
    print("S1 首批短清单（按预计可解锁独立链排优先级）")
    for i, item in enumerate(FIRST_BATCH, 1):
        print(f"[{i}] 《{item['doc']}》 {item['type']} | 预计解锁链上限 {item['chain_upper_bound']}")
        print(f"    被引: {item['cited_articles']}")
        print(f"    出处: {item['cited_by'][:80]}")
        print(f"    版本: {item['version_needed'][:80]}")
    print(f"\n首批预计解锁链上限合计 {total_bound}（实际上限以补源后逐链消融为准，"
          "105413 经验约 1/3 通过）")

    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("s1_first_batch.json", json.dumps({
            "to": "陈宇（S1）", "from_demand": 105439,
            "basis": "d3_gap_audit_105413.zip s1_sourcing_list.json（37 项）+105439 K8 语料缺行",
            "note": "首批 8 项按预计可解锁独立链排序；缺正文（新采集）/节选残缺"
                    "（完整版替换）/语料缺行修复 三类已区分；每项含被引条款、引用"
                    "出处与所需版本。剩余 29 项维持原清单待后续批次。",
            "first_batch": FIRST_BATCH,
            "chain_upper_bound_total": total_bound,
        }, ensure_ascii=False, indent=1))
    print(f"清单包: {OUT_ZIP.name} sha256="
          f"{hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()[:16]}…")


if __name__ == "__main__":
    main()
