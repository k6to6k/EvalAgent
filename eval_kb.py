"""跑一次批量评测。

    python eval_kb.py                                   # 人员日报库，dense + extract
    python eval_kb.py --kb wiki_zh --retriever dense
    python eval_kb.py --all                             # 全部库 × 2 个检索器

结果写到 eval/results/<kb>__<retriever>__<mode>__k<k>.{json,csv}
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb import config, evalkit, kbstore  # noqa: E402


def main() -> None:
    cfg = config.load()
    ap = argparse.ArgumentParser(description="OpenKB 批量评测")
    ap.add_argument("--kb", default="wiki_zh", help="知识库名，或 --all")
    ap.add_argument("--all", action="store_true", help="对全部知识库跑一遍")
    ap.add_argument("--retriever", default=cfg["retrieval"]["retriever"],
                    choices=["dense", "bm25"])
    ap.add_argument("--mode", default="extract", choices=["extract", "llm"], help="答案生成方式")
    ap.add_argument("--top-k", type=int, default=int(cfg["retrieval"]["top_k"]))
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--tag", default="", help="结果文件名前缀，例如 baseline")
    ap.add_argument("--out", default="eval/results")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = config.ROOT / out_dir

    targets = [args.kb] if not args.all else kbstore.list_kbs()
    summaries = []
    for kb_name in targets:
        try:
            res = evalkit.run(
                kb_name,
                retriever=args.retriever,
                answer_mode=args.mode,
                top_k=args.top_k,
                limit=args.limit,
                out_dir=out_dir,
                tag=args.tag,
            )
        except (KeyError, ValueError) as exc:
            print(f"[{kb_name}] 跳过：{exc}", file=sys.stderr, flush=True)
            continue
        summaries.append(res["summary"])
        if not args.quiet:
            s = res["summary"]
            print(
                f"[{kb_name}] n={s['n']} hit@{args.top_k}={s['hit_at_k']} "
                f"recall@{args.top_k}={s['recall_at_k']} mrr={s['mrr']} "
                f"f1={s['f1']} abstain={s['abstain_rate']}",
                flush=True,
            )
    if args.all:
        print(json.dumps(summaries, ensure_ascii=False, indent=2))
    print(f"\n结果目录：{out_dir}")


if __name__ == "__main__":
    main()
