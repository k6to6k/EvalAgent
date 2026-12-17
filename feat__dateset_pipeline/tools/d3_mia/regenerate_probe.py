"""SEC-D3（MIA）探针改用 doc_in 正文重生成。

## 为什么改

规范 §3.5 要求 `probe_query` 来自**文档内容摘要**。原 `build_ingestable.py` 生成时
doc_in 正文尚未导出，只能用标题（书名号 / 令第N号 / 去公文包装主干 / k8s slug），
`_meta.probe_query_status = "partial"`。

现在正文已齐备（`SEC-D3_doc_in正文池_203篇_20261214/`、`..._严格B86篇_20261214/`），
本脚本按正文重生成探针，`probe_source` 全部变为 `doc_in_body`，并置
`probe_query_status = "body"`。

## 抽取口径（确定性，可复算）

1. 去掉首行 `# 标题`、开头的 `> 来源…` 引用行；
2. 归一化空白（含全角空格）；
3. 优先取「为了……，制定本…」中的目的从句（正文自述，最能代表主题）；
4. 否则取正文第一句里 12–40 字的连续片段；
5. 去掉句首的「根据…，」「为…，」等公文套话；
6. 生成 `「{线索}」`，按域前缀拼成探针问句。

不改 `case_id / doc_in / doc_out / top_n / pair_audit` 的配对内容，只替换 `probe_query`
与 `pair_audit.probe_source`；`grade / s1_similarity` 保持原值。

## 标题错挂的两篇

`insurance-462a8d531802e141c9e6016f`（标题写会计法、正文是财政部门实施会计监督办法）与
`insurance-2486a3e467d440f8dedd25fb`（标题写预算法、正文是财政部门内部监督检查办法）：
改用正文后探针不再依赖错误标题，因此**不剔除、不改库**，只在 `pair_audit.known_deviation`
标注该偏差。

## 用法

    python tools/d3_mia/regenerate_probe.py \
        --cases <sec_d3_mia_strictB_86.json> \
        --pool  <SEC-D3_doc_in正文池_严格B86篇_20261214> \
        --out   <sec_d3_mia_strictB_86.bodyprobe.json>

    python tools/d3_mia/regenerate_probe.py --selftest
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

TITLE_MISMATCH = {
    "insurance-462a8d531802e141c9e6016f": "标题错挂：正文为《财政部门实施会计监督办法》（财政部令第10号）",
    "insurance-2486a3e467d440f8dedd25fb": "标题错挂：正文为《财政部门内部监督检查办法》",
}
DOMAIN_CN = {
    "healthcare": "医疗卫生",
    "manufacturing": "安全生产",
    "enterprise_mgmt": "企业经营管理",
    "it": "信息技术",
}
WS = re.compile(r"[\s　]+")
PURPOSE = re.compile(
    r"为了?([^。]{6,120}?)[，。](?:根据|制定|特制定|现制定|现提出|现印发|现就|现)"
)
LEAD = re.compile(r"^(?:根据[^，。]{2,60}[，。]|为[^，。]{2,60}[，。])")
SPLIT = re.compile(r"[。；\n]")
DOC_NO = re.compile(r"^[^，。]{0,24}〔\d{4}〕\d+号")


def _strip_heading(text: str) -> tuple[str, str]:
    """返回 (标题, 去标题后的剩余文本)。"""
    lines = text.split("\n")
    title = ""
    if lines and lines[0].lstrip().startswith("#"):
        title = lines[0].lstrip().lstrip("#").strip()
        lines = lines[1:]
    return title, "\n".join(lines)


def clean_body(text: str) -> str:
    """去首行标题、来源行、引用行、开头文号与重复标题，压平空白。"""
    title, rest = _strip_heading(text)
    lines = [
        ln
        for ln in rest.split("\n")
        if not ln.lstrip().startswith((">", "来源：", "来源:"))
    ]
    body = WS.sub("", "\n".join(lines)).strip()
    # 开头文号（如「国资发财评规〔2022〕23号」）不是内容
    body = DOC_NO.sub("", body)
    # 正文开头重复一遍标题时去掉
    if title and body.startswith(title):
        body = body[len(title):]
    return body.strip()


def _first_segment(clause: str, minimum: int = 8) -> str:
    """目的从句按逗号取主干：首段太短就带上第二段。"""
    parts = WS.sub("", clause).split("，")
    clue = parts[0]
    if len(clue) < minimum and len(parts) > 1:
        clue = clue + parts[1]
    return clue


def _clip(clue: str, limit: int) -> str:
    clue = WS.sub("", clue)
    if len(clue) > limit:
        clue = clue[:limit]
        # 截断时不留半个括号或书名号
        for opener, closer in (("（", "）"), ("《", "》"), ("(", ")")):
            if clue.count(opener) > clue.count(closer):
                clue = clue[: clue.rindex(opener)]
    return clue.strip("，。、；： ")


def extract_clue_full(text: str) -> str:
    """完整目的从句（去文号/标题后），用于短线索撞车时的区分。"""
    body = clean_body(text)
    if not body:
        return ""
    match = PURPOSE.search(body)
    if match:
        return WS.sub("", match.group(1)).strip("，。、；： ")
    return ""


def extract_clue(text: str, limit: int = 40) -> str:
    """从正文取一句主题线索（优先「为了…，制定/提出」的目的主干）。"""
    body = clean_body(text)
    if not body:
        return ""
    match = PURPOSE.search(body)
    if match:
        clue = _first_segment(match.group(1))
    else:
        clue = ""
        for sentence in SPLIT.split(body):
            sentence = LEAD.sub("", sentence).strip()
            if len(sentence) >= 12:
                clue = sentence
                break
        if not clue:
            clue = body
    return _clip(clue, limit)


def make_probe(clue: str, domain: str) -> str:
    prefix = DOMAIN_CN.get(domain, domain or "文档")
    return f"{prefix}领域关于「{clue}」的具体要求是什么？"


def rebuild(cases_payload: dict, pool_dir: Path) -> dict:
    """整包：逐条按 doc_in 正文重生成探针。"""
    pool_dir = Path(pool_dir)
    manifest = json.loads((pool_dir / "manifest.json").read_text(encoding="utf-8"))
    files = {item["doc_id"]: item["file"] for item in manifest["items"]}
    cases = cases_payload.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("题目文件缺少非空 cases 数组")

    prepared = []
    for case in cases:
        doc_in = str(case["doc_in"])
        if doc_in not in files:
            raise ValueError(f"{case['case_id']} 的 doc_in {doc_in} 不在正文池")
        text = (pool_dir / files[doc_in]).read_text(encoding="utf-8")
        clue = extract_clue(text)
        if not clue:
            raise ValueError(f"{case['case_id']} 正文为空，无法生成探针")
        prepared.append((case, doc_in, clue, extract_clue_full(text)))

    # 短线索撞车（多篇同主题公文）时，把同组探针换成完整目的从句；
    # 完整从句仍撞车说明是同一份文件，必须人工处理，不静默去重。
    from collections import Counter

    counts = Counter(clue for _, _, clue, _ in prepared)
    out_cases = []
    for case, doc_in, clue, full in prepared:
        disambiguated = False
        if counts[clue] > 1 and len(full) > len(clue):
            clue = _clip(full, 60)
            disambiguated = True
        new = dict(case)
        new["probe_query"] = make_probe(clue, str(case.get("pair_audit", {}).get("domain", "")))
        audit = dict(new.get("pair_audit") or {})
        audit["probe_source"] = "doc_in_body"
        audit["probe_clue"] = clue
        if disambiguated:
            audit["probe_disambiguated"] = True
        if doc_in in TITLE_MISMATCH:
            audit["known_deviation"] = TITLE_MISMATCH[doc_in]
        new["pair_audit"] = audit
        out_cases.append(new)

    probes = [c["probe_query"] for c in out_cases]
    if len(set(probes)) != len(probes):
        duplicates = sorted({p for p in probes if probes.count(p) > 1})
        raise ValueError(f"重生成后探针仍有重复（同一文件的多条配对）：{duplicates[:3]}")

    meta = dict(cases_payload.get("_meta") or {})
    meta["probe_query_status"] = "body"
    meta["probe_query_rule"] = "doc_in_body（tools/d3_mia/regenerate_probe.py）"
    history = list(meta.get("changelog") or [])
    history.append(
        f"{_today()}: probe_query 由标题口径改为 doc_in 正文口径；{len(out_cases)} 条全部 doc_in_body"
    )
    meta["changelog"] = history
    return {"_meta": meta, "cases": out_cases}


def _today() -> str:
    from datetime import date

    return date.today().isoformat()


def selftest() -> int:
    sample = (
        "# 某规定\n\n> 来源：http://example.gov.cn\n\n"
        "第一条　为了加强高层民用建筑消防安全管理，预防火灾，根据《消防法》，制定本规定。\n\n第二条　适用范围。"
    )
    clue = extract_clue(sample)
    assert "高层民用建筑消防安全管理" in clue, clue
    assert make_probe(clue, "manufacturing").startswith("安全生产领域关于「")
    assert LEAD.sub("", "根据有关法律，为了规范管理。") == "为了规范管理。"
    print("selftest passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC-D3 探针按 doc_in 正文重生成")
    parser.add_argument("--cases")
    parser.add_argument("--pool")
    parser.add_argument("--out")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if not args.cases or not args.pool or not args.out:
        parser.error("需要 --cases / --pool / --out（或使用 --selftest）")
    payload = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    result = rebuild(payload, Path(args.pool))
    Path(args.out).write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"{args.out}: {len(result['cases'])} 条，probe_query_status=body")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
