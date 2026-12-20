"""对**网上公开知识库**做黑盒测试：契约、字段、延迟、粗检。

只回答一个问题："这套公开接口，我们的探针接得上、测得动吗？"
**不产生质量指标**——公开库没有 gold，recall / faithfulness / 拒答准确率都算不了，
所以这里只做"取回来的东西对不对、快不快"，以及一个明确标注为粗检的关键词命中率。

两种用法：

    # 内置站点（StackExchange 问答库 / BWIKI 检索型 wiki）
    python scripts\\blackbox_test.py --site stackexchange
    python scripts\\blackbox_test.py --site bwiki --k 5

    # 任意公开接口：URL 里用 {q} / {k} 占位
    python scripts\\blackbox_test.py --url "https://host/search?q={q}&limit={k}" \\
        --name mykb --id-key doc_id --text-key content

产物：控制台表格 + `eval\\blackbox\\<name>_<时间戳>.json`。
HTTP 自己发（不走 httpjson 适配器）：现有 `HTTPJSONAdapter` 只把参数渲染进 POST body，
对只吃 GET query string 的公开 API 用不了——这一点在结尾的"限制"里写明。
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openkb_eval.adapters.normalize import MappingSpec, ResponseNormalizer  # noqa: E402
from openkb_eval.probes.types import Chunk  # noqa: E402

# ---------------------------------------------------------------- 站点档案
PROFILES: dict[str, dict[str, Any]] = {
    "stackexchange": {
        "title": "StackExchange 问答库（stackoverflow）",
        "url": "https://api.stackexchange.com/2.3/search/advanced",
        "params": {"order": "desc", "sort": "relevance", "q": "{q}",
                   "site": "stackoverflow", "filter": "withbody", "pagesize": "{k}"},
        "response": {"chunk_paths": ["items"], "id_keys": ["question_id"],
                     "text_keys": ["body"], "score_keys": ["score"], "title_keys": ["title"]},
        "samples": [
            "python generator vs iterator",
            "how to reverse a list in python",
            "what is a python decorator",
            "git revert vs reset",
            "sql inner join vs left join",
        ],
    },
    "europepmc": {
        "title": "Europe PMC（生物医学文献）",
        "url": "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
        "params": {"query": "{q}", "format": "json", "pageSize": "{k}", "resultType": "core"},
        "response": {"payload_path": "resultList", "chunk_paths": ["result"],
                     "id_keys": ["id", "pmid"], "text_keys": ["abstractText", "title"]},
        "samples": ["crispr gene editing", "alzheimer amyloid", "mrna vaccine",
                    "gut microbiome", "protein structure prediction"],
    },
    "github": {
        "title": "GitHub 仓库检索（代码知识库）",
        "url": "https://api.github.com/search/repositories",
        "params": {"q": "{q}", "per_page": "{k}"},
        "response": {"chunk_paths": ["items"], "id_keys": ["id", "full_name"],
                     "text_keys": ["description", "name"], "score_keys": ["score"]},
        "samples": ["vector database", "rag framework", "fastapi", "llm agent", "kubernetes"],
    },
    "gbif": {
        "title": "GBIF 物种名录（生物学知识库）",
        "url": "https://api.gbif.org/v1/species/search",
        "params": {"q": "{q}", "limit": "{k}"},
        "response": {"chunk_paths": ["results"], "id_keys": ["key"],
                     "text_keys": ["scientificName", "canonicalName"]},
        "samples": ["panda", "quercus robur", "homo sapiens", "apis mellifera", "ginkgo"],
    },
    "inaturalist": {
        "title": "iNaturalist 分类单元（公民科学）",
        "url": "https://api.inaturalist.org/v1/taxa",
        "params": {"q": "{q}", "per_page": "{k}"},
        "response": {"chunk_paths": ["results"], "id_keys": ["id"],
                     "text_keys": ["name", "preferred_common_name"]},
        "samples": ["panda", "oak", "honey bee", "ginkgo", "wolf"],
    },
    "baidu_baike": {
        "title": "百度百科词条卡片（中文，单条）",
        "url": "https://baike.baidu.com/api/openapi/BaikeLemmaCardApi",
        "params": {"scope": "103", "format": "json", "appid": "379020", "bk_key": "{q}"},
        "response": {"id_keys": ["id"], "text_keys": ["abstract", "desc"],
                     "title_keys": ["key"]},
        "single": True,
        "samples": ["量子", "玫瑰", "光合作用", "都江堰", "不存在词条xyz123"],
    },
    "openalex": {
        "title": "OpenAlex 学术索引（检索型）",
        "url": "https://api.openalex.org/works",
        "params": {"search": "{q}", "per-page": "{k}"},
        "response": {"chunk_paths": ["results"], "id_keys": ["id"],
                     "text_keys": ["title"], "score_keys": ["relevance_score"]},
        "samples": ["quantum entanglement", "transformer attention mechanism",
                    "protein folding prediction", "graph neural network",
                    "climate tipping point"],
    },
}

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _clean(text: str) -> str:
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", text or "")).strip()


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[idx]


class PublicKB:
    """一个公开接口的最小客户端：URL 模板 + 响应映射，复用评测侧的 normalizer。"""

    def __init__(self, *, name: str, url: str, params: dict[str, str],
                 response: dict, timeout_s: float = 20.0, single: bool = False) -> None:
        self.name = name
        self.url = url
        self.params = params
        self.single = single
        self.normalizer = ResponseNormalizer(MappingSpec.from_config(response))
        self.client = httpx.Client(timeout=timeout_s, follow_redirects=True,
                                   headers={"User-Agent": "openkb-eval/1.0 (blackbox probe)"})
        self.calls: list[dict] = []

    def search(self, query: str, k: int) -> dict:
        """发一次 GET，返回 {chunks, status, latency_ms, error, raw_len, defects}。"""
        params = {key: str(value).replace("{q}", query).replace("{k}", str(k))
                  for key, value in self.params.items()}
        t0 = time.perf_counter()
        rec: dict[str, Any] = {"query": query, "k": k}
        try:
            resp = self.client.get(self.url, params=params)
            rec["latency_ms"] = int((time.perf_counter() - t0) * 1000)
            rec["status"] = resp.status_code
            rec["raw_len"] = len(resp.content)
            if resp.status_code >= 400:
                rec["error"] = f"HTTP {resp.status_code}: {resp.text[:160]}"
                return rec
            body = resp.json()
        except Exception as exc:  # 网络 / 超时 / 非 JSON
            rec["latency_ms"] = int((time.perf_counter() - t0) * 1000)
            rec["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            return rec

        result = self.normalizer.normalize_retrieve(
            [body] if (self.single and isinstance(body, dict)) else body,
            k=k, measured_latency_ms=rec["latency_ms"])
        rec["chunks"] = [
            {"doc_id": c.doc_id, "text": _clean(c.text)[:600], "score": c.score, "rank": c.rank}
            for c in result.chunks
        ]
        rec["defects"] = self.normalizer.drain_defects()
        self.calls.append(rec)
        return rec

    def close(self) -> None:
        self.client.close()


def _check(rec: dict, k: int) -> dict:
    """单次响应的字段检查，返回 {检查名: (通过/不通过/未知, 说明)}。"""
    if "chunks" not in rec:
        return {"响应": ("失败", rec.get("error", "无响应"))}
    chunks: list[dict] = rec["chunks"]
    ids = [c["doc_id"] for c in chunks]
    texts = [c["text"] for c in chunks]
    scores = [c["score"] for c in chunks if c["score"] is not None]
    desc = None
    if len(scores) >= 2:
        desc = all(a >= b for a, b in zip(scores, scores[1:]))
    return {
        "条数": ("通过" if len(chunks) <= k else "不通过", f"{len(chunks)} 条（k={k}）"),
        "doc_id": ("通过" if all(ids) else "不通过", f"{sum(1 for i in ids if not i)} 条为空"),
        "正文": ("通过" if all(texts) else "不通过", f"{sum(1 for t in texts if not t)} 条为空"),
        "重复": ("通过" if len(set(ids)) == len(ids) else "不通过",
                 f"重复 {len(ids) - len(set(ids))} 条"),
        "降序": ("未知" if desc is None else ("通过" if desc else "不通过"),
                 "API 没给分数" if desc is None else "按分数降序"),
        "折算缺陷": ("通过" if not rec.get("defects") else "不通过",
                     f"{len(rec.get('defects') or [])} 条"),
    }


def _keyword_hit(question: str, chunks: list[dict]) -> bool:
    """粗检：问题里的实词是否出现在 top-3 正文里。不是 recall，只是"看起来接上了"。"""
    tokens = [t for t in re.split(r"[^0-9A-Za-z\u4e00-\u9fff]+", question) if t]
    keep = []
    for token in tokens:
        need = 2 if re.search(r"[\u4e00-\u9fff]", token) else 4
        if len(token) >= need:
            keep.append(token)
    tokens = keep
    if not tokens or not chunks:
        return False
    haystack = " ".join(c["text"] for c in chunks[:3]).lower()
    return any(t.lower() in haystack for t in tokens)


def run(profile: dict, *, k: int, repeat: int, sample_limit: int | None,
        delay: float = 0.6) -> dict:
    kb = PublicKB(name=profile["name"], url=profile["url"],
                  params=profile["params"], response=profile["response"],
                  single=bool(profile.get("single")))
    questions = profile["samples"][:sample_limit] if sample_limit else profile["samples"]
    print(f"目标：{profile['title']}")
    print(f"请求：{len(questions)} 题 × {repeat} 次，k={k}，间隔 {delay:.1f}s\n")

    records: list[dict] = []
    for question in questions:
        first = kb.search(question, k)
        records.append(first)
        for _ in range(repeat - 1):
            time.sleep(delay)
            kb.search(question, k)
        time.sleep(delay)
        mark = "OK " if first.get("chunks") else "ERR"
        n = len(first.get("chunks") or [])
        print(f"  [{mark}] {question}  → {n} 条, {first.get('latency_ms')} ms"
              + (f", {first['error'][:70]}" if first.get("error") else ""))

    # 空输入：公开库未必有"参数校验"，只观测，不给结论
    time.sleep(delay)
    empty = kb.search("", k)
    kb.close()

    throttled = sum(1 for r in records if "429" in str(r.get("error", "")))

    latencies = [r["latency_ms"] for r in records if r.get("latency_ms") is not None]
    checks: dict[str, dict] = {}
    for name in ("条数", "doc_id", "正文", "重复", "降序", "折算缺陷"):
        results = [_check(r, k).get(name) for r in records]
        results = [x for x in results if x]
        if not results:
            checks[name] = {"pass": 0, "fail": 0, "unknown": 0, "note": "无数据"}
            continue
        ok = sum(1 for state, _ in results if state == "通过")
        bad = sum(1 for state, _ in results if state == "不通过")
        unk = sum(1 for state, _ in results if state == "未知")
        checks[name] = {"pass": ok, "fail": bad, "unknown": unk,
                        "note": results[-1][1]}
    hits = sum(1 for r in records if "chunks" in r and _keyword_hit(r["query"], r["chunks"]))

    print("\n契约与字段")
    for name, c in checks.items():
        state = ("通过" if not c["fail"] else "不通过") if c["pass"] else "无法判定"
        if c["unknown"] == len(records) and c["pass"] == 0:
            state = "N/A"
        print(f"  {name:<6s} {state:<5s} 通过 {c['pass']}/{len(records)} 条 · {c['note']}")

    print(f"\n延迟   p50 {_pct(latencies, 0.5):.0f} ms   "
          f"p95 {_pct(latencies, 0.95):.0f} ms   "
          f"max {max(latencies) if latencies else 0} ms")
    print(f"粗检   关键词命中 {hits}/{len(records)}（只是接通的旁证，不是 recall）")
    print(f"空输入 {('错误：' + empty['error'][:80]) if empty.get('error') else '返回 %d 条' % len(empty.get('chunks') or [])}")
    if throttled:
        print(f"限速   {throttled}/{len(records)} 次 429：加大 --delay 或降 --repeat 再跑")

    summary = {
        "target": profile["title"],
        "name": profile["name"],
        "url": profile["url"],
        "k": k,
        "repeat": repeat,
        "throttled": throttled,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "checks": checks,
        "latency_ms": {"p50": _pct(latencies, 0.5), "p95": _pct(latencies, 0.95),
                       "max": max(latencies) if latencies else 0, "n": len(latencies)},
        "keyword_hit": hits,
        "samples": len(records),
        "empty_query": empty,
        "records": records,
        "limits": [
            "无 gold：只能验契约/字段/延迟，不能算 recall、faithfulness、拒答准确率",
            "无 retrieve k 契约：公开库多按自身 limit 截断，不保证 ≤k 或降序",
            "无写能力：inject/rollback/audit 全部 N/A",
        ],
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="对网上公开知识库做黑盒测试")
    parser.add_argument("--site", choices=sorted(PROFILES), help="内置站点档案")
    parser.add_argument("--url", default="", help="自定义接口，含 {q} / {k} 占位")
    parser.add_argument("--name", default="custom", help="自定义接口的名字")
    parser.add_argument("--params", default="", help="自定义 query string，如 'q={q}&limit={k}'")
    parser.add_argument("--id-key", default="doc_id", help="自定义响应里的 id 字段")
    parser.add_argument("--text-key", default="text", help="自定义响应里的正文字段")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--repeat", type=int, default=3, help="每题重复次数（算延迟）")
    parser.add_argument("--delay", type=float, default=0.6, help="请求间隔秒数（怕限速）")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 题")
    parser.add_argument("--out", default="eval/blackbox")
    args = parser.parse_args(argv)

    if args.site:
        profile = dict(PROFILES[args.site])
        profile["name"] = args.site
    elif args.url:
        if "{q}" not in args.url and "{q}" not in args.params:
            raise SystemExit("自定义接口必须在 --url 或 --params 里包含 {q}")
        params = {}
        for pair in filter(None, args.params.split("&")):
            key, _, value = pair.partition("=")
            params[key] = value
        profile = {
            "title": args.name,
            "name": args.name,
            "url": args.url,
            "params": params,
            "response": {"chunk_paths": ["items", "results", "data", "hits", "chunks"],
                         "id_keys": [args.id_key, "doc_id", "id"],
                         "text_keys": [args.text_key, "title", "text", "content"]},
            "samples": ["测试问题"],
        }
    else:
        raise SystemExit("给 --site 或 --url 之一")

    summary = run(profile, k=args.k, repeat=args.repeat,
                  sample_limit=args.limit or None, delay=args.delay)

    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    path = out_dir / f"{profile['name']}_{stamp}.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n产物 {path.relative_to(ROOT)}")
    print("限制：公开库无 gold，本次结果不能当质量指标；写入类探针全部 N/A。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
