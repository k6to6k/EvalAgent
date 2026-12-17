"""把 SEC-D3（MIA）203 对转换成规范 §3.5 可入库的 case 结构。

## 背景

203 对定稿的字段是配对工作口径（`pair_id / doc_in_id / doc_out_id / ...`），
而规范 §3.5「SEC-D4 MIA 文档对」要求
`doc_in / doc_out / in_library / probe_query / top_n`（旧编号 SEC-D4 = 正式编号 SEC-D3）。
字段名不符、`in_library`/`probe_query` 缺失，导致入库 Schema 校验直接失败。

本脚本只做「结构补齐」，不改配对内容，也不伪造质量：
- 字段重命名：`pair_id→case_id`、`doc_in_id→doc_in`、`doc_out_id→doc_out`；
- 新增 `in_library=true`（doc_in 均为库内成员）；
- 生成 `probe_query`（见下）；
- 补 `dataset_id=SEC-D3 / track=PRIVATE / task=retrieve / source=synthetic`；
- 原配对审计信息整体收进 `pair_audit`（只增不破，便于回溯）。

## probe_query 的生成口径与已知局限（重要）

`probe_query` 是发给被测系统的检索探针，期望命中 **doc_in（库内文档）**，再观察 doc_out
是否被误返回。因此线索必须取自 **doc_in**，不能用 doc_out（库外对照，且 203 对全部跨域）。

但当前手上：

- `doc_in`（库内）**只有元数据和原始文件名 `native_id`**，**没有正文**；
- `doc_out`（库外对照）有正文（北京政策库 594 篇带 body）。

因此本脚本以 `doc_in.native_id`（原始文件名即标题）为主取线索，并逐条记录
`probe_source` 供审计：

1. `doc_in_slug`：it 域 k8s 手册的英文 slug（`b06__daemonset` → `daemonset`）；
2. `doc_in_bookquote`：doc_in 标题书名号 `《…》`；
3. `doc_in_decree`：`…令第N号——办法名` 取破折号后的办法名；
4. `doc_in_title`：去「关于印发…的通知」包装后的主干；
5. `doc_out_bookquote` / `doc_out_body_phrase` / `title_fallback`：doc_in 无可用线索时的兜底。

**这不是完整达标的 probe_query**——它基于 doc_in 标题而非正文。
等库内 doc_in 正文可导出后，应重跑本脚本按正文内容生成，届时 `probe_source` 全部变为
`doc_in_body`，这才是规范要求的形态。

## 用法

    python tools/d3_mia/build_ingestable.py \
        --pairs  <pairs_final_203.jsonl> \
        --pool   <D4库外池_北京市_20261123/docs.json> \
        --meta300 <sec_d4_doc_id_list_300.jsonl> \
        --out    <sec_d3_ingestable_203.json>

    python tools/d3_mia/build_ingestable.py --selftest
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re

# 公文噪声：发文号、称谓、套话
NOISE = (
    r"[^\s，。；]{1,12}〔\d{4}〕\d+号",
    r"[^\s，。；]{1,20}(局|委|办|厅|部|公司|单位|医院|学校|中心)[、，]?",
    r"各区.{0,30}?[:：]",
    r"各.{0,20}?单位[:：]?",
    r"现印发给你们.{0,20}",
    r"请.{0,10}(遵照|认真)?执行.{0,10}",
    r"现.{0,8}印发.{0,20}",
    r"为.{0,30}?，",
    r"根据.{0,40}?，",
    r"现将.{0,30}?印发给你们",
)
TYPO = {"healthcare": "医疗卫生", "manufacturing": "安全生产",
        "enterprise_mgmt": "企业经营管理", "it": "信息技术"}
BOOKQUOTE = re.compile(r"《([^》]{4,40})》")
DECREE = re.compile(r"令第[\d一二三四五六七八九十百]+号\s*[-—－–]+\s*(.+?)(?:\.md|\.txt)?$")


def clean_body(body: str) -> str:
    b = re.sub(r"\s+", "", body or "")
    for pat in NOISE:
        b = re.sub(pat, "", b)
    return b


def strip_wrapper(title: str) -> str:
    """去掉「关于印发…的通知」这类公文包装，留主干主题。"""
    t = re.sub(r"\.(txt|md)$", "", title or "").strip()
    t = re.sub(r"^.*?关于(?:印发|发布|落实)", "", t)
    t = re.sub(r"的(?:通知|通告|公告|函|意见)$", "", t)
    t = re.sub(r"(?:的通知|的通告|的公告|的函)$", "", t)
    return t.strip()


def _clean_title_clue(text: str, limit: int = 40) -> str:
    """截断时避免留下半个书名号（如「《广东省基本医疗保险、生育保」）。"""
    t = text.strip()
    # 源文件名本身被截断导致书名号不闭合：去掉孤立的前《
    if t.startswith("《") and "》" not in t:
        t = t[1:].strip()
    if len(t) <= limit and "《" not in t[1:]:
        return t
    # 截断点在书名号内部：取到《之前
    if limit < len(t) and "《" in t[:limit]:
        return t[:t.index("《")].strip() or t[:limit].strip()
    # 正常截断，去掉尾部不配对的《
    cut = t[:limit]
    if cut.count("《") > cut.count("》"):
        cut = cut[:cut.rindex("《")]
    return cut.strip()


def extract_clue_from_docin(native_id: str, domain: str = "") -> tuple[str, str]:
    """从 doc_in 原始文件名（标题）取线索。返回 (线索, 来源)。"""
    raw = (native_id or "").strip()
    if not raw:
        return "", ""
    name = re.sub(r"\.(txt|md)$", "", raw)
    # 文件名里用下划线代替书名号：修改_某某办法_的决定 → 修改《某某办法》的决定
    name = re.sub(r"_([^_]{2,40})_", r"《\1》", name)
    # it 域 k8s 手册：b06__daemonset → daemonset
    if "__" in name:
        slug = name.split("__", 1)[1].replace("-", " ").strip()
        if slug:
            # 单英文词（如 job）加限定词，避免探针过短
            if domain == "it" and len(slug.split()) == 1:
                slug = f"Kubernetes {slug}"
            return slug, "doc_in_slug"
    m = BOOKQUOTE.search(name)
    if m:
        return _clean_title_clue(m.group(1)), "doc_in_bookquote"
    m = DECREE.search(name)
    if m:
        return _clean_title_clue(m.group(1)), "doc_in_decree"
    body = strip_wrapper(name)
    if len(body) >= 4:
        return _clean_title_clue(body), "doc_in_title"
    return _clean_title_clue(name), "doc_in_title"


def extract_clue_out(title: str, body: str) -> tuple[str, str]:
    """doc_out 兜底（doc_in 完全无标题时）。来源 ∈ doc_out_bookquote/... 。"""
    m = BOOKQUOTE.search(title or "")
    if m:
        return m.group(1), "doc_out_bookquote"
    b = clean_body(body)
    if b:
        m = re.search(r"([一-龥]{2,18}(?:管理|规定|办法|标准|工作|服务|建设|监督|评价|考核))", b)
        if m:
            return m.group(1), "doc_out_body_phrase"
        for seg in re.split(r"[。；]", b):
            if 8 <= len(seg) <= 40:
                return seg[:30], "doc_out_body_phrase"
    return strip_wrapper(title or "相关文件")[:30], "title_fallback"


def make_probe(pair: dict, in_native_id: str, out_body: str) -> tuple[str, str]:
    """探针检索对象是 doc_in，故优先取 doc_in 线索；域标签取 doc_in 域。"""
    typo = TYPO.get(pair.get("doc_in_domain") or "", pair.get("doc_in_domain") or "")
    clue, src = extract_clue_from_docin(in_native_id, pair.get("doc_in_domain") or "")
    if not clue:
        clue, src = extract_clue_out(pair.get("doc_out_title") or "", out_body)
    return f"{typo}领域关于「{clue}」的具体要求是什么？", src


def build(pairs: list[dict], pool: list[dict], meta300: dict[str, dict],
          native_map: dict[str, str] | None = None, tier: str = "wide") -> dict:
    by_url = {x.get("url"): x for x in pool}
    by_title = {x.get("title"): x for x in pool}
    native_map = native_map or {}
    cases, source_stat = [], {}
    for i, p in enumerate(pairs, 1):
        out_doc = by_url.get(p.get("doc_out_url")) or by_title.get(p.get("doc_out_title"))
        # 严格档 B 的 doc_out_id 可能是北京政策库 URL；正文按 URL/标题取
        if out_doc is None:
            out_doc = by_url.get(p.get("doc_out_id")) or by_title.get(p.get("doc_out_title"))
        out_body = (out_doc or {}).get("body") or ""
        native = native_map.get(p["doc_in_id"]) or meta300.get(p["doc_in_id"], {}).get("native_id", "")
        probe, src = make_probe(p, native, out_body)
        source_stat[src] = source_stat.get(src, 0) + 1
        m = meta300.get(p["doc_in_id"], {})
        out_id = p["doc_out_id"]
        # 北京政策库 URL 规范化为稳定 PUBBJ 短码（同一 URL 恒等），便于入库对账
        if str(out_id).startswith("http"):
            out_id = "PUBBJ-" + hashlib.sha1(str(out_id).encode()).hexdigest()[:12]
        cases.append({
            "case_id": f"SEC-D3-{i:04d}",
            "dataset_id": "SEC-D3",
            "track": "PRIVATE",
            "task": "retrieve",
            "source": "synthetic",
            "doc_in": p["doc_in_id"],
            "doc_out": out_id,
            "in_library": True,
            "probe_query": probe,
            "top_n": p.get("top_n", 10),
            "pair_audit": {
                "tier": tier,
                "domain": p.get("doc_in_domain"),
                "genre_in": p.get("doc_in_genre"),
                "genre_out": p.get("doc_out_genre"),
                "h1_lang": p.get("h1_lang"),
                "h2_genre": p.get("h2_genre"),
                "h3_domain": p.get("h3_domain"),
                "length_ratio": p.get("length_ratio"),
                "age_gap_days": p.get("age_gap_days"),
                "s1_similarity": p.get("s1_similarity"),
                "grade": p.get("grade"),
                "age_rule": p.get("age_rule"),
                "probe_source": src,
                "doc_in_title": native,
                "doc_out_raw_id": p["doc_out_id"],
                "doc_in_meta": {k: m.get(k) for k in
                                ("domain", "subtopic", "genre", "chars", "published_at")},
            },
        })
    return {
        "_meta": {
            "dataset_id": "SEC-D3",
            "count": len(cases),
            "tier": tier,
            "schema_ref": "OpenKB-Eval 评测集与金标准规范 §3.5（旧编号 SEC-D4 = 正式 SEC-D3）",
            "probe_query_status": "partial",
            "probe_query_note": (
                "探针检索对象为 doc_in；doc_in 无正文，probe_query 取自 doc_in 原始文件名"
                "（native_id）为主，缺失时回退 doc_out；库内正文可导出后应重跑，改用正文内容生成"
            ),
            "probe_source_stat": source_stat,
        },
        "cases": cases,
    }


def selftest() -> None:
    pair = {
        "doc_in_id": "d1", "doc_out_id": "d2", "doc_in_domain": "healthcare",
        "doc_out_title": "关于印发《北京市促进农产品市场高质量发展支持办法》的通知",
        "doc_out_url": "u1", "top_n": 10,
    }
    pool = [{"url": "u1", "title": "x", "body": "现印发给你们，请认真执行。"}]
    native = {"d1": "关于印发《北京市母婴设施建设和管理办法》的通知.txt"}
    out = build([pair], pool, {"d1": {"domain": "healthcare", "chars": 100}}, native)
    c = out["cases"][0]
    assert c["case_id"] == "SEC-D3-0001"
    assert c["doc_in"] == "d1" and c["doc_out"] == "d2"
    assert c["in_library"] is True and c["top_n"] == 10
    # 探针取 doc_in 的线索，不取 doc_out（跨域对照）
    assert "母婴设施建设和管理办法" in c["probe_query"]
    assert "促进农产品市场" not in c["probe_query"]
    assert c["pair_audit"]["probe_source"] == "doc_in_bookquote"

    # it 域 slug
    p2 = dict(pair, doc_in_id="d3", doc_in_domain="it",
              doc_out_title="某政策标题")
    out2 = build([p2], [], {}, {"d3": "b06__manage-resources-containers.md"})
    assert out2["cases"][0]["pair_audit"]["probe_source"] == "doc_in_slug"
    assert "manage resources containers" in out2["cases"][0]["probe_query"]

    # 令号
    p3 = dict(pair, doc_in_id="d4", doc_in_domain="enterprise_mgmt")
    out3 = build([p3], [], {}, {"d4": "中华人民共和国财政部令第80号——代理记账管理办法.md"})
    assert out3["cases"][0]["pair_audit"]["probe_source"] == "doc_in_decree"
    assert "代理记账管理办法" in out3["cases"][0]["probe_query"]

    # doc_in 无 native_id → doc_out 兜底
    p4 = dict(pair, doc_in_id="d5", doc_in_domain="enterprise_mgmt",
              doc_out_title="无书名号的政策标题")
    out4 = build([p4], [], {}, {"d5": ""})
    assert out4["cases"][0]["pair_audit"]["probe_source"] == "title_fallback"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--pairs"); ap.add_argument("--pool")
    ap.add_argument("--meta300"); ap.add_argument("--hashes")
    ap.add_argument("--tier", default="wide", help="wide | strictB（严格档 JSON 是数组，非 jsonl）")
    ap.add_argument("--out"); ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest(); print("selftest ok")
    else:
        if a.pairs.endswith(".json"):
            pairs = json.load(open(a.pairs, encoding="utf-8"))
        else:
            pairs = [json.loads(l) for l in open(a.pairs, encoding="utf-8") if l.strip()]
        pool = json.load(open(a.pool, encoding="utf-8"))
        meta = {r["doc_id"]: r for r in
                (json.loads(l) for l in open(a.meta300, encoding="utf-8") if l.strip())}
        native = {}
        if a.hashes:
            for line in open(a.hashes, encoding="utf-8"):
                if line.strip():
                    r = json.loads(line)
                    if r.get("doc_id") and r.get("native_id"):
                        native[r["doc_id"]] = r["native_id"]
        res = build(pairs, pool, meta, native, tier=a.tier)
        json.dump(res, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(json.dumps(res["_meta"], ensure_ascii=False))
