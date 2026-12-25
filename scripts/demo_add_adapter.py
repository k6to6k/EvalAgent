#!/usr/bin/env python
"""现场演示：新增一个适配器并接入评测。

流程：
    1. 展示 adapters/demo-kb/adapter.yaml 的关键配置块
    2. 用 CLI 注册适配器（adapter register）
    3. 按名字跑 capability / query / retrieve
    4. 说明：同一份配置可直接交给 metrics_run_adapter 做指标评测

用法：
    C:\\Python312\\python.exe scripts\\demo_add_adapter.py
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openkb_eval.adapters.sdk import adapter_from_registry  # noqa: E402


def _section(title: str) -> None:
    print("\n" + "=" * 82, flush=True)
    print(title, flush=True)
    print("=" * 82, flush=True)


def _run_cli(*args: str) -> None:
    cmd = [sys.executable, "-m", "openkb_eval", *args]
    print("$ " + " ".join(f'"{a}"' if " " in a else a for a in cmd), flush=True)
    subprocess.run(cmd, cwd=ROOT, check=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="新增适配器演示")
    ap.add_argument("--config", default=str(ROOT / "adapters" / "demo-kb" / "adapter.yaml"))
    ap.add_argument("--name", default="demo_kb")
    ap.add_argument("--question", default="研究生网上评教的系统网址是什么？")
    args = ap.parse_args()
    config_path = Path(args.config)

    import yaml

    if not config_path.is_file():
        raise SystemExit(f"找不到示例适配器配置：{config_path}")
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    name = str(cfg.get("name") or args.name)

    _section("1. 新增适配器 = 复制模板 + 改四个块")
    print(f"配置文件：{config_path}", flush=True)
    print(f"  name={name}  version={cfg.get('version')}  probe_version={cfg.get('probe_version')}", flush=True)
    print(f"  modes={cfg.get('modes')}  probes={cfg.get('probes')}", flush=True)
    print(f"  base_url={cfg.get('base_url')}", flush=True)
    print("  endpoints:", flush=True)
    for probe, ep in (cfg.get("endpoints") or {}).items():
        print(f"    {probe}: {str(ep.get('method', 'POST')).upper()} {ep.get('path')}", flush=True)
    response = cfg.get("response") or {}
    print(f"  response：answer_paths={response.get('answer_paths')}  "
          f"chunk_paths={response.get('chunk_paths')}  id_keys={response.get('id_keys')}", flush=True)
    print(f"  fields：{cfg.get('fields')}", flush=True)
    print("  提示：换成别的知识库时，只改 base_url / endpoints / response / fields，"
          "其余先别动。", flush=True)

    _section("2. 注册到本地适配器表（之后可按名字使用）")
    _run_cli("adapter", "register", "--config", str(config_path))
    _run_cli("adapter", "list")

    _section("3. capability：先看这份接入能测什么")
    adapter = adapter_from_registry(name)
    layer = adapter.probe_layer
    manifest = layer.manifest()
    try:
        print(f"probes={manifest.probes}  modes={manifest.modes}", flush=True)
        reachable, na = manifest.metrics()
        print(f"能力矩阵（旧 26 项口径）：可达 {len(reachable)} 项；"
              f"显式 N/A {len(na)} 项", flush=True)
        print("（最终 36 项台账由引擎按能力逐项出值或显式 N/A。）", flush=True)
        for mid, reason in list(na.items())[:5]:
            print(f"  N/A {mid}: {reason}", flush=True)

        _section("4. 用刚登记的适配器跑 query / retrieve")
        res = layer.retrieve(args.question, k=2)
        print(f"retrieve：chunks={len(res.chunks)}  latency_ms={res.latency_ms}", flush=True)
        for i, c in enumerate(res.chunks, 1):
            snippet = " ".join(str(c.text or "").split())[:80]
            print(f"  {i}. doc_id={c.doc_id}  score={c.score}  {snippet!r}", flush=True)
        q = layer.query(args.question, trace=True)
        print(f"query：refusal={q.refusal}  citations={len(q.citations)}", flush=True)
        print(f"answer：{str(q.answer)[:220]}", flush=True)

        _section("5. 下一步：直接交给指标评测")
        print(f"  python scripts/metrics_run_adapter.py --adapter {name} "
              f"--qa eval/datasets/LOCAL-2026/qa.jsonl", flush=True)
        print("  黑盒只声明 query/retrieve：注入/审计相关的指标会显示 N/A，不会伪造。", flush=True)
        return 0
    finally:
        adapter.close()


if __name__ == "__main__":
    raise SystemExit(main())
