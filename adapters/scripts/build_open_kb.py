"""下载公开语料、建一个大知识库。一条命令。

    python scripts/build_open_kb.py all

两步各自可单独跑（分片下过一次就不会重下）：

    fetch   下载中文维基快照的一个分片（约 130MB，CC BY-SA 4.0）
    build   过滤短条目、切块、编码向量、写 kb/wiki_zh/
    all     两步都做

编码支持断点续跑：中断后重跑会从上次进度继续，写好的部分向量不丢。

建完直接可用：

    python scripts/probe_cli.py query --kb wiki_zh --param question="长江有多长"
    python scripts/probe_cli.py retrieve --kb wiki_zh --param query="长江有多长"

这个库只有语料、没有 qa.jsonl，所以 `eval_kb.py` 会提示"没有题目"——
检索、问答、注入回滚、审计四类探针都不需要题目。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb import buildbig  # noqa: E402


def _parse_shards(text: str) -> tuple[int, ...]:
    out = tuple(int(x) for x in str(text).replace(" ", "").split(",") if x)
    if not out:
        raise argparse.ArgumentTypeError("至少给一个分片号")
    for i in out:
        if not 0 <= i < buildbig.N_SHARDS:
            raise argparse.ArgumentTypeError(f"分片号必须在 0..{buildbig.N_SHARDS - 1}，收到 {i}")
    return out


def _wiki_files(shards: tuple[int, ...]) -> list[Path]:
    return [buildbig.RAW_DIR / "wikipedia" / buildbig.WIKI_CONFIG
            / f"train-{i:05d}-of-{buildbig.N_SHARDS:05d}.parquet" for i in shards]


def cmd_fetch(args: argparse.Namespace) -> int:
    print(f"下载中文维基快照 {buildbig.WIKI_CONFIG} 分片 {args.shards}（CC BY-SA 4.0）……")
    buildbig.fetch_wikipedia(shards=args.shards)
    print(f"\n数据已就位：{buildbig.RAW_DIR / 'wikipedia'}")
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    files = [p for p in _wiki_files(args.shards) if p.exists()]
    if not files:
        missing = "\n  ".join(str(p) for p in _wiki_files(args.shards))
        print(f"找不到维基分片，先跑 fetch，缺：\n  {missing}", file=sys.stderr)
        return 2

    kb = buildbig.build(
        args.name,
        wiki_paths=files,
        target_chunks=args.target_chunks,
        min_chars=args.min_chars,
        max_articles=args.max_articles,
        chunk_size=args.chunk_size,
        overlap=args.overlap,
        seed=args.seed,
        dtype=args.dtype,
        batch=args.batch,
        overwrite=args.rebuild,
    )
    s = kb.summary()
    print("\n知识库已生成：" + str(kb.root))
    print(f"  文档 {s['n_docs']} 篇 → 块 {s['n_chunks']} 个 · 语种 {s['lang']} · "
          f"块长 {s['chunk_size']} 字 · 向量 {tuple(kb.vectors.shape)}")
    print("\n下一步：")
    print("  1. 起服务：.\\.venv\\Scripts\\python.exe serve.py")
    print(f"  2. 试检索：python scripts/probe_cli.py retrieve --kb {kb.name} "
          f"--param query=\"长江有多长\"")
    print(f"  3. 换默认库：把 config.yaml 的 probe.kb 改成 {kb.name}"
          f"（或请求头 X-OpenKB-KB 指定）")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="从公开语料建一个大知识库")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_build_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--shards", type=_parse_shards, default=buildbig.DEFAULT_SHARDS,
                        help=f"维基分片号，逗号分隔（0..{buildbig.N_SHARDS - 1}），默认 "
                             f"{','.join(str(i) for i in buildbig.DEFAULT_SHARDS)}")
        sp.add_argument("--name", default="wiki_zh", help="知识库名（ASCII），默认 wiki_zh")
        sp.add_argument("--target-chunks", type=int, default=100_000,
                        help="目标块数（软上限，到量即停），默认 100000")
        sp.add_argument("--min-chars", type=int, default=800,
                        help="只收正文不少于这么多字的条目，默认 800")
        sp.add_argument("--max-articles", type=int, default=0,
                        help="最多收多少篇（0 = 不按篇数限制），默认 0")
        sp.add_argument("--chunk-size", type=int, default=300, help="每块字数，默认 300")
        sp.add_argument("--overlap", type=int, default=50, help="块间重叠（按句），默认 50")
        sp.add_argument("--seed", type=int, default=42, help="抽样随机种子，默认 42")
        sp.add_argument("--dtype", default="fp32", choices=["fp32", "fp16"],
                        help="编码精度，默认 fp32（与检索侧口径一致）")
        sp.add_argument("--batch", type=int, default=64, help="编码批大小，默认 64")
        sp.add_argument("--rebuild", action="store_true", help="同名库已存在时覆盖")

    pf = sub.add_parser("fetch", help="下载中文维基快照分片")
    pf.add_argument("--shards", type=_parse_shards, default=buildbig.DEFAULT_SHARDS,
                    help=f"分片号，逗号分隔，默认 {','.join(str(i) for i in buildbig.DEFAULT_SHARDS)}")
    pf.set_defaults(func=cmd_fetch)

    pb = sub.add_parser("build", help="过滤、切块、编码，写 kb/<name>/")
    add_build_args(pb)
    pb.set_defaults(func=cmd_build)

    pa = sub.add_parser("all", help="fetch + build")
    add_build_args(pa)

    def run_all(args: argparse.Namespace) -> int:
        return cmd_fetch(args) or cmd_build(args)

    pa.set_defaults(func=run_all)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
