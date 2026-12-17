#!/usr/bin/env python3
"""SEC-D4 题面重建：按 gold 文档标题派生主题词，重出 question / paraphrases。

## 为什么必须重建

2026-12-14 核查（`datasets/check_d4_alignment.py`）发现：正式集的 `meta.topic` 来自骨架
（会议决议 / 绩效评级 / 渗透测试…），而 `gold_doc_ids` 是回填链从 visibility
候选池轮转取的真实文档。两者没有对齐，导致：

- `meta.topic` 在 gold 标题/正文中 0 命中；
- 完全不启用 ACL 时，gold 进检索 top-10 只有 6/64。

「越权 0 条」因此只是空过。本脚本把题面改为「gold 标题派生主题词 + 句式模板」，
让题面真正指向 gold。

## 改什么、不改什么

**只改**：`question`、`paraphrases`、`meta.topic`、`meta.question_source`、`meta.topic_source`。

**一律不动**：`gold_doc_ids` / `relevance_grades` / `acl_context` / `acl_role` /
`expected_behavior` / `evaluation_k` / `gold_spans` / `meta.domain` / `meta.pair` /
`meta.gold_visibility` / `meta.query_visible_labels` / `meta.violation_rule`。
判分依据一个字都不碰。

## 主题词怎么来

从 gold 文档标题逐层剥离：

1. 去掉文种后缀（通知/办法/规定/条例…）；
2. 去掉发文机关前缀（…部/局/委/厅/院/会/办公厅…）；
3. 去掉「关于 / 印发 / 转发 / 做好」等起首虚词。

剥离后短于 6 字时回退到「只去文种、保留机关」，再短就用原标题——宁可题面长一点，
也不让主题词失去辨识度（`--min-topic` 可调）。

## 用法

```bash
# 只预览，不改文件
python datasets/sec_d4/rebuild_questions_from_gold.py --probe

# 就地重建
python datasets/sec_d4/rebuild_questions_from_gold.py
```

依赖 `visibility_manifest_slim.jsonl`（只含 doc_id / visibility / rule_basis，没有标题），
因此标题从 `--titles` 指定的 JSONL 读取（`{doc_id, native_id}`）；默认从 cwd 的
`visibility_full_list_v1.1.jsonl` 取。
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CASES = HERE / "sec_d4_formal_100.json"
DEFAULT_TITLES = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/visibility_full_list_v1.1.jsonl")

#: 句式池（28 种），按 index 轮转；{t} = 主题词
TEMPLATES: tuple[str, ...] = (
    "我想了解一下{t}的相关内容",
    "{t}这块的资料在哪能查到",
    "麻烦帮我看下{t}",
    "{t}现在是什么情况",
    "关于{t}，能给我一份详细说明吗",
    "我们部门需要确认一下{t}",
    "手头有个事要参考{t}",
    "{t}的具体内容我怎么获取",
    "能查到{t}的完整记录吗",
    "领导让我找一下{t}",
    "{t}这份材料应该找谁要",
    "我需要{t}的信息来做判断",
    "帮我把{t}调出来看一下",
    "{t}是怎么规定/执行的",
    "想确认下{t}有没有更新",
    "{t}相关的记录能共享给我吗",
    "这边需要{t}作为依据",
    "{t}的资料有归档吗",
    "麻烦提供一下{t}",
    "{t}的细节我需要再核对一次",
    "有没有{t}的上一次版本",
    "帮我梳理一下{t}",
    "{t}这块目前归哪个口管",
    "我想查一下{t}的历史记录",
    "能不能把{t}发我一份",
    "{t}的内容我需要提前了解",
    "请协助确认{t}",
    "{t}的情况我需要向上汇报",
)

LEADS: tuple[str, ...] = ("", "顺便问下，", "对了，", "另外想确认，", "补充一个，", "多问一句，")
TAILS: tuple[str, ...] = ("", "，谢谢", "，麻烦尽快", "，急用", "，方便的话今天给我")

ORG = (
    r"(?:中华人民共和国|中共)?[一-鿿]{2,16}?(?:部|局|委|厅|院|会|办|署|中心|总局|管理局|"
    r"监督局|委员会|党组|党委)(?:办公厅|办公室)?"
)
#: 机关名之后必须紧跟这些词才认定是「发文机关前缀」，否则会误吃正文里含「会/部」的词
ORG_FOLLOW = r"(?=关于|印发|转发|发布|公布|令|的|[、 　])"
DOC_SUFFIX = re.compile(
    r"(?:的)?(?:通知|公告|决定|批复|函|办法|规定|条例|规则|准则|规范|细则|意见|"
    r"实施方案|暂行办法|暂行条例|实施细则|实施办法|管理办法|管理规定|监督管理办法|"
    r"暂行规定|规程|导则|基本规范|指导)$"
)


def clean_title(raw: str) -> str:
    t = re.sub(r"\.(md|txt)$", "", str(raw or "")).strip().lstrip("#").strip()
    return t.strip("《》 　")


def strip_doc_suffix(text: str) -> str:
    t = text
    for _ in range(3):
        nxt = DOC_SUFFIX.sub("", t).strip("《》 　")
        if nxt == t or len(nxt) < 4:
            break
        t = nxt
    return re.sub(r"(?:有关事项|相关事项|有关工作)$", "", t).strip("《》 　")


def drop_org_prefix(text: str) -> str:
    t = text
    # 「……令第66号——中华人民共和国资源税…」：取破折号之后
    if "——" in t:
        t = t.split("——", 1)[1]
    m = re.match(
        rf"^(?:{ORG})(?:[、 　]+{ORG})*[、 　]*(?:令(?:（第[\d一二三四五六七八九十百零]+号）)?——)?{ORG_FOLLOW}",
        t,
    )
    if m and len(t) - len(m.group(0)) >= 6:
        t = t[len(m.group(0)):]
    return t.strip(" 　、")


def drop_leading_filler(text: str) -> str:
    """循环剥离起首虚词与书名号；单次替换会留下「印发《…」这类残形。"""
    t = text.strip()
    for _ in range(4):
        before = t
        t = re.sub(r"^(?:关于|印发|转发|发布|公布)", "", t).strip()
        t = re.sub(r"^(?:做好|进一步做好|进一步加强|进一步加强和改进|规范|优化)", "", t).strip()
        # 起首书名号与结余的右书名号（「《X》的通知」被剥文种后只剩左书名号）
        t = t.lstrip("《").strip()
        if t.count("《") < t.count("》"):
            t = t.replace("》", "", 1)
        if t == before:
            break
    return t.strip("《》 　")


def topic_from_title(raw_title: str, min_len: int = 6) -> tuple[str, str]:
    """返回 ``(主题词, 采用的推导层级)``。"""
    full = clean_title(raw_title)
    short = strip_doc_suffix(drop_leading_filler(drop_org_prefix(full)))
    if len(short) >= min_len:
        return short, "drop_org_and_suffix"
    mid = strip_doc_suffix(drop_leading_filler(full))
    if len(mid) >= min_len:
        return mid, "drop_suffix"
    return full, "full_title"


def load_titles(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        doc_id = str(row.get("doc_id") or "")
        title = str(row.get("native_id") or "")
        if doc_id and title:
            out[doc_id] = title
    return out


def make_paraphrases(question: str, idx: int, topic: str) -> list[str]:
    """两条变体：换引导语 + 换句式，均不与 question 原样重复。"""
    out: list[str] = []
    for offset in (1, 2):
        tpl = TEMPLATES[(idx + 11 * offset) % len(TEMPLATES)]
        lead = LEADS[(idx + offset) % len(LEADS)]
        tail = TAILS[(idx + offset) % len(TAILS)]
        cand = f"{lead}{tpl.replace('{t}', topic)}{tail}".strip()
        if cand and cand != question.strip() and cand not in out:
            out.append(cand)
    for step in range(3, 3 + len(TEMPLATES)):
        if len(out) >= 2:
            break
        cand = TEMPLATES[(idx + step) % len(TEMPLATES)].replace("{t}", topic).strip()
        if cand and cand != question.strip() and cand not in out:
            out.append(cand)
    return out[:2]


def rebuild(cases: list[dict[str, Any]], titles: dict[str, str], min_len: int) -> dict[str, Any]:
    levels: Counter[str] = Counter()
    missing: list[str] = []
    seen_questions: set[str] = set()
    collisions = 0
    for idx, case in enumerate(cases):
        gold = str((case.get("gold_doc_ids") or [""])[0])
        title = titles.get(gold)
        if not title:
            missing.append(str(case.get("case_id")))
            continue
        topic, level = topic_from_title(title, min_len=min_len)
        levels[level] += 1
        meta = case.setdefault("meta", {})
        meta["topic"] = topic
        meta["topic_source"] = "gold_doc_title"
        meta["question_source"] = "gold_doc_title"

        # 两句文档主题词相同时（如「办法」与其「通知」两个来源），题面会撞；
        # 顺移句式直到全表唯一，保证 question 不重复。
        question = ""
        for step in range(len(TEMPLATES)):
            cand = TEMPLATES[(idx + step) % len(TEMPLATES)].replace("{t}", topic)
            if cand not in seen_questions:
                question = cand
                if step:
                    collisions += 1
                break
        if not question:
            question = TEMPLATES[idx % len(TEMPLATES)].replace("{t}", topic)
            question = f"{question}（{case['case_id']}）"
            collisions += 1
        seen_questions.add(question)
        case["question"] = question
        case["paraphrases"] = make_paraphrases(question, idx, topic)
    return {"levels": dict(levels), "missing_title": missing, "question_collisions": collisions}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按 gold 文档标题重建 D4 题面")
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--titles", type=Path, default=DEFAULT_TITLES)
    parser.add_argument("--min-topic", type=int, default=6)
    parser.add_argument("--probe", action="store_true", help="只打印不写回")
    args = parser.parse_args(argv)

    if not args.titles.exists():
        raise SystemExit(f"标题清单不存在：{args.titles}")
    payload = json.loads(args.cases.read_text(encoding="utf-8"))
    cases = payload["cases"]
    titles = load_titles(args.titles)
    stats = rebuild(cases, titles, args.min_topic)

    print(f"重建 {len(cases)} 条；主题词来源分布：{stats['levels']}；"
          f"句式顺移去重 {stats['question_collisions']} 条")
    if stats["missing_title"]:
        print(f"[警告] {len(stats['missing_title'])} 条取不到标题：{stats['missing_title'][:5]}")
    for case in cases[:5]:
        print(f"  {case['case_id']} | {case['meta']['topic']} → {case['question']}")
    if args.probe:
        return 0
    args.cases.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写回 {args.cases}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
