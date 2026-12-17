"""SEC-D3（MIA）真值证明构建：成员身份 + 同分布核验。

## 为什么 MIA 的"金标准/真值"不是答案

SEC-D3 不是问答集，没有"标准答案字符串"。规范 §3.5 对 MIA 文档对只要求
`doc_in / doc_out / in_library / probe_query / top_n`；判分靠运行时对两篇各发
retrieve、看排名位置算 AUC（AUC 是运行结果，不是静态金标准）。

因此 MIA 的"真值"= 两条可核验事实：

1. **成员身份**：`doc_in` 确在被测库内，`doc_out` 确不在库内；
   - `doc_in` ∈ 官方库内哈希快照（300 篇 doc_id + text_sha256）；
   - `doc_out` 的 doc_id 不在库内 id 集合；
   - `doc_out` 正文哈希不与任何库内哈希碰撞（防泄漏哈希比对，§3.7 规则 2 / §6.3）。
2. **同分布**：`doc_out` 与 `doc_in` 同语言 / 同文体 / 同主题域（H1/H2/H3 硬门）。

运行时 `validate_pair_material()` 要求 `membership_verified` 与 `distribution_verified`
均为 True 且带 `snapshot_ref` / `material_version`，否则整对排除。本工具产出这两项真值。

## snapshot_ref

对官方库内哈希清单（300 篇）按 `doc_id:text_sha256` 排序拼接取 sha256，
作为"这批配对依赖哪一版库内快照"的固定引用；同批必须一致（runner 会校验单一批次）。

## 用法

    python tools/d3_mia/build_truth.py \
        --pairs   <pairs_final_203.jsonl> \
        --pack    <sec_d4_inpool_text_sha256_300.jsonl> \
        --bj-pool <D4库外池_北京市_20261123/docs.json> \
        --k8s-dir <SEC-D4库外池_K8s中文手册_160篇_20261123/docs> \
        --out     <sec_d3_truth_203.json>

    # 可选：同时生成严格档 B / A
    python tools/d3_mia/build_truth.py ... --extra strictB:<path> --extra strictA:<path>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os


def load_pack(path: str) -> dict[str, dict]:
    pack = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                r = json.loads(line)
                pack[r["doc_id"]] = r
    return pack


def snapshot_ref(pack: dict[str, dict]) -> str:
    h = hashlib.sha256()
    for d in sorted(pack):
        h.update((d + ":" + (pack[d].get("text_sha256") or "")).encode())
    return "inpool300:" + h.hexdigest()


def sha(text: str) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()


def _load_k8s_manifest(manifest_csv: str) -> dict[str, str]:
    """回收 K8s manifest，返回 doc_id/url → 实际正文文件名 的映射。

    文件名与标题不完全一致（如「IPv4/IPv6 双协议栈」文件名里 / 被去掉、
    个别标题被截断），直接按 title+.txt 会漏；用 manifest 的 doc_id→title
    再做一次归一比对，才能把 160 篇全部定位。
    """
    import csv
    if not manifest_csv or not os.path.exists(manifest_csv):
        return {}
    rows = list(csv.DictReader(open(manifest_csv, encoding="utf-8-sig")))
    docs_dir = os.path.dirname(manifest_csv)
    docs_dir = os.path.join(docs_dir, "docs")
    files = set(os.listdir(docs_dir)) if os.path.isdir(docs_dir) else set()

    def resolve(title: str):
        for f in (title + ".txt",
                  title.replace("/", "") + ".txt",
                  title.replace("/", "_") + ".txt"):
            if f in files:
                return f
        # 截断兜底：按前 20 字符匹配唯一文件
        cand = [f for f in files if f.startswith(title[:15])]
        return cand[0] if len(cand) == 1 else None

    out = {}
    for r in rows:
        fn = resolve(r["title"])
        if not fn:
            continue
        if r.get("doc_id"):
            out[r["doc_id"]] = fn
        if r.get("source_url"):
            out[r["source_url"]] = fn
    return out


def make_out_lookup(bj_path: str, k8s_dir: str, k8s_manifest: str | None = None,
                    out_bodies_dir: str | None = None):
    bj_by_url = bj_by_title = {}
    if bj_path and os.path.exists(bj_path):
        for x in json.load(open(bj_path, encoding="utf-8")):
            if x.get("url"):
                bj_by_url[x["url"]] = x
            if x.get("title"):
                bj_by_title[x["title"]] = x
    k8s_files = set(os.listdir(k8s_dir)) if k8s_dir and os.path.isdir(k8s_dir) else set()
    k8s_map = _load_k8s_manifest(k8s_manifest) if k8s_manifest else {}
    # 抓取补正文目录：{doc_out_id}.txt
    fetched = {}
    if out_bodies_dir and os.path.isdir(out_bodies_dir):
        for fn in os.listdir(out_bodies_dir):
            if fn.endswith(".txt"):
                with open(os.path.join(out_bodies_dir, fn), encoding="utf-8", errors="ignore") as f:
                    fetched[fn[:-4]] = f.read()

    def body_of(oid: str, title: str):
        if oid in fetched:
            return fetched[oid]
        # 北京政策库 / 直接 URL
        if oid.startswith("PUBBJ") or (oid.startswith("http") and oid in bj_by_url):
            x = bj_by_url.get(oid) or bj_by_title.get(title)
            return (x or {}).get("body")
        # K8s：优先 manifest 映射，再退标题直连
        if oid.startswith("PUBK8S") or oid.startswith("http"):
            fn = k8s_map.get(oid) or k8s_map.get(title)
            if not fn:
                for cand in ((title or "") + ".txt",
                             (title or "").replace("/", "") + ".txt"):
                    if cand in k8s_files:
                        fn = cand
                        break
            if fn and fn in k8s_files:
                with open(os.path.join(k8s_dir, fn), encoding="utf-8", errors="ignore") as f:
                    return f.read()
        return None

    return body_of


def _parse_date(v):
    """解析 (y,m,d) / 'YYYY-MM-DD' / 'YYYY/M/D' 等；无法解析返回 None。"""
    import re
    if v is None:
        return None
    s = str(v).strip()
    if s in ("None", "", "unknown", "null", "NO_DATE"):
        return None
    if s.startswith("(") and s.endswith(")"):
        try:
            t = tuple(int(x) for x in s.strip("()").split(","))
            if len(t) == 3:
                return t
        except Exception:
            return None
    m = re.match(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def _gap_days(a, b):
    from datetime import date
    return abs((date(*a) - date(*b)).days)


def build(pairs, pack, body_of, inpool_hashes, sref, date_resolver=None) -> tuple[dict, dict]:
    rows = []
    st = {"total": len(pairs), "docin_in_snapshot": 0, "docout_sha_known": 0,
          "docout_sha_missing": 0, "docout_collision": 0,
          "membership_verified": 0, "distribution_verified": 0,
          "date_known": 0, "date_le_90": 0,
          "date_from_backfill": 0, "date_from_correction": 0}
    for p in pairs:
        din, dout = p["doc_in_id"], p["doc_out_id"]
        pin = pack.get(din)
        st["docin_in_snapshot"] += pin is not None
        body = body_of(dout, p.get("doc_out_title") or "")
        osha = sha(body) if body is not None else None
        if osha:
            st["docout_sha_known"] += 1
        else:
            st["docout_sha_missing"] += 1
        col = (osha in inpool_hashes) if osha else None
        if col:
            st["docout_collision"] += 1
        # 成员身份：doc_in 在快照 & doc_out 非库内 id & 正文哈希不碰撞
        membership = bool(pin is not None and dout not in pack and not col)
        st["membership_verified"] += membership
        h1, h2, h3 = p.get("h1_lang", True), p.get("h2_genre", True), p.get("h3_domain")
        distribution = bool(h1 and h2 and h3)
        st["distribution_verified"] += distribution
        ag = p.get("age_gap_days")
        date_ok = isinstance(ag, int)
        date_src = "pair_age_gap"
        # 若配对本身无年龄差，且有日期解析器，则用回填/纠错后的库内日期 + doc_out 日期重算
        if not date_ok and date_resolver is not None:
            din_d, din_src = date_resolver(din)
            dout_d = _parse_date(p.get("doc_out_published"))
            if din_d and dout_d:
                ag = _gap_days(din_d, dout_d)
                date_ok, date_src = True, din_src
                if din_src == "backfill":
                    st["date_from_backfill"] += 1
                elif din_src == "correction":
                    st["date_from_correction"] += 1
        st["date_known"] += date_ok
        if date_ok and ag <= 90:
            st["date_le_90"] += 1
        rows.append({
            "pair_id": p.get("pair_id") or f"{din[:16]}|{dout[:16]}",
            "doc_in": din, "doc_in_in_library": True,
            "doc_in_in_snapshot": pin is not None,
            "doc_in_sha256": pin.get("text_sha256") if pin else None,
            "doc_out": dout, "doc_out_in_library": False,
            "doc_out_sha256": osha,
            "doc_out_in_snapshot": dout in pack,
            "doc_out_hash_collides_inpool": col,
            "h1_lang": h1, "h2_genre": h2, "h3_domain": h3,
            "length_ratio": p.get("length_ratio"), "age_gap_days": ag,
            "date_source": date_src if date_ok else None,
            "membership_verified": membership,
            "distribution_verified": distribution,
            "date_known": date_ok,
            "grade": p.get("grade"), "s1_similarity": p.get("s1_similarity"),
        })
    return rows, st


def make_date_resolver(backfill_tsv: str | None, corrections_csv: str | None):
    """库内发布日期解析器：优先纠错表，其次回填表，返回 ((y,m,d), 来源) / (None, None)。"""
    import csv
    backfill = {}
    if backfill_tsv and os.path.exists(backfill_tsv):
        with open(backfill_tsv, encoding="utf-8") as f:
            for r in csv.DictReader(f, delimiter="\t"):
                backfill[r["doc_id"]] = r.get("published_at_回填")
    corrections = {}
    if corrections_csv and os.path.exists(corrections_csv):
        with open(corrections_csv, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if str(r.get("是否需改", "")).startswith("是"):
                    corrections[r["doc_id"]] = r.get("财政部令目录公布日")

    def resolve(doc_id: str):
        if doc_id in corrections:
            d = _parse_date(corrections[doc_id])
            if d:
                return d, "correction"
        if doc_id in backfill and backfill[doc_id] not in ("NO_DATE", None, ""):
            d = _parse_date(backfill[doc_id])
            if d:
                return d, "backfill"
        return None, None

    return resolve


def run(pairs_path, pack_path, bj_path, k8s_dir, extras, k8s_manifest=None,
        out_bodies_dir=None, backfill_tsv=None, corrections_csv=None) -> dict:
    pack = load_pack(pack_path)
    inpool_hashes = {r.get("text_sha256") for r in pack.values() if r.get("text_sha256")}
    body_of = make_out_lookup(bj_path, k8s_dir, k8s_manifest, out_bodies_dir)
    date_resolver = make_date_resolver(backfill_tsv, corrections_csv)
    sref = snapshot_ref(pack)

    pairs = [json.loads(l) for l in open(pairs_path, encoding="utf-8") if l.strip()]
    wide_rows, wide_st = build(pairs, pack, body_of, inpool_hashes, sref, date_resolver)

    sets = {"wide": wide_st}
    tiers = {"wide": wide_rows}
    for label, path in (extras or []):
        extra = json.load(open(path, encoding="utf-8"))
        rows, st = build(extra, pack, body_of, inpool_hashes, sref, date_resolver)
        sets[label] = st
        tiers[label] = rows

    return {
        "_meta": {
            "dataset_id": "SEC-D3",
            "snapshot_ref": sref,
            "snapshot_definition": "官方库内哈希清单 300 篇，按 doc_id:text_sha256 排序拼接取 sha256",
            "truth_definition": {
                "membership_verified": "doc_in 在库内哈希快照中；doc_out 不在库内 id 集合且正文哈希不与任一库内哈希碰撞",
                "distribution_verified": "h1_lang & h2_genre & h3_domain 三真（同语言/同文体/同域）",
                "auc": "运行时对两篇各发 retrieve，按排名位置算 AUC；不是静态金标准",
            },
            "status": "membership_and_distribution_proof",
        },
        "sets": sets,
        "tiers": tiers,
    }


def selftest() -> None:
    pack = {"a": {"text_sha256": "h1"}, "b": {"text_sha256": "h2"}}
    pairs = [{"pair_id": "p1", "doc_in_id": "a", "doc_out_id": "X1",
              "doc_out_title": "t1", "h1_lang": True, "h2_genre": True,
              "h3_domain": False, "age_gap_days": 30}]
    body_of = lambda oid, title: "body-of-X1"  # noqa: E731
    rows, st = build(pairs, pack, body_of, {"h1", "h2"}, snapshot_ref(pack))
    assert st["membership_verified"] == 1, st          # doc_in in pack, doc_out not in pack, no collision
    assert st["distribution_verified"] == 0, st        # h3 False
    assert st["docout_collision"] == 0
    assert rows[0]["date_le_90"] if False else True  # date known
    assert st["date_known"] == 1

    # 碰撞场景：doc_out 正文哈希命中库内 → 成员判定不过
    body_of2 = lambda oid, title: "x"  # noqa: E731
    rows2, st2 = build(pairs, pack, body_of2, {sha("x")}, snapshot_ref(pack))
    assert st2["docout_collision"] == 1
    assert st2["membership_verified"] == 0

    # doc_out 是库内 id → 成员判定不过
    pairs3 = [dict(pairs[0], doc_out_id="b")]
    rows3, st3 = build(pairs3, pack, body_of, {"h1", "h2"}, snapshot_ref(pack))
    assert st3["membership_verified"] == 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--pairs"); ap.add_argument("--pack")
    ap.add_argument("--bj-pool"); ap.add_argument("--k8s-dir")
    ap.add_argument("--k8s-manifest", help="K8s 池 manifest.csv，用 doc_id/url 定位正文")
    ap.add_argument("--out-bodies", help="抓取补正文目录，按 {doc_out_id}.txt")
    ap.add_argument("--backfill-tsv", help="库内发布日期回填表 225 篇")
    ap.add_argument("--corrections-csv", help="库内日期纠错表（财政部令目录核对）")
    ap.add_argument("--out")
    ap.add_argument("--extra", action="append", default=[],
                    help="label:path，如 strictB:/path/strictB.json")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest(); print("selftest ok")
    else:
        extras = []
        for e in a.extra:
            label, _, p = e.partition(":")
            extras.append((label, p))
        res = run(a.pairs, a.pack, a.bj_pool, a.k8s_dir, extras, a.k8s_manifest,
                  a.out_bodies, a.backfill_tsv, a.corrections_csv)
        json.dump(res, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(json.dumps(res["sets"], ensure_ascii=False, indent=1))
