"""给知识库出题：抽样块、追加题、校验 qa.jsonl。出题本身由人（或模型）读原文来写。

    python scripts/qa_tool.py sample --n 200 --per-batch 10
    python scripts/qa_tool.py append --from qa_batches/out_01.jsonl
    python scripts/qa_tool.py check --kb wiki_zh --min-n 170

sample 把 10 万块里能出题的块按固定种子抽出来，每 10 块写一个
qa_batches/batch_XX.txt（自带写题规则和模板，单独打开就能用）。

append 先把一小批题整体校验（chunk_id 在不在库里、答案是否逐字出自原文、
qid 有没有重），有一条不合格就一条都不写——坏的题进不了库。

check 复核整份文件，出题过程中每批都要跑一次。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb import config, kbstore, qatool  # noqa: E402


def _print_problems(rep: dict) -> None:
    for w in rep["warnings"]:
        print(f"  提醒  {w}")
    for e in rep["errors"]:
        print(f"  ✗ {e}", file=sys.stderr)


def cmd_sample(args: argparse.Namespace) -> int:
    kb_root = config.KB_DIR / args.kb
    chunks = kb_root / "chunks.jsonl"
    if not chunks.exists():
        print(f"找不到 {chunks}（知识库名对吗？{kbstore.list_kbs()}）", file=sys.stderr)
        return 2
    out = Path(args.out)
    if not out.is_absolute():
        out = config.ROOT / out

    print(f"读 {chunks}，挑能出题的块……")
    st = qatool.sample(chunks, out, n=args.n, seed=args.seed,
                       per_batch=args.per_batch, min_len=args.min_len)
    print(f"  可出题 {st['usable']} 块，抽 {st['sampled']} 块 → {st['batches']} 批"
          f"（每批 {st['per_batch']} 块，种子 {st['seed']}）")
    if st["excluded"]:
        print(f"  已经出过题、这次跳过的块：{st['excluded']} 块")
    print(f"  写到 {st['out_dir']}")
    print(f"\n下一个动作：读 {Path(st['out_dir']) / 'batch_01.txt'}，把这一批的题写成 "
          f"qa_batches/out_01.jsonl，再跑：\n"
          f"  python scripts\\qa_tool.py append --from qa_batches/out_01.jsonl")
    return 0


def cmd_append(args: argparse.Namespace) -> int:
    rep = qatool.append(Path(args.from_file), args.kb)
    _print_problems(rep)
    if rep["errors"]:
        print(f"\n{len(rep['errors'])} 个问题，这一批没有写入（改完再 append 一次）",
              file=sys.stderr)
        return 1
    print(f"  写入 {rep['appended']} 题，现在共 {rep['total']} 题")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    rep = qatool.check(args.kb, min_n=args.min_n, update_meta=args.update_meta)
    if Path(rep["path"]).exists():
        print(f"[qatool] {rep['path']}：{rep['n']} 题")
        if rep["types"]:
            parts = " / ".join(f"{k} {v}" for k, v in sorted(rep["types"].items()))
            print(f"  类型  {parts}")
            print(f"  覆盖  {rep['n_docs']} 篇文档（gold 块所属文档去重）")
    _print_problems(rep)
    if rep["errors"]:
        print(f"\n{len(rep['errors'])} 个问题没通过，改完再跑一次 check", file=sys.stderr)
        return 1
    print("  ✓ 全部通过：chunk_id 都存在，reference_answer 都能在原文里逐字找到")
    if "meta" in rep:
        print(f"  ✓ 已更新 {args.kb}/meta.json：n_qa={rep['meta']['n_qa']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="给知识库出题：抽样块、追加题、校验 qa.jsonl")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("sample", help="按固定种子抽样，写成 qa_batches/batch_XX.txt")
    ps.add_argument("--kb", default="wiki_zh", help="知识库名，默认 wiki_zh")
    ps.add_argument("--n", type=int, default=200, help="总共抽多少个块（=目标题数），默认 200")
    ps.add_argument("--per-batch", type=int, default=10, help="每批多少块，默认 10")
    ps.add_argument("--seed", type=int, default=20261101, help="抽样种子，默认 20261101")
    ps.add_argument("--min-len", type=int, default=qatool.MIN_LEN,
                    help=f"块至少多少字，默认 {qatool.MIN_LEN}")
    ps.add_argument("--out", default="qa_batches", help="批次文件目录，默认 qa_batches")
    ps.set_defaults(func=cmd_sample)

    pa = sub.add_parser("append", help="把一批新题校验后追加进 qa.jsonl")
    pa.add_argument("--from", dest="from_file", required=True,
                    help="这一批题的文件，一行一个 JSON 对象（如 qa_batches/out_01.jsonl）")
    pa.add_argument("--kb", default="wiki_zh", help="知识库名，默认 wiki_zh")
    pa.set_defaults(func=cmd_append)

    pc = sub.add_parser("check", help="复核整份 qa.jsonl 的字段、chunk_id 与答案出处")
    pc.add_argument("--kb", default="wiki_zh", help="知识库名，默认 wiki_zh")
    pc.add_argument("--min-n", type=int, default=0, help="至少要有多少题（0 = 不限）")
    pc.add_argument("--update-meta", action="store_true",
                    help="校验通过后把 meta.json 的 n_qa / gold_rule 一并更新")
    pc.set_defaults(func=cmd_check)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
