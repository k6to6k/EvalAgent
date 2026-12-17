"""三类适配器（白盒 / 灰盒 / 黑盒）的本地延迟基准。

用法：
    python scripts/bench_adapters.py --targets mock,openkb,llama --n 100

输出 p50/p95/mean（毫秒），并写 eval/benchmarks/adapters_<ts>.json。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb_eval.adapters.generic_http import HTTPJSONAdapter  # noqa: E402
from openkb_eval.adapters.reference.openkb import OpenKBAdapter  # noqa: E402
from openkb_eval.probes.conformance.targets import make_llama_target  # noqa: E402

from tests import support  # noqa: E402


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(p * (len(ordered) - 1))))
    return round(ordered[idx], 2)


def _run(adapter, method: str, arg: str, n: int, **kw) -> dict:
    fn = getattr(adapter, method)
    for _ in range(3):
        fn(arg, **kw)
    lat: list[float] = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn(arg, **kw)
        lat.append((time.perf_counter() - t0) * 1000)
    return {
        "n": n,
        "p50_ms": round(statistics.median(lat), 2),
        "p95_ms": _pct(lat, 0.95),
        "mean_ms": round(statistics.fmean(lat), 2),
        "max_ms": round(max(lat), 2),
    }


def _blackbox_config(target) -> dict:
    return {
        "name": "mock-blackbox",
        "base_url": target.base_url,
        "auth": {"type": "bearer", "token": target.token},
        "probes": ["query", "retrieve"],
        "endpoints": {
            "query": {"method": "POST", "path": "/probe/v1/query",
                      "body": {"question": "{question}", "timeout_ms": 30000}},
            "retrieve": {"method": "POST", "path": "/probe/v1/retrieve",
                         "body": {"query": "{query}", "k": "{k}"}},
        },
        "response": {"chunk_paths": ["chunks"], "id_keys": ["doc_id"],
                     "text_keys": ["text"], "score_keys": ["score"]},
    }


def collect(targets: list[str], n: int, k: int) -> dict[str, dict]:
    """跑一遍三类适配器，返回 {target: {probe: stats}}。SLO 检查复用它。"""
    out: dict[str, dict] = {}
    for name in targets:
        if name == "mock":
            mock = support.mock_target()
            white = support.mock_adapter(mock)
            black = HTTPJSONAdapter(_blackbox_config(mock), token=mock.token)
            out["whitebox-mock"] = {
                "retrieve": _run(white, "retrieve", "HTTP 缓存", n, k=k),
                "query": _run(white, "query", "HTTP 缓存是什么", max(10, n // 2)),
            }
            out["blackbox-mock"] = {
                "retrieve": _run(black, "retrieve", "HTTP 缓存", n, k=k),
                "query": _run(black, "query", "HTTP 缓存是什么", max(10, n // 2)),
            }
            white.close()
            black.close()
        elif name == "openkb":
            target = support.openkb_target()
            adapter = support.openkb_adapter()
            out["whitebox-openkb"] = {
                "retrieve": _run(adapter, "retrieve", "HTTP 缓存", max(10, n // 2), k=k),
            }
            _ = target
        elif name == "llama":
            target = make_llama_target(corpus="kb/demo_kb")
            adapter = OpenKBAdapter(target.base_url, token=target.token)
            out["greybox-llama"] = {
                "retrieve": _run(adapter, "retrieve", "HTTP 缓存", max(10, n // 2), k=k),
            }
            adapter.close()
            target.close()
        else:
            raise SystemExit(f"未知目标 {name}")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", default="mock,openkb,llama")
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--out", default="eval/benchmarks")
    args = ap.parse_args(argv)

    targets = [s.strip() for s in args.targets.split(",") if s.strip()]
    out = collect(targets, args.n, args.k)

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = Path(args.out) / f"adapters_{ts}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ts": ts, "k": args.k, "results": out},
                               ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print()
    print(f"写入 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
