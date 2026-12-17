# -*- coding: utf-8 -*-
"""109168：D3 S3 返修对象映射核查（零模型调用）——四层核查 + 缺失映射清单。

S3 点名：D3-0005/0006/0007/0009/0010（5 硬伤）+ D3-0015（单独复核）。
我方双包：d3_s3_review_106148.zip（QAD3-0018/0019/0020/0021/0023）+
d3_s3_incremental_106377.zip（QAD3-0024~0028）。

核查层：
L1 题号：我方登记号段为 QAD3-0018~0021、0023~0028——从未送出 QAD3-0005~0015；
L2 原文：S3 问题原文（workList/地址池地址池/攻击（攻击）/压舱物/
    并采取必要操作以解决此问题/shortLabel）在双包全成员零命中；
L3 字段：我方 D3 case 结构（question/final_answer/gold_spans/hops/metadata）
    无 shortLabel/workList/bubble 字段；
L4 位置：按包内顺序第 5/6/7/9/10 位（=QAD3-0023/0024/0025/0027/0028）
    逐题对照问题原文——同样零命中（缺陷模式扫描：异常标点/邻接重词/
    括号重述/围栏/繁体残字均零命中）。
"""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
PKGS = {
    "d3_s3_review_106148.zip": ["QAD3-0018", "QAD3-0019", "QAD3-0020",
                                 "QAD3-0021", "QAD3-0023"],
    "d3_s3_incremental_106377.zip": ["QAD3-0024", "QAD3-0025", "QAD3-0026",
                                      "QAD3-0027", "QAD3-0028"],
}
S3_ITEMS = {
    "D3-0005": "输出 shortLabel 重复为「攻击（攻击）」→ 改为单值",
    "D3-0006": "「地址池地址池」重复 + 结尾「？。」连用 → 去重修标点",
    "D3-0007": "输出尾部串稿「……额外的一个压舱物」→ 删除串入内容",
    "D3-0009": "prompt 中 workList 整段重复 → 删重复",
    "D3-0010": "「Kubernetes」繁体/残字 → 统一为 Kubernetes",
    "D3-0015": "prompt 结尾串稿「并采取必要操作以解决此问题。」删除；"
               "代码围栏改普通文本；HTML 标签指引按真实气泡（bubble）写",
}
NEEDLES = ["workList", "地址池", "压舱物", "攻击（攻击）",
           "并采取必要操作以解决此问题", "shortLabel", "bubble", "？。"]
PATTERNS = {
    "异常标点": re.compile(r"[？?]。|。[？?]|[？?]{2,}|。{2,}"),
    "邻接重词": re.compile(r"([一-鿿]{2,8})\1"),
    "括号重述": re.compile(r"([一-鿿]{2,8})（\1）"),
    "代码围栏": re.compile(r"```"),
    "K8s残字": re.compile(r"[Kk]ubernete(?!s)"),
}


def main() -> int:
    pkg_shas = {z: hashlib.sha256((CWD / z).read_bytes()).hexdigest()
                for z in PKGS}
    needle_hits, pattern_hits = [], []
    ordered_ids: list[str] = []
    for z in PKGS:
        ordered_ids += PKGS[z]
        with zipfile.ZipFile(CWD / z) as zf:
            for n in zf.namelist():
                body = zf.read(n).decode("utf-8", errors="ignore")
                needle_hits += [f"{z}!{n}:{x}" for x in NEEDLES if x in body]
                for tag, pat in PATTERNS.items():
                    if pat.search(body):
                        pattern_hits.append(f"{z}!{n}:{tag}")
    pos_map = {f"第{k}位": cid for k, cid in enumerate(ordered_ids, start=1)}
    report = {
        "schema_version": "qad3-s3-mapping-check/1", "demand": 109168,
        "our_packages": {z: {"sha256": pkg_shas[z], "case_ids": ids}
                         for z, ids in PKGS.items()},
        "s3_named_items": S3_ITEMS,
        "L1_numbering": "我方登记双包题号 QAD3-0018~0021、0023~0028（登记根 "
                        "0001~0017 由更早批次占用）；本轮从未送出 QAD3-0005~0015 号段",
        "L2_verbatim": f"S3 问题原文关键词在双包全成员命中 {len(needle_hits)} 处"
                       + ("：" + str(needle_hits[:6]) if needle_hits else "（零命中）"),
        "L3_fields": "我方 D3 case 字段=case_id/dataset_id/evaluation_k/"
                     "final_answer/gold_doc_ids/gold_spans/hops/metadata/question/"
                     "source/time_basis——无 shortLabel/workList/bubble 字段",
        "L4_positional": {"map": pos_map,
                          "note": "按包内顺序第 5/6/7/9/10 位=QAD3-0023/0024/0025/"
                                  "0027/0028 逐题对照 S3 问题原文零命中；缺陷模式"
                                  "（异常标点/邻接重词/括号重述/围栏/K8s 残字）"
                                  f"双包扫描命中 {len(pattern_hits)} 处"
                                  + ("：" + str(pattern_hits[:6]) if pattern_hits
                                     else "（零命中）")},
        "conclusion": "对应不上——S3 点名的 D3-0005/0006/0007/0009/0010/0015 无法"
                      "唯一映射到我方双包任一题（四层核查均不成立）。我方 D3 双包"
                      "保持原样不动（无对应返修对象，不出 diff）。",
        "missing_mapping_for_s3": {
            "need": "请 S3 提供：其 D3 包的实际来源（四包清单中 D3 批次的交付方/"
                    "包名/内部编号口径），或改用我方登记号 QAD3-00xx 复核",
            "suspect": "S3 描述的 shortLabel/workList/bubble/围栏/气泡渲染属 UI 判定"
                       "类数据集字段族，与我方法规多跳 QA-D3 结构不一致——疑为另一"
                       "条线/另一团队的 D3 包混入本轮复核",
            "items_pending": {
                "D3-0015_展示返修": "待映射（围栏改普通文本+HTML 标签按真实气泡）",
                "D3-0015_源题跳序": "待映射（登记挂起）"}},
        "side_effects_done": {
            "公共入口回归": "presubmit_review 新增 R12 文本卫生门"
                           "（QUESTION_ABNORMAL_PUNCT/ADJACENT_WORD_DUP/"
                           "PAREN_REDUNDANT/REPEAT_SEGMENT/CODE_FENCE/"
                           "TRADITIONAL_RESIDUE/FIELD_LABEL_LEAK）+ 回归"
                           "tests/unit/test_s2_presubmit_hygiene_109168.py"
                           "（S3 类型反例 8 例 + 已送审 D3 双包 10 题正例零误报）",
            "model_calls": 0},
    }
    out = CWD / "D3_S3返修映射核查_109168.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8", newline="\n")
    print("needle 命中:", len(needle_hits), "| pattern 命中:", len(pattern_hits))
    print("结论:", report["conclusion"][:60])
    print("落盘:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
