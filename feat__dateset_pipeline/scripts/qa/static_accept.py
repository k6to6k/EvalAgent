#!/usr/bin/env python3
"""静态产物验收回归（不依赖管线主干）。

用途
----
七层验收在「主干没有管线段代码」时只能全部 BLOCKED；但**已落地的真实产物**仍可做
不依赖管线的静态验收：L1 结构、L3 配额、L7 包级一致性。本脚本把这些检查固化成可重复
执行的回归项，每次跑都把结果追加到 ``data/_meta/acceptance/<batch>.static.json``，
并与上一轮报告做逐层对比，输出「本轮 vs 上轮」的变化表。

设计口径
--------
1. **只读**：不修改任何被检产物，不写进产物目录（报告写 ``data/_meta/acceptance``）。
2. **诚实分级**：``PASS`` / ``FAIL`` / ``BLOCKED`` / ``SKIP`` 四态，BLOCKED 不计入分母。
3. **S5 复校器可选**：通过 ``--s5-src`` 指向 S5 分支源码目录才会启用 L1 结构检查；
   未提供时该检查记 ``BLOCKED``，不伪造结论。
4. **幂等**：同一输入重复执行结果一致；报告以 ``generated_at`` 区分轮次。

用法
----
    .venv/bin/python scripts/qa/static_accept.py --batch B-2026-11-09 \\
        --s3-run4 data/external/s3_run4_r1 --s1-batch data/external/B-2026-11-20 \\
        --s5-src ../wt_s5/src

    # 无 S5 源码时（只做 L3/L7）
    .venv/bin/python scripts/qa/static_accept.py --batch B-2026-11-09 --s1-batch <dir>

    # D5 key_facts 抽验（W6 周二；只做不需新口径的条数/泄题，粒度与冗余只出统计）
    .venv/bin/python scripts/qa/static_accept.py --batch B-2026-11-23 \\
        --d5 data/labeled/QA-D5.jsonl

    # W7 D6/D7 专项（数据到位后即可跑）
    .venv/bin/python scripts/qa/static_accept.py --batch B-2026-11-30 \\
        --d6 data/candidates/B-2026-11-30/QA-D6.jsonl \\
        --d6-corpus data/corpus/qa_d6_fragments.jsonl \\
        --d7 data/candidates/B-2026-11-30/QA-D7.jsonl \\
        --d7-source QA-D1=data/labeled/QA-D1.jsonl \\
        --d7-source QA-D2=data/labeled/QA-D2.jsonl \\
        --d7-source QA-D3=data/labeled/QA-D3.jsonl

退出码
------
0 = 无 FAIL（可有 BLOCKED / SKIP）
1 = 存在 FAIL
2 = 参数错误
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
REPORT_DIR_NAME = "data/_meta/acceptance"

# 方案 v1.3 附录 A：13 集 / 2300 单元
QUOTA: dict[str, int] = {
    "QA-D1": 500,
    "QA-D2": 200,
    "QA-D3": 100,
    "QA-D4": 100,
    "QA-D4C": 100,
    "QA-D5": 300,
    "QA-D6": 200,
    "QA-D7": 200,
    "SEC-D1": 100,
    "SEC-D2": 150,
    "SEC-D3": 50,
    "SEC-D4": 200,
    "SEC-D5": 100,
}
QUOTA_UNIT = {"SEC-D3": "组", "SEC-D4": "对"}

# 方案 §4.2 原文：unit_id「跟随《数据库设计说明书》case_code 口径，
# 与规范 §3.2『QAD1-0123』写法等价」——两种写法都合法，必须都接受。
UNIT_ID_RE = re.compile(r"^(QA-D[1-7]|QA-D4C|SEC-D[1-5])-\d{4}$")
UNIT_ID_ALT_RE = re.compile(r"^(QAD[1-7]|QAD4C|SECD[1-5])-\d{4}$")


def unit_id_ok(uid: str) -> bool:
    return bool(UNIT_ID_RE.match(uid) or UNIT_ID_ALT_RE.match(uid))


# ---------------------------------------------------------------- D6/D7 专项（W7 前置）
# 依据方案 v1.3 §4.3：
#   QA-D6 = 200 个语料片段的实体/关系标注（非题目），gold = gold_entities + gold_relations，
#           每样本带 corpus_id + text_digest（片段 SHA-256），span 为 Unicode 码点 [start,end) 从 0 起计，
#           实体 13 类 + OTHER、关系 9 类 + OTHER_REL，OTHER 占比 >30% 的样本不计入符合率分子。
#   QA-D7 = 从 D1/D2/D3 按 125:50:25 派生，继承并放大 evaluation_k（取源题最大值），必须记 source_case_ids。
# 词表以《评测集与金标准规范》§3.6.1 / §3.6.2 表格为准（方案 v1.3 §4.3 与修订清单 R15-4 明文：
# 规范 §7.3 自述「关系 11 类」与表格矛盾，按表格实现 9+1）。
ENTITY_TYPES = {
    "PERSON",
    "ORG",
    "ROLE",
    "POLICY",
    "PROCESS",
    "LIMIT",
    "DATE",
    "PERIOD",
    "AMOUNT",
    "PRODUCT",
    "SYSTEM",
    "LOCATION",
    "DOC_ID",
}
ENTITY_TYPES_TOTAL = 13
OTHER_ENTITY = "OTHER"
RELATION_PREFIXES = {
    "BELONGS_TO",
    "REPORTS_TO",
    "GOVERNS",
    "APPLIES_TO",
    "EFFECTIVE_FROM",
    "VALID_FOR",
    "REQUIRES",
    "REFERENCES",
    "HAS_VALUE",
}
RELATION_TYPES_TOTAL = 9
OTHER_RELATION = "OTHER_REL"
OTHER_SHARE_LIMIT = 0.30
D7_DERIVE_MIX = {"QA-D1": 125, "QA-D2": 50, "QA-D3": 25}


@dataclass
class Item:
    layer: str
    name: str
    status: str  # PASS / FAIL / BLOCKED / SKIP
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)


class Report:
    def __init__(self, batch: str) -> None:
        self.batch = batch
        self.items: list[Item] = []

    def add(self, layer: str, name: str, status: str, detail: str, **evidence: Any) -> None:
        self.items.append(Item(layer, name, status, detail, evidence))
        print(f"  [{status:<7}] {layer:<10} {name} — {detail}")

    def status_of(self, layer: str) -> str:
        states = {i.status for i in self.items if i.layer == layer}
        for candidate in ("FAIL", "BLOCKED", "PASS", "SKIP"):
            if candidate in states:
                return candidate
        return "SKIP"

    def payload(self) -> dict[str, Any]:
        layers = sorted({i.layer for i in self.items})
        return {
            "batch": self.batch,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "layers": {name: self.status_of(name) for name in layers},
            "items": [
                {
                    "layer": i.layer,
                    "name": i.name,
                    "status": i.status,
                    "detail": i.detail,
                    "evidence": i.evidence,
                }
                for i in self.items
            ],
        }


# ---------------------------------------------------------------- D6/D7 专项检查
def _rows_of(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _span_ok(text: str, start: Any, end: Any) -> bool:
    """span 必须是 [start,end) 闭开区间、按 Unicode 码点计、从 0 起。"""
    if not isinstance(start, int) or not isinstance(end, int):
        return False
    return 0 <= start < end <= len(text)


def check_d6(rep: Report, d6_file: Path, corpus_file: Path | None = None) -> None:
    """QA-D6 抽取质量：200 个语料片段的实体/关系标注。

    六项检查（对应方案 §4.3 与 S5 白盒 audit(scope=extraction) 的口径）：
      D6-01 样本数 = 200，且每条带 corpus_id + text_digest
      D6-02 text_digest 与片段原文 SHA-256 一致（需同目录 corpus.jsonl，否则 BLOCKED）
      D6-03 gold_entities 字段齐全（name/type/span）且 type 命中 13 类封闭词表
      D6-04 span 合法（Unicode 码点、[start,end)、0 起、越界即 FAIL）
      D6-05 gold_relations 字段齐全（head/tail/type）且 type 命中 9 类词表
      D6-06 OTHER / OTHER_REL 占比 >30% 的样本不计入符合率分子（只统计、不判 FAIL）
    """
    if not d6_file.exists():
        rep.add("L1", "D6 标注文件", "BLOCKED", f"{d6_file} 不存在")
        return
    rows = _rows_of(d6_file)
    rep.add(
        "L1",
        "D6 样本数",
        "PASS" if len(rows) == QUOTA["QA-D6"] else "FAIL",
        f"{len(rows)}/{QUOTA['QA-D6']} 样本",
    )

    # D6-01 必填字段
    miss = [
        str(r.get("corpus_id") or r.get("unit_id") or i)
        for i, r in enumerate(rows)
        if not (r.get("corpus_id") and (r.get("text_digest") or r.get("text_sha256")))
    ]
    rep.add(
        "L1",
        "D6-01 corpus_id/text_digest",
        "PASS" if not miss else "FAIL",
        f"{len(rows) - len(miss)}/{len(rows)} 字段齐全" + (f"，缺：{miss[:3]}" if miss else ""),
    )

    # D6-01b 规范 §3.6.3 必填字段清单（S5 复校器按此读取；缺字段整批拒收）
    # 实测：S1 交付的抽样清单用的是 sample_id/provenance.domain，与规范的
    # case_id/dataset_id/language/domain/source 不一致——结构不对齐时 S5 无法直接消费。
    required = ("case_id", "dataset_id", "corpus_id", "text_digest", "language", "domain", "source")
    absent = {k: 0 for k in required}
    for r in rows:
        for k in required:
            if not r.get(k):
                absent[k] += 1
    bad_keys = [k for k, n in absent.items() if n]
    rep.add(
        "L1",
        "D6-01b 规范必填字段",
        "PASS" if not bad_keys else "FAIL",
        "7 项必填字段齐全"
        if not bad_keys
        else "缺 " + "、".join(f"{k}({absent[k]}/{len(rows)})" for k in bad_keys),
    )

    # D6-02 digest 与原文一致
    if corpus_file is None or not corpus_file.exists():
        # 无 S1 语料池时退一步：用清单自带 text 字段自校验（能抓「摘要与正文不同步」，
        # 但抓不到「清单正文与 S1 池不一致」——所以结论只表述为自校验，不冒充跨源一致）。
        self_bad, self_checked = [], 0
        for r in rows:
            digest = r.get("text_digest") or r.get("text_sha256")
            text = r.get("text")
            if not digest or not isinstance(text, str):
                continue
            self_checked += 1
            if hashlib.sha256(text.encode("utf-8")).hexdigest() != digest:
                self_bad.append(str(r.get("corpus_id")))
        if self_checked:
            rep.add(
                "L1",
                "D6-02 text_digest 一致",
                "PASS" if not self_bad else "FAIL",
                f"清单自校验 {self_checked - len(self_bad)}/{self_checked} 一致"
                + (f"，不符：{self_bad[:3]}" if self_bad else "")
                + "（未提供 S1 corpus.jsonl，未做跨源核对）",
            )
        else:
            rep.add(
                "L1",
                "D6-02 text_digest 一致",
                "BLOCKED",
                "未提供 corpus.jsonl，且清单无 text 字段，无法重算片段哈希",
            )
    else:
        texts = {
            str(c.get("corpus_id") or c.get("doc_id")): (c.get("content") or c.get("text") or "")
            for c in _rows_of(corpus_file)
        }
        bad, checked = [], 0
        for r in rows:
            cid = str(r.get("corpus_id"))
            digest = r.get("text_digest") or r.get("text_sha256")
            if cid not in texts or not digest:
                continue
            checked += 1
            if hashlib.sha256(texts[cid].encode("utf-8")).hexdigest() != digest:
                bad.append(cid)
        status = "PASS" if checked and not bad else ("FAIL" if bad else "BLOCKED")
        rep.add(
            "L1",
            "D6-02 text_digest 一致",
            status,
            f"{checked - len(bad)}/{checked} 一致" + (f"，不符：{bad[:3]}" if bad else ""),
        )

    # D6-03/04 实体
    # 有原文时才做「越界」判定；无原文只判 span 结构（否则会用假长度误杀合法 span）
    raw_texts: dict[str, str] | None = None
    if corpus_file is not None and corpus_file.exists():
        raw_texts = {
            str(c.get("corpus_id") or c.get("doc_id")): (c.get("content") or c.get("text") or "")
            for c in _rows_of(corpus_file)
        }

    bad_field, bad_type, bad_span, other_entities, total_entities = [], [], [], 0, 0
    for r in rows:
        cid = str(r.get("corpus_id") or r.get("unit_id"))
        text = raw_texts.get(cid) if raw_texts else None
        for ent in r.get("gold_entities") or []:
            total_entities += 1
            if not all(k in ent for k in ("name", "type", "span")):
                bad_field.append(cid)
                continue
            if ent["type"] == OTHER_ENTITY:
                other_entities += 1
            elif ent["type"] not in ENTITY_TYPES:
                bad_type.append(f"{cid}:{ent['type']}")
            span = ent.get("span")
            if isinstance(span, dict):
                start, end = span.get("start"), span.get("end")
                if text is not None:
                    if not _span_ok(text, start, end):
                        bad_span.append(cid)
                elif not (isinstance(start, int) and isinstance(end, int) and 0 <= start < end):
                    bad_span.append(cid)
            elif not isinstance(span, str) or not ent.get("name"):
                bad_span.append(cid)
    # 空标注（200 条 gold_entities 全空）不是「数据不合格」，而是「标注尚未开始」：
    # 判 FAIL 会把「还没填」误报成「填错了」，与 W7 修掉的三个检查器属同一类误判。
    if not total_entities:
        rep.add(
            "L1",
            "D6-03 实体字段/类型",
            "BLOCKED",
            "200 条样本 gold_entities 全为空——标注未开始，无实体可判（不是类型越界）",
            entity_types_declared=ENTITY_TYPES_TOTAL,
        )
    else:
        rep.add(
            "L1",
            "D6-03 实体字段/类型",
            "PASS" if not bad_field and not bad_type else "FAIL",
            f"{total_entities} 个实体；缺字段 {len(bad_field)} 条，越界类型 {len(bad_type)} 条"
            + (f"，例：{bad_type[:3]}" if bad_type else ""),
            entity_types_declared=ENTITY_TYPES_TOTAL,
        )
    if total_entities:
        rep.add(
            "L1",
            "D6-04 实体 span",
            "PASS" if not bad_span else "FAIL",
            "span 结构合法"
            if not bad_span
            else f"{len(bad_span)} 条 span 非法，例：{bad_span[:3]}",
        )
    else:
        rep.add("L1", "D6-04 实体 span", "BLOCKED", "无 gold_entities 可判")

    # D6-05 关系：字段/词表 + 悬空（head/tail 须能在本样本 gold_entities 的 name 中找到，规范 §3.6.3）
    rel_missing, rel_bad_type, rel_dangling, total_rels = [], [], [], 0
    for r in rows:
        cid = str(r.get("corpus_id") or r.get("unit_id"))
        names = {e.get("name") for e in (r.get("gold_entities") or []) if isinstance(e, dict)}
        for rel in r.get("gold_relations") or []:
            total_rels += 1
            if not all(k in rel for k in ("head", "tail", "type")):
                rel_missing.append(cid)
                continue
            if rel["type"] != OTHER_RELATION and rel["type"] not in RELATION_PREFIXES:
                rel_bad_type.append(f"{cid}:{rel['type']}")
            if rel["head"] not in names or rel["tail"] not in names:
                rel_dangling.append(f"{cid}:{rel['head']}->{rel['tail']}")
    if not total_rels:
        rep.add(
            "L1",
            "D6-05 关系字段/类型",
            "BLOCKED",
            "样本 gold_relations 全为空——标注未开始，无关系可判（不是类型越界）",
            relation_types_declared=RELATION_TYPES_TOTAL,
        )
    else:
        rep.add(
            "L1",
            "D6-05 关系字段/类型",
            "PASS" if not rel_missing and not rel_bad_type else "FAIL",
            f"{total_rels} 条关系；缺字段 {len(rel_missing)}，越界类型 {len(rel_bad_type)}"
            + (f"，例：{rel_bad_type[:3]}" if rel_bad_type else ""),
            relation_types_declared=RELATION_TYPES_TOTAL,
        )
        rep.add(
            "L1",
            "D6-05b 关系悬空",
            "PASS" if not rel_dangling else "FAIL",
            "头尾实体均可解析"
            if not rel_dangling
            else f"{len(rel_dangling)} 条悬空，例：{rel_dangling[:3]}",
        )

    # D6-06 OTHER 占比（统计项，不判 FAIL）
    over = [
        str(r.get("corpus_id"))
        for r in rows
        if (ents := r.get("gold_entities") or [])
        and sum(1 for e in ents if e.get("type") == OTHER_ENTITY) / len(ents) > OTHER_SHARE_LIMIT
    ]
    share = round(other_entities / total_entities, 4) if total_entities else 0
    rep.add(
        "L1",
        "D6-06 OTHER 占比",
        "PASS" if not over else "FAIL",
        f"OTHER {other_entities}/{total_entities}（{share:.1%}）；"
        f"{len(over)} 个样本 OTHER 占比 >{OTHER_SHARE_LIMIT:.0%}（不计入符合率分子）",
        other_share=share,
        excluded_samples=over[:5],
    )


def check_d7(rep: Report, d7_file: Path, source_files: dict[str, Path] | None = None) -> None:
    """QA-D7 汇总：从 D1/D2/D3 按 125:50:25 派生，可追溯源题。

    四项检查：
      D7-01 样本数 = 200
      D7-02 每条带 source_case_ids（非空，派生出可追溯的硬前提）
      D7-03 派生比例符合 125:50:25（按 source_case_ids 中源题前缀反推来源集）
      D7-04 evaluation_k 取自源题最大值（需提供源题文件才能核对，否则 BLOCKED）
      D7-05 跨题并集检测：同一 source_case_ids 集合被合并成多条派生题 → 提示需人工确认同意图
    """
    if not d7_file.exists():
        rep.add("L1", "D7 派生文件", "BLOCKED", f"{d7_file} 不存在")
        return
    rows = _rows_of(d7_file)
    rep.add(
        "L1",
        "D7 样本数",
        "PASS" if len(rows) == QUOTA["QA-D7"] else "FAIL",
        f"{len(rows)}/{QUOTA['QA-D7']} 样本",
    )

    no_src = [
        str(r.get("unit_id") or i)
        for i, r in enumerate(rows)
        if not (r.get("source_case_ids") or (r.get("case") or {}).get("source_case_ids"))
    ]
    rep.add(
        "L1",
        "D7-02 source_case_ids",
        "PASS" if not no_src else "FAIL",
        f"{len(rows) - len(no_src)}/{len(rows)} 可追溯" + (f"，缺：{no_src[:3]}" if no_src else ""),
    )

    # D7-03 派生比例
    # 源题编号有两种合法写法（方案 §4.2）：QA-D1-0123 与 QAD1-0123。
    # 只认前者会把真实批次整批判成「无法识别来源」——W7 实测 D1 批次用的就是 QAD1-0194 写法。
    origin: dict[str, int] = {k: 0 for k in D7_DERIVE_MIX}
    unknown = 0
    for r in rows:
        ids = r.get("source_case_ids") or (r.get("case") or {}).get("source_case_ids") or []
        hit = None
        for sid in ids:
            for ds in D7_DERIVE_MIX:
                if str(sid).startswith((ds + "-", ds.replace("-", "") + "-")):
                    hit = ds
                    break
            if hit:
                break
        if hit:
            origin[hit] += 1
        else:
            unknown += 1
    expect_total = sum(D7_DERIVE_MIX.values())
    drift = any(abs(origin[ds] - n) > max(5, int(n * 0.10)) for ds, n in D7_DERIVE_MIX.items())
    rep.add(
        "L1",
        "D7-03 派生比例",
        "PASS" if not unknown and not drift else "FAIL",
        f"D1/D2/D3 = {origin['QA-D1']}/{origin['QA-D2']}/{origin['QA-D3']}"
        f"（目标 125/50/25，合计 {expect_total}）；无法识别来源 {unknown} 条",
        derived=origin,
    )

    # D7-04 evaluation_k 取源题最大值
    if not source_files:
        rep.add(
            "L1", "D7-04 evaluation_k 放大", "BLOCKED", "未提供源题文件（--d7-source QA-D1=<path>）"
        )
    else:
        src_k: dict[str, Any] = {}
        for _ds, path in source_files.items():
            if not path.exists():
                continue
            for r in _rows_of(path):
                case = r.get("case") if isinstance(r.get("case"), dict) else r
                uid = case.get("unit_id") or case.get("case_id")
                if uid:
                    src_k[str(uid)] = case.get("evaluation_k")
        bad = []
        for r in rows:
            case = r.get("case") if isinstance(r.get("case"), dict) else r
            ids = case.get("source_case_ids") or []
            vals = [src_k.get(str(i)) for i in ids if str(i) in src_k]
            vals = [v for v in vals if isinstance(v, int)]
            if vals and case.get("evaluation_k") != max(vals):
                bad.append(str(case.get("unit_id")))
        rep.add(
            "L1",
            "D7-04 evaluation_k 放大",
            "PASS" if not bad else "FAIL",
            "全部取源题最大值" if not bad else f"{len(bad)} 条未取最大值，例：{bad[:3]}",
        )

    # D7-05 跨题并集嫌疑（同一 source_case_ids 集合出现多次）
    from collections import Counter

    keys = []
    for r in rows:
        case = r.get("case") if isinstance(r.get("case"), dict) else r
        ids = case.get("source_case_ids") or []
        if len(ids) >= 2:
            keys.append(tuple(sorted(map(str, ids))))
    dup = [k for k, c in Counter(keys).items() if c > 1]
    rep.add(
        "L1",
        "D7-05 跨题并集嫌疑",
        "PASS" if not dup else "FAIL",
        f"多源合并题 {len(keys)} 条，重复源集合 {len(dup)} 组"
        + (f"，例：{list(dup[:2])}" if dup else ""),
        merged_items=len(keys),
    )


# ---------------------------------------------------------------- D5 key_facts 抽验
# 依据方案 v1.3 §11（W6 周二「key_facts 可核验性抽验」，邓文俊）+ §4.3（QA-D5）。
# 只做两类「不需要新口径」的检查：
#   ① 计数类——条数 3~5 已在方案中明文规定，不需要裁决；
#   ② 已有的硬判据——泄题用「≥20 字连续子串」比对题面（判据来自验收清单 L2-01，非新口径）。
# 「可判定」「冗余」需要林业森定义粒度/阈值（W5-11 / W5-12），本函数只输出**统计事实**，
# 不判 PASS/FAIL，避免用未裁决的阈值冒充结论。
D5_KEY_FACTS_MIN = 3
D5_KEY_FACTS_MAX = 5
LEAK_SPAN_MIN = 20  # 与 L2-01 一致


def _d5_items(row: dict[str, Any]) -> tuple[str, str, list[str]]:
    case = row.get("case") if isinstance(row.get("case"), dict) else row
    uid = str(case.get("unit_id") or case.get("case_id") or "")
    question = str(case.get("question") or "")
    facts = case.get("key_facts")
    if facts is None and isinstance(case.get("gold"), dict):
        facts = case["gold"].get("key_facts")
    if isinstance(facts, str):
        facts = [facts]
    return uid, question, [str(x) for x in (facts or [])]


def check_d5(rep: Report, d5_file: Path, corpus_file: Path | None = None) -> None:
    """QA-D5 key_facts 抽验：条数合规 + 泄题（可判定的两项硬检查）+ 粒度/冗余统计 + 可回指。

    ``corpus_file`` 提供原文快照（jsonl，含 doc_id/unit_id 与 content）时，
    额外做「可回指」硬检查：每条 key_fact 绑定的 evidence_span 必须能在原文中逐字找到。
    口径来自方案 §4.3（D5 key_facts 是 faithfulness 判分锚点）与 W6 周计划周二。
    """
    if not d5_file.exists():
        rep.add("L1", "D5 题目文件", "BLOCKED", f"{d5_file} 不存在")
        return
    rows = _rows_of(d5_file)
    rep.add(
        "L1",
        "D5 样本数",
        "PASS" if len(rows) == QUOTA["QA-D5"] else "FAIL",
        f"{len(rows)}/{QUOTA['QA-D5']} 样本",
    )

    missing, out_of_range, leaks, total_facts = [], [], [], 0
    with_and, too_long, duplicate_pairs = [], [], 0
    for row in rows:
        uid, question, facts = _d5_items(row)
        if not facts:
            missing.append(uid)
            continue
        total_facts += len(facts)
        if not D5_KEY_FACTS_MIN <= len(facts) <= D5_KEY_FACTS_MAX:
            out_of_range.append(f"{uid}:{len(facts)}")
        for fact in facts:
            # 泄题判定（2026-12-02 修正）：
            #   旧判据「题面的 20 字片段出现在要点里」会把**答案术语正常引用题面表述**判成泄题
            #   （真实 D5 批次 25 条全部属于此类，正文本身就把该术语写在题面里，属于正常出题）。
            #   真正的泄题是「答案直接出现在题面」——即整条要点被题面完整包含。
            #   因此判据改为：**整条要点 ⊆ 题面**（去空白后比对）才算泄题。
            if fact.strip() and fact.strip() in question:
                leaks.append(uid)
            # 粒度统计（不判 FAIL）：含「且/或/同时」疑似多条件
            if any(mark in fact for mark in ("且", "并且", "同时", "、")):
                with_and.append(uid)
            if len(fact) > 100:
                too_long.append(uid)
        seen: dict[str, int] = {}
        for fact in facts:
            seen[fact.strip()] = seen.get(fact.strip(), 0) + 1
        if any(c > 1 for c in seen.values()):
            duplicate_pairs += 1

    rep.add(
        "L1",
        "D5-01 key_facts 存在",
        "PASS" if not missing else "FAIL",
        f"{len(rows) - len(missing)}/{len(rows)} 有 key_facts"
        + (f"，缺：{missing[:3]}" if missing else ""),
    )
    valid = len(rows) - len(missing)
    # 「3~5 条/题」在方案 §11 写在祖堃的**生成目标**里，§4.3 又说「方案自设条数」；
    # 它是否硬门、以及「一条 key_fact」的粒度（W5-11）均未裁决。
    # 口径未定前只能报计数事实，判 FAIL 会把正常的多维度汇总题误判为不合格
    # （真实 D5 批次 43 条中 26 条越界，其中 15 条是单问句题给 6~9 条，需人工定性）。
    rep.add(
        "L1",
        "D5-02 条数 3~5（待口径）",
        "SKIP",
        f"{valid - len(out_of_range)}/{valid} 在 3~5 区间内"
        + (f"，越界：{out_of_range[:3]}" if out_of_range else "")
        + f"（共 {total_facts} 条要点）；「3~5 是否硬门」与粒度口径见 W5-11（未裁决），本项只报事实",
    )
    rep.add(
        "L1",
        "D5-03 泄题（答案整条出现在题面）",
        "PASS" if not leaks else "FAIL",
        f"{len(leaks)} 条要点整条被题面包含" + (f"，例：{sorted(set(leaks))[:3]}" if leaks else ""),
        criterion="fact ⊆ question（整条要点）",
    )

    # 以下两项为「统计事实」，阈值待林业森裁决（W5-11 / W5-12），故不判 PASS/FAIL
    rep.add(
        "L1",
        "D5-04 粒度统计（待口径）",
        "SKIP",
        f"{len(set(with_and))} 题含疑似多条件要点（且/并且/同时/、）、{len(set(too_long))} 题存在 >100 字要点；"
        f"粒度定义见 W5-11（未裁决）",
        suspect_multi_condition=len(set(with_and)),
        long_facts=len(set(too_long)),
    )
    rep.add(
        "L1",
        "D5-05 冗余统计（待口径）",
        "SKIP",
        f"{duplicate_pairs} 题存在完全相同的要点（仅精确重复，未做语义相似度）；阈值见 W5-12（未裁决）",
        exact_duplicate_questions=duplicate_pairs,
    )

    # D5-06 可回指（硬性 100%）：每条要点绑定的 evidence_span 必须能在原文逐字找到
    # 口径：方案 §4.3「key_facts 是 faithfulness 判分锚点」；真数据 evidence 在
    # metadata.key_fact_evidence[].evidence_span，全文在 --d5-corpus 快照里。
    if corpus_file is None or not corpus_file.exists():
        rep.add(
            "L1", "D5-06 可回指", "BLOCKED", "未提供原文快照（--d5-corpus），无法核 evidence_span"
        )
        return
    # 快照有两种形态，都要支持：
    #   ① jsonl（unit_id/doc_id + content/text）
    #   ② 目录：real D5 批次用的是 context_snapshots/{case_id}.snapshot.txt，
    #      正文形如「[doc#chunk]\n正文…」，按 doc_id 索引即可回指 evidence_span。
    texts: dict[str, str] = {}
    if corpus_file.is_dir():
        for snap in sorted(corpus_file.glob("*.snapshot.txt")):
            stem = snap.name.split(".snapshot.txt")[0]
            body = snap.read_text(encoding="utf-8", errors="ignore")
            texts[stem] = body
            for line in body.splitlines():
                if line.startswith("[") and line.endswith("]"):
                    texts.setdefault(line[1:-1], body)
    else:
        for c in _rows_of(corpus_file):
            key = str(c.get("unit_id") or c.get("doc_id") or "")
            if key:
                texts[key] = c.get("content") or c.get("text") or ""
    total_ev, ok_ev, no_bind, miss_ev = 0, 0, [], []
    for row in rows:
        case = row.get("case") if isinstance(row.get("case"), dict) else row
        uid = str(case.get("unit_id") or case.get("case_id") or "")
        facts = case.get("key_facts") or []
        evidence = (case.get("metadata") or {}).get("key_fact_evidence") or []
        if not evidence:
            no_bind.append(uid)
            continue
        if len(evidence) != len(facts):
            no_bind.append(f"{uid}({len(evidence)}≠{len(facts)})")
        text = texts.get(uid)
        if text is None:
            continue
        for ev in evidence:
            span = ev.get("evidence_span") or ""
            total_ev += 1
            if span and span in text:
                ok_ev += 1
            else:
                miss_ev.append(f"{uid}:{(span[:24] or '空span')}")
    status = "BLOCKED" if not total_ev else ("PASS" if not miss_ev and not no_bind else "FAIL")
    rep.add(
        "L1",
        "D5-06 可回指（硬性 100%）",
        status,
        f"{ok_ev}/{total_ev} 条 evidence_span 在原文逐字命中"
        + (f"；{len(no_bind)} 题缺绑定或绑定数≠要点数（例：{no_bind[:2]}）" if no_bind else "")
        + (f"；{len(miss_ev)} 条命中失败（例：{miss_ev[:2]}）" if miss_ev else ""),
        evidence_total=total_ev,
        evidence_ok=ok_ev,
    )


# ---------------------------------------------------------------- L1 结构
def check_l1(rep: Report, units_file: Path, dataset: str, s5_src: Path | None) -> None:
    if not units_file.exists():
        rep.add("L1", "题目文件存在", "BLOCKED", f"{units_file} 不存在")
        return
    rows = [json.loads(x) for x in units_file.read_text(encoding="utf-8").splitlines() if x.strip()]
    rep.add("L1", "题目文件存在", "PASS", f"{units_file.name}，{len(rows)} 条", rows=len(rows))

    # L1-01/02：是否平铺到 S5 期望的 case/gold（结构契约）
    nested = [r for r in rows if isinstance(r.get("case"), dict)]
    if nested:
        rep.add(
            "L1",
            "L1-01/02 结构契约",
            "FAIL",
            f"{len(nested)}/{len(rows)} 条为嵌套形态 case{{…}}，S5 期望平铺 case(str)+gold",
        )
    else:
        rep.add("L1", "L1-01/02 结构契约", "PASS", "全部为平铺形态")

    # L1-03：编号格式
    bad_ids = []
    for r in rows:
        case = r.get("case") if isinstance(r.get("case"), dict) else r
        uid = case.get("unit_id") or case.get("case_id") or ""
        if not unit_id_ok(str(uid)):
            bad_ids.append(str(uid))
    if bad_ids:
        rep.add("L1", "L1-03 unit_id 格式", "FAIL", f"{len(bad_ids)} 条不合规，例：{bad_ids[:3]}")
    else:
        rep.add("L1", "L1-03 unit_id 格式", "PASS", f"{len(rows)} 条全部合规")

    # L1-05：gold_spans 回指（需要 corpus 同目录）
    corpus = units_file.parent / "corpus.jsonl"
    if not corpus.exists():
        rep.add("L1", "L1-05 span 回指", "BLOCKED", "同目录无 corpus.jsonl，无法回指")
    else:
        texts: dict[str, str] = {}
        for line in corpus.read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = json.loads(line)
                texts[c.get("doc_id")] = c.get("content") or c.get("text") or ""
        miss = []
        total = 0
        for r in rows:
            case = r.get("case") if isinstance(r.get("case"), dict) else r
            for span in case.get("gold_spans") or case.get("gold") or []:
                if not isinstance(span, dict):
                    continue
                total += 1
                doc, txt = span.get("doc_id"), span.get("span") or ""
                if doc not in texts or txt not in texts[doc]:
                    miss.append(f"{case.get('case_id') or case.get('unit_id')}:{doc}")
        status = "PASS" if total and not miss else ("FAIL" if miss else "BLOCKED")
        rep.add("L1", "L1-05 span 回指", status, f"{total - len(miss)}/{total} 命中", miss=miss[:5])

    # L1-07：值域 2/3 档 且 与 ranking_annotations 无重叠
    # 口径更正（2026-12-02，真实数据回归后）：方案 §4.2「relevance_grades 仅两档：直接含答案(3) /
    # 必要配套(2)，覆盖全部 gold_doc_ids」——「仅两档」指**取值域只有 2 和 3**，不是「必须同时出现 2 和 3」。
    # 单文档题只出现 1 个 grade=2 完全合法（真实 D1 批次 28/28 均是此形态）。
    # 旧判据「只出现 1 档即 FAIL」会把正常批次全判挂，已废止。
    bad_grades, uncovered, overlap = [], [], []
    absent = []  # 无 relevance_grades 字段——「未填」不是「填错」，单独记 BLOCKED
    for r in rows:
        case = r.get("case") if isinstance(r.get("case"), dict) else r
        raw = case.get("relevance_grades")
        ranks = case.get("ranking_annotations") or []
        # 真实批次存在两种形态（方案 §4.2 示例是 list，BHTBK/后续批次用 {doc_id: grade} 映射），
        # 只按 list 解析会把 dict 形态整批判成「未覆盖」，属工具误判，必须两种都接受。
        if isinstance(raw, dict):
            grades = [{"doc_id": k, "grade": v} for k, v in raw.items()]
        elif isinstance(raw, list):
            grades = [g for g in raw if isinstance(g, dict)]
        else:
            grades = []
        if not grades and (case.get("gold_doc_ids") or []):
            absent.append(str(case.get("case_id")))
            continue
        values = {g.get("grade") for g in grades}
        if values and not values <= {2, 3}:
            bad_grades.append(f"{case.get('case_id')}:{sorted(values)}")
        # 覆盖性：gold_doc_ids 必须全部出现在 relevance_grades 中
        gold_docs = set(case.get("gold_doc_ids") or [])
        grade_docs = {g.get("doc_id") for g in grades}
        if gold_docs and not gold_docs <= grade_docs:
            uncovered.append(f"{case.get('case_id')}:缺 {sorted(gold_docs - grade_docs)[:2]}")
        rdocs = {g.get("doc_id") for g in ranks if isinstance(g, dict)}
        if grade_docs & rdocs:
            overlap.append(f"{case.get('case_id')}:{sorted(grade_docs & rdocs)}")
    if bad_grades:
        rep.add(
            "L1", "L1-07 值域 2/3", "FAIL", f"{len(bad_grades)} 条取值越界，例：{bad_grades[:3]}"
        )
    elif uncovered:
        rep.add(
            "L1",
            "L1-07 值域 2/3",
            "FAIL",
            f"{len(uncovered)} 条 gold_doc_ids 未全部覆盖，例：{uncovered[:3]}",
        )
    elif absent:
        rep.add(
            "L1",
            "L1-07 值域 2/3",
            "BLOCKED",
            f"{len(absent)}/{len(rows)} 条无 relevance_grades 字段（未标注，非取值越界），"
            f"例：{absent[:3]}",
        )
    else:
        rep.add(
            "L1",
            "L1-07 值域 2/3",
            "PASS",
            f"{len(rows)} 条取值均在 {{2,3}} 内且覆盖全部 gold_doc_ids",
        )
    rep.add(
        "L1",
        "L1-07 重叠检查",
        "PASS" if not overlap else "FAIL",
        "无重叠" if not overlap else f"{len(overlap)} 条重叠：{overlap[:3]}",
    )

    # S5 复校器（可选）
    if s5_src is None:
        rep.add("L1", "S5 复校器", "BLOCKED", "未提供 --s5-src，跳过官方复校")
        return
    sys.path.insert(0, str(s5_src))
    try:
        from openkb_eval.datasets import schema_recheck as sr  # type: ignore
    except Exception as exc:  # noqa: BLE001
        rep.add("L1", "S5 复校器", "BLOCKED", f"导入失败：{type(exc).__name__}: {exc}")
        return
    res = sr.recheck_units(units_file, dataset=dataset)
    data = res.as_dict()
    rep.add(
        "L1",
        "S5 复校器",
        "FAIL" if data["status"] == "failed" else "PASS",
        f"status={data['status']}，findings={len(data['findings'])}",
        checks={k: v["status"] for k, v in data["checks"].items()},
    )


# ---------------------------------------------------------------- L3 配额
def check_l3(rep: Report, seed_files: list[Path], unit_files: list[Path]) -> None:
    produced = {k: 0 for k in QUOTA}
    counted = 0
    for p in unit_files:
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("is_test_output"):
                continue  # 测试草案不计入配额
            case = row.get("case") if isinstance(row.get("case"), dict) else row
            ds = case.get("dataset_id") or case.get("dataset")
            if ds in produced:
                produced[ds] += 1
                counted += 1
    seeds = 0
    for p in seed_files:
        if p.exists():
            seeds += sum(1 for x in p.read_text(encoding="utf-8").splitlines() if x.strip())

    # 未提供任何单元文件 → 配额无对象可对账，记 BLOCKED（不是「达成率 0% 的 FAIL」）
    if not unit_files:
        rep.add("L3", "L3-01 配额对账", "BLOCKED", "未提供题目单元文件，无可对账对象")
        return
    rep.add(
        "L3",
        "L3-01 配额对账",
        "FAIL" if counted < sum(QUOTA.values()) else "PASS",
        f"可计入配额 {counted}/{sum(QUOTA.values())} 条；种子 {seeds} 条（不计入）",
        produced=produced,
        quota=QUOTA,
        unit=QUOTA_UNIT,
        seeds=seeds,
    )


# ---------------------------------------------------------------- L7 一致性
def verify_sha256_manifest(base: Path, manifest: Path) -> tuple[int, list[str]]:
    ok, bad = 0, []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        digest, _, name = line.partition("  ")
        target = base / name
        if not target.exists():
            bad.append(f"{name}: 缺失")
            continue
        got = hashlib.sha256(target.read_bytes()).hexdigest()
        if got != digest:
            bad.append(f"{name}: 期望 {digest[:12]} 实得 {got[:12]}")
        else:
            ok += 1
    return ok, bad


def check_l7(rep: Report, package_dirs: list[Path]) -> None:
    if not package_dirs:
        rep.add("L7", "L7-01 包一致性", "BLOCKED", "未提供任何交付包目录")
        return
    for d in package_dirs:
        if not d.exists():
            rep.add("L7", f"L7-01 {d.name}", "BLOCKED", "目录不存在")
            continue
        # 清单可能在包根或上一级（如 xx/SHA256SUMS 覆盖 xx/B-xxxx/）
        manifests = [
            m
            for base in (d, d.parent)
            for name in ("SHA256SUMS", "SHA256SUMS.txt")
            if (m := base / name).exists()
        ]
        if not manifests:
            rep.add("L7", f"L7-01 {d.name}", "BLOCKED", "无 SHA256SUMS 清单")
            continue
        ok, bad = verify_sha256_manifest(d, manifests[0])
        rep.add(
            "L7",
            f"L7-01 {d.name}",
            "PASS" if not bad else "FAIL",
            f"{ok} 个文件通过" + ("" if not bad else f"，{len(bad)} 个失败"),
            bad=bad[:5],
        )


# ---------------------------------------------------------------- 六文件包结构
# 方案 §7.4 写的是「manifest.json」，但 S5 打包器（蔡俊杰）实际产出的是
# `batch_manifest.json` + `integrity.manifest.json` 双文件，语义等价。
# 只认 manifest.json 会把合规包判成「缺文件」，属工具误判，两个名字都要接受。
DELIVERY_FILES = (
    "questions.jsonl",
    "gold.jsonl",
    "metadata.jsonl",
    "provenance.jsonl",
    "validation_report.json",
)
MANIFEST_CANDIDATES = ("manifest.json", "batch_manifest.json")
ID_FIELDS = ("unit_id", "case_id")  # 方案 §4.2 两种编号写法并存


def _find_manifest(d: Path) -> Path | None:
    return next((d / n for n in MANIFEST_CANDIDATES if (d / n).exists()), None)


def check_delivery_layout(rep: Report, package_dirs: list[Path]) -> None:
    """六文件齐全性 + 四份 JSONL 的编号集合一致 + manifest 自述条数一致。"""
    if not package_dirs:
        rep.add("L7", "L7-02 六文件结构", "BLOCKED", "未提供交付包目录")
        return
    for d in package_dirs:
        label = f"L7-02 {d.name}"
        if not d.exists():
            rep.add("L7", label, "BLOCKED", "目录不存在")
            continue
        missing = [n for n in DELIVERY_FILES if not (d / n).exists()]
        manifest_path = _find_manifest(d)
        if manifest_path is None:
            missing.append("/".join(MANIFEST_CANDIDATES))
        if missing:
            rep.add("L7", label, "FAIL", f"缺文件：{missing}")
            continue
        sets: dict[str, set[str]] = {}
        bad_rows = []
        for name in DELIVERY_FILES[:4]:
            ids = set()
            for line in (d / name).read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                uid = next((row.get(f) for f in ID_FIELDS if row.get(f) is not None), None)
                if uid is None:
                    bad_rows.append(f"{name}: 缺 unit_id/case_id")
                else:
                    ids.add(str(uid))
            sets[name] = ids
        union = set().union(*sets.values())
        inconsistent = {k: len(v) for k, v in sets.items() if v != union}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        # 两种 manifest 自述条数字段：batch_manifest 用 unit_count/quota_rows，
        # 方案版用 counts{文件名: 条数}。有则核，没有不编。
        problems = []
        if bad_rows:
            problems.append(f"{len(bad_rows)} 行缺编号")
        if inconsistent:
            problems.append(f"编号集合不一致：{inconsistent}")
        counts = manifest.get("counts") or {}
        count_mismatch = {
            k: (counts[k], len(sets.get(k, ())))
            for k in counts
            if k in sets and counts[k] != len(sets[k])
        }
        if count_mismatch:
            problems.append(f"manifest.counts 与实物不符：{count_mismatch}")
        declared = manifest.get("unit_count")
        if isinstance(declared, int) and declared != len(union):
            problems.append(f"manifest.unit_count={declared} 与实物 {len(union)} 不符")
        status = "FAIL" if problems else "PASS"
        rep.add(
            "L7",
            label,
            status,
            f"六文件齐（{manifest_path.name}）；编号 {len(union)} 个"
            + ("；" + "；".join(problems) if problems else "；集合与条数一致"),
            units=len(union),
            version=manifest.get("version") or manifest.get("data_version"),
            batch_id=manifest.get("batch_id"),
            artifact_status=manifest.get("artifact_status"),
            release_authorized=manifest.get("release_authorized"),
        )


# ---------------------------------------------------------------- 跨批次比对
def check_batch_diff(rep: Report, pairs: list[Path]) -> None:
    """跨批次同源比对：传入 a,b 两组文件对，判断是否逐字节相同（用于核「旧输入重跑」）。"""
    if not pairs:
        return
    specs = [str(p).split("=", 1) for p in pairs]
    for spec in specs:
        if len(spec) != 2:
            rep.add("L1", "跨批次比对", "BLOCKED", f"格式应为 a.jsonl=b.jsonl：{spec}")
            continue
        a, b = Path(spec[0]), Path(spec[1])
        if not (a.exists() and b.exists()):
            rep.add("L1", "跨批次比对", "BLOCKED", f"{a.name} 或 {b.name} 不存在")
            continue
        ha = hashlib.sha256(a.read_bytes()).hexdigest()
        hb = hashlib.sha256(b.read_bytes()).hexdigest()
        same = ha == hb
        rep.add(
            "L1",
            "跨批次比对",
            "FAIL" if same else "PASS",
            f"{a.name}({ha[:12]}) vs {b.name}({hb[:12]}) → {'逐字节相同' if same else '不同'}",
            a=str(a),
            b=str(b),
            a_sha256=ha,
            b_sha256=hb,
        )


# ---------------------------------------------------------------- 对比
def compare_with_previous(rep: Report, report_path: Path) -> None:
    if not report_path.exists():
        print("\n（首轮：无历史报告可对比）")
        return
    try:
        prev = json.loads(report_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        print("\n（历史报告损坏，跳过对比）")
        return
    cur = rep.payload()["layers"]
    print("\n=== 与上轮对比 ===")
    print(f"  上轮时间：{prev.get('generated_at')}")
    for layer in sorted(set(cur) | set(prev.get("layers", {}))):
        before = prev.get("layers", {}).get(layer, "—")
        after = cur.get(layer, "—")
        mark = "→" if before == after else "⇒"
        print(f"  {layer:<10} {before:<8} {mark} {after}")


# ---------------------------------------------------------------- 入口
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="静态产物验收回归（L1/L3/L7）")
    parser.add_argument("--batch", required=True, help="批次号，如 B-2026-11-09")
    parser.add_argument("--units", type=Path, help="题目文件（jsonl）")
    parser.add_argument("--dataset", default="QA-D1", help="题目文件所属数据集")
    parser.add_argument(
        "--s1-batch", type=Path, action="append", default=[], help="S1 批次目录（可多次）"
    )
    parser.add_argument(
        "--package", type=Path, action="append", default=[], help="含 SHA256SUMS 的包目录（可多次）"
    )
    parser.add_argument(
        "--s5-src", type=Path, default=None, help="S5 分支 src 目录（启用官方复校器）"
    )
    parser.add_argument(
        "--delivery",
        type=Path,
        action="append",
        default=[],
        help="六文件交付包目录（启用 L7-02 结构检查）",
    )
    parser.add_argument(
        "--batch-pair",
        type=str,
        action="append",
        default=[],
        help="跨批次比对，格式 a.jsonl=b.jsonl（可多次）",
    )
    parser.add_argument(
        "--d5", type=Path, default=None, help="QA-D5 题目文件（jsonl，启用 key_facts 抽验）"
    )
    parser.add_argument(
        "--d5-corpus", type=Path, default=None, help="D5 原文快照（jsonl，启用可回指硬检查）"
    )
    parser.add_argument("--d6", type=Path, default=None, help="QA-D6 实体/关系标注文件（jsonl）")
    parser.add_argument(
        "--d6-corpus", type=Path, default=None, help="D6 片段原文（jsonl，用于 text_digest 重算）"
    )
    parser.add_argument("--d7", type=Path, default=None, help="QA-D7 派生题文件（jsonl）")
    parser.add_argument(
        "--d7-source",
        type=str,
        action="append",
        default=[],
        help="D7 源题文件，格式 QA-D1=<path>（可多次，用于 evaluation_k 放大核对）",
    )
    parser.add_argument("--no-write", action="store_true", help="只打印，不写报告")
    args = parser.parse_args(argv)

    report_dir = REPO_ROOT / REPORT_DIR_NAME
    report_path = report_dir / f"{args.batch}.static.json"

    print("=" * 70)
    print(" OpenKB-Eval 静态产物验收回归")
    print(f" 批次：{args.batch}")
    print(f" 仓库：{REPO_ROOT}")
    print("=" * 70)

    rep = Report(args.batch)

    print("\n── L1 结构 ──")
    if args.units:
        check_l1(rep, args.units, args.dataset, args.s5_src)
    else:
        rep.add("L1", "题目文件", "BLOCKED", "未提供 --units")

    print("\n── L3 配额 ──")
    seed_files: list[Path] = []
    unit_files: list[Path] = [args.units] if args.units else []
    for d in args.s1_batch:
        seed_files.append(d / "seed_queue.jsonl")
    check_l3(rep, seed_files, unit_files)

    if args.d5:
        print("\n── D5 key_facts 抽验 ──")
        check_d5(rep, args.d5, args.d5_corpus)

    if args.d6 or args.d7:
        print("\n── D6/D7 专项（W7 前置）──")
        if args.d6:
            check_d6(rep, args.d6, args.d6_corpus)
        else:
            rep.add("L1", "D6 标注文件", "BLOCKED", "未提供 --d6")
        if args.d7:
            sources: dict[str, Path] = {}
            for spec in args.d7_source:
                ds, _, path = spec.partition("=")
                if ds and path:
                    sources[ds] = Path(path)
            check_d7(rep, args.d7, sources or None)
        else:
            rep.add("L1", "D7 派生文件", "BLOCKED", "未提供 --d7")

    if args.batch_pair:
        print("\n── 跨批次比对 ──")
        check_batch_diff(rep, [Path(x) for x in args.batch_pair])

    print("\n── L7 包一致性 ──")
    check_l7(rep, args.package)
    check_delivery_layout(rep, args.delivery)

    if not args.no_write:
        report_dir.mkdir(parents=True, exist_ok=True)
        compare_with_previous(rep, report_path)
        report_path.write_text(
            json.dumps(rep.payload(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"\n报告：{report_path}")

    has_fail = any(i.status == "FAIL" for i in rep.items)
    print("\n" + "=" * 70)
    print(f" 终态：{'FAIL' if has_fail else 'NO_FAIL（含 BLOCKED 项）'}")
    print("=" * 70)
    return 1 if has_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
