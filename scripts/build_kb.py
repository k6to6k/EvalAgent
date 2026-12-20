"""从文件夹建一个知识库。一条命令。

    python scripts/build_kb.py --name 我的库 --from 资料/

`资料/` 里放 .txt / .md 就行，子目录也会递归读。生成 `kb/我的库/`：
docs.jsonl / chunks.jsonl / vectors.npy / meta.json。

想先看切块效果、暂时不花时间算向量：加 `--no-embed`（首次检索时会自动补）。
已经有同名库要覆盖：加 `--rebuild`。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb import buildkb, kbstore  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="从一个文件夹的 .txt/.md 生成知识库")
    p.add_argument("--name", required=True, help="知识库名，也就是 kb/ 下的文件夹名")
    p.add_argument("--from", dest="src", required=True, help="放文档的文件夹")
    p.add_argument("--title", default="", help="库的显示名（默认同 --name）")
    p.add_argument("--lang", default="", choices=["", "zh", "en"], help="语种，默认按内容判断")
    p.add_argument("--chunk-size", type=int, default=0, help="每块字数，默认中文 300 / 英文 1200")
    p.add_argument("--overlap", type=int, default=-1, help="块间重叠（按句），默认 50")
    p.add_argument("--no-embed", action="store_true", help="只写文本，暂不算向量")
    p.add_argument("--rebuild", action="store_true", help="同名库已存在时覆盖")
    args = p.parse_args(argv)

    folder = Path(args.src)
    if not folder.is_dir():
        print(f"找不到文件夹：{folder}", file=sys.stderr)
        return 2

    docs = buildkb.read_docs_from_folder(folder)
    if not docs:
        print(f"{folder} 里没有 .txt / .md 文件", file=sys.stderr)
        return 2

    try:
        kb = buildkb.build_kb(
            args.name, docs, title=args.title, lang=args.lang,
            chunk_size=args.chunk_size or None,
            chunk_overlap=None if args.overlap < 0 else args.overlap,
            encode=not args.no_embed, overwrite=args.rebuild,
        )
    except (ValueError, FileExistsError) as exc:
        print(f"建库失败：{exc}", file=sys.stderr)
        return 2

    s = kb.summary()
    print(f"知识库已生成：{kb.root}")
    print(f"  文档 {s['n_docs']} 篇 → 块 {s['n_chunks']} 个 · 语种 {s['lang']} · "
          f"块长 {s['chunk_size']} 字")
    print(f"  向量：{'已算好' if kb.vectors is not None else '未算（首次检索时自动补）'}")
    print("\n下一步：")
    print(f"  1. 起服务：  .\\.venv\\Scripts\\python.exe serve.py")
    print(f"  2. 试一句：  python scripts/probe_cli.py query --kb {kb.name} "
          f"--param question=\"你想问的第一句话\"")
    print(f"  3. 换默认库：把 config.yaml 的 probe.kb 改成 {kb.name}（或请求头 X-OpenKB-KB 指定）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
