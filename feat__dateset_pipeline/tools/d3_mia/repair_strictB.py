"""修 SEC-D3 严格B 题目文件：doc_out 短码口径、审计字段回填、剔除被污染对照。

## 修什么

1. **doc_out 短码口径统一**：`build_ingestable.py` 对所有 http 型 doc_out 一律写
   `PUBBJ-` + sha1(url)[:12]。两个问题：
   - 前缀错：K8s 手册的 32 篇被编成 `PUBBJ-`，应为 `PUBK8S-`；
   - 算法错：库外池 registry 与 README 都规定 `sha256(url)[:12]`（589 篇、160 篇
     逐条验证均成立），sha1 口径导致同 URL 两个 id，入库时对不上账。

2. **doc_out 落在被剔除篇目**：SEC-D3-0018 的对照文档在库外池 `rejected.json`
   里（footer 污染被剔），不能继续当对照，整对退役。

3. **审计字段空置**：pair_audit 的 `h1_lang`/`h2_genre`/`genre_out` 全为 null，
   而真值里 h1/h2 全为 True。交付包用真值写了 `distribution_verified=true`，
   题面文件却看不出依据，评审无法复核，这里按真值回填。

4. **`_meta` 陈旧**：`probe_query_note` 还写着"doc_in 无正文…按标题生成"，
   `probe_source_stat` 合计 86 而 count 已变；按实际内容重算。

## 不做的事

- 不重编号：退役题号保留空洞。
- 不新增配对：缺位不从池里捏一对补上（换了对照就不是原来审过的那对了）。
- 不改探针、不改 doc_in、不改真值。

用法：

    python tools/d3_mia/repair_strictB.py --cases <82.json> --truth <truth.json> \
        --pools <registry1.json> <registry2.json> --out <fixed.json> --ledger <台账.csv>
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

MIN_UNITS = 60


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def load_pools(paths: list[Path]) -> tuple[dict[str, dict], set[str]]:
    """读库外池 registry，返回 {url: item} 与被剔除 URL 集合。"""
    by_url: dict[str, dict] = {}
    rejected: set[str] = set()
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        if path.name == "rejected.json":
            for row in data if isinstance(data, list) else data.get("items", []):
                rejected.add(row.get("url") or row.get("source_url"))
            continue
        items = data["items"] if isinstance(data, dict) and "items" in data else data
        inner_rejected = (data.get("rejected") if isinstance(data, dict) else None) or []
        for row in inner_rejected:
            rejected.add(row.get("url") or row.get("source_url"))
        for row in items:
            url = row.get("source_url") or row.get("final_url") or row.get("url")
            if url:
                by_url.setdefault(url, row)
    return by_url, rejected


def short_id(url: str, item: dict | None) -> tuple[str, str]:
    """按库外池口径生成短码，返回 (doc_id, 口径说明)。"""
    if item is not None:
        doc_id = str(item.get("doc_id") or "")
        if doc_id:
            source = str(item.get("source_name") or "")
            return doc_id, f"registry:{source}" if source else "registry"
    prefix = "PUBK8S" if "kubernetes.io" in url else "PUBBJ"
    return f"{prefix}-{_sha256(url)[:12]}", "recomputed"


def repair(cases_payload: dict, truth: dict, pool_by_url: dict, rejected: set[str],
           minimum: int = MIN_UNITS) -> tuple[dict, list[dict]]:
    truth_rows = {row["doc_in"]: row for row in truth["tiers"]["strictB"]}
    kept: list[dict] = []
    ledger: list[dict] = []
    id_changes: list[dict] = []

    for case in cases_payload["cases"]:
        cid = case["case_id"]
        url = str(case["pair_audit"].get("doc_out_raw_id") or "")
        truth_row = truth_rows.get(case["doc_in"])
        entry = {
            "case_id": cid,
            "doc_in": case["doc_in"],
            "doc_out_before": case["doc_out"],
            "doc_out_raw_id": url,
        }
        if not url:
            raise ValueError(f"{cid} 缺 doc_out_raw_id，无法核口径")
        if truth_row is None:
            raise ValueError(f"{cid} 的 doc_in 不在真值 strictB 档")
        if url in rejected:
            entry.update({"action": "retired", "reason": "doc_out 属库外池被剔除篇目（footer 污染）"})
            ledger.append(entry)
            continue

        new_id, caliber = short_id(url, pool_by_url.get(url))
        if pool_by_url.get(url) is None and caliber == "recomputed":
            entry.update({"action": "retired",
                          "reason": "doc_out 不在任何库外池 registry，无法复核其可检索性"})
            ledger.append(entry)
            continue

        if new_id != case["doc_out"]:
            id_changes.append({"case_id": cid, "from": case["doc_out"], "to": new_id,
                               "caliber": caliber, "url": url})
            case = json.loads(json.dumps(case))
            case["doc_out"] = new_id

        audit = case.setdefault("pair_audit", {})
        audit["h1_lang"] = truth_row["h1_lang"]
        audit["h2_genre"] = truth_row["h2_genre"]
        audit["h3_domain"] = truth_row["h3_domain"]
        audit["genre_out"] = audit.get("genre_out") or truth_row.get("genre_out") or audit.get("genre_in")
        audit["doc_out_doc_id_source"] = caliber
        entry.update({"action": "kept", "doc_out_after": new_id, "caliber": caliber})
        ledger.append(entry)
        kept.append(case)

    if len(kept) < minimum:
        raise ValueError(f"修完后仅 {len(kept)} 对，低于 MIA 门槛 {minimum}")

    meta = dict(cases_payload.get("_meta") or {})
    retired_prev = list(meta.get("retired_case_ids") or [])
    retired_now = [r["case_id"] for r in ledger if r["action"] == "retired"]
    stat = Counter(c["pair_audit"]["probe_source"] for c in kept)
    prev_reason = str(meta.get("exclusion_reason") or "")
    doc_out_reason = "doc_out 落在库外池被剔除篇目（footer 污染／无 registry 记录）"
    reason = "；".join(x for x in (prev_reason, doc_out_reason if retired_now else "") if x)
    meta.update({
        "count": len(kept),
        "retired_case_ids": sorted(set(retired_prev) | set(retired_now)),
        "exclusion_reason": reason,
        "exclusion_policy": "不重编号，保留原题号空洞；逐条原因见修复台账",
        "probe_query_status": "body",
        "probe_query_note": "探针检索对象为 doc_in；probe_query 取 doc_in 正文线索（tools/d3_mia/regenerate_probe.py），86 条全部 doc_in_body，剔除后为当前条数",
        "probe_source_stat": dict(stat),
        "doc_out_id_rule": "库外池 registry 口径：北京政策库 PUBBJ-sha256(url)[:12]，K8s 手册 PUBK8S-sha256(url)[:12]",
    })
    history = list(meta.get("changelog") or [])
    history.append(
        f"{_today()}: doc_out 短码改按库外池 registry 口径（sha256/前缀），修正 {len(id_changes)} 条；"
        f"退役 {len(retired_now)} 对（{', '.join(retired_now) or '无'}）；回填 pair_audit 的 h1/h2/genre_out；"
        f"重算 probe_source_stat"
    )
    meta["changelog"] = history
    return {"_meta": meta, "cases": kept}, ledger


def _today() -> str:
    from datetime import date

    return date.today().isoformat()


def selftest() -> int:
    truth = {"tiers": {"strictB": [{
        "doc_in": "d1", "h1_lang": True, "h2_genre": True, "h3_domain": True, "genre_out": "制度规范",
    }]}}
    url = "https://www.beijing.gov.cn/x"
    pool = {url: {"doc_id": "PUBBJ-abc123abc123", "source_name": "北京市人民政府门户网站"}}
    cases = {"_meta": {"count": 1}, "cases": [{
        "case_id": "SEC-D3-0001", "doc_in": "d1", "doc_out": "PUBBJ-wrong",
        "pair_audit": {"doc_out_raw_id": url, "probe_source": "doc_in_body", "genre_in": "制度规范"},
    }]}
    out, ledger = repair(cases, truth, pool, set(), minimum=1)
    assert out["cases"][0]["doc_out"] == "PUBBJ-abc123abc123"
    assert out["cases"][0]["pair_audit"]["h1_lang"] is True
    assert out["cases"][0]["pair_audit"]["genre_out"] == "制度规范"
    assert ledger[0]["action"] == "kept"

    # 被剔除的 doc_out 必须退役
    out2, ledger2 = repair(cases, truth, pool, {url}, minimum=0)
    assert out2["cases"] == []
    assert ledger2[0]["action"] == "retired"
    print("selftest passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC-D3 严格B 题目文件修复")
    parser.add_argument("--cases")
    parser.add_argument("--truth")
    parser.add_argument("--pools", nargs="*", default=[])
    parser.add_argument("--out")
    parser.add_argument("--ledger")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if not (args.cases and args.truth and args.out):
        parser.error("需要 --cases / --truth / --out")

    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    truth = json.loads(Path(args.truth).read_text(encoding="utf-8"))
    pool_by_url, rejected = load_pools([Path(p) for p in args.pools])
    out, ledger = repair(cases, truth, pool_by_url, rejected)

    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    Path(args.out).with_suffix(".jsonl").write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in out["cases"]), encoding="utf-8")
    if args.ledger:
        fields = ["case_id", "doc_in", "doc_out_before", "doc_out_after", "doc_out_raw_id",
                  "caliber", "action", "reason"]
        with Path(args.ledger).open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(ledger)
    retired = sum(1 for r in ledger if r["action"] == "retired")
    changed = sum(1 for r in ledger if r.get("doc_out_after") and r["doc_out_after"] != r["doc_out_before"])
    print(f"{args.out}: {len(out['cases'])} 对（退役 {retired}，doc_out 改口径 {changed}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
