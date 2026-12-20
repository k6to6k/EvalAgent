"""把 `benchmarks/demo-mini/kb_snapshot/` 安装成一个可检索的知识库。

    python scripts/install_demo_kb.py                # → kb/demo_mini/
    python scripts/install_demo_kb.py --name my_demo # 自定义库名

为什么单独一个脚本：`bench_build_kb` 要从 corpus 重新分块 + 编码，而这里不想
让使用者先装 2 GB 的 torch。快照里已经有分好的块和现成的 768 维向量，复制过去
即可被 `kbstore` 直接加载，`--no-embed` 之外的路径都省了。

只写文件，不启动服务。下一步见 benchmarks/demo-mini/README.md。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb import config  # noqa: E402

SNAP = ROOT / "benchmarks" / "demo-mini" / "kb_snapshot"
#: vectors.npy 单独处理：二进制文件在某些代码托管/工作区接口里传不上去，
#: 缺它时可以从 kb/wiki_zh 按块号重新抽一份。
FILES = ("docs.jsonl", "chunks.jsonl", "meta.json")


def _vectors_from_source(chunks_path: Path) -> tuple[object, str] | tuple[None, str]:
    """快照里没有 vectors.npy 时的兜底：从 kb/wiki_zh 按 chunk_id 抽取。

    向量和 wiki_zh 是同一个模型产物，行序与 chunks.jsonl 一致，所以按块号
    直接取行即可，不需要重新编码。
    """
    src = Path(config.KB_DIR) / "wiki_zh"
    vpath = src / "vectors.npy"
    cpath = src / "chunks.jsonl"
    if not (vpath.is_file() and cpath.is_file()):
        return None, f"{src} 里没有 vectors.npy / chunks.jsonl"

    import numpy as np

    wanted: list[str] = []
    with chunks_path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                wanted.append(str(json.loads(line).get("chunk_id")))
    if not wanted:
        return None, "快照 chunks.jsonl 是空的"

    rows: dict[str, int] = {}
    with cpath.open(encoding="utf-8") as f:
        for idx, line in enumerate(f):
            if not line.strip():
                continue
            cid = str(json.loads(line).get("chunk_id"))
            if cid in set(wanted):
                rows[cid] = idx
    missing = [c for c in wanted if c not in rows]
    if missing:
        return None, f"{len(missing)} 个块在 {src} 里找不到（如 {missing[0]}）"

    vectors = np.load(vpath, mmap_mode="r")
    if vectors.shape[0] <= max(rows.values()):
        return None, f"vectors 只有 {vectors.shape[0]} 行，块号越界"
    picked = np.asarray(vectors[[rows[cid] for cid in wanted]], dtype=np.float32)
    return picked, f"从 kb/wiki_zh 按块号抽取（{picked.shape[0]}×{picked.shape[1]}）"


def main() -> int:
    ap = argparse.ArgumentParser(description="安装 demo-mini 知识库快照")
    ap.add_argument("--name", default="demo_mini", help="目标库名（只能 ASCII）")
    ap.add_argument("--force", action="store_true", help="覆盖同名库")
    args = ap.parse_args()

    if not SNAP.is_dir():
        print(f"缺少快照目录：{SNAP}\n先跑 python scripts/make_demo_mini.py", file=sys.stderr)
        return 1
    missing = [f for f in FILES if not (SNAP / f).is_file()]
    if missing:
        print(f"快照不完整，缺：{', '.join(missing)}", file=sys.stderr)
        return 1

    dest = Path(config.KB_DIR) / args.name
    if dest.exists() and not args.force:
        print(f"{dest} 已存在。加 --force 覆盖，或换一个 --name。", file=sys.stderr)
        return 1
    if args.force:
        # 覆盖时必须清掉旧向量：这次可能补不出向量，留着旧文件会让库"看起来有向量"
        (dest / "vectors.npy").unlink(missing_ok=True)
    dest.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copy2(SNAP / name, dest / name)

    packaged = SNAP / "vectors.npy"
    if packaged.is_file():
        shutil.copy2(packaged, dest / "vectors.npy")
        vector_note = "随包提供"
    else:
        vec, vector_note = _vectors_from_source(dest / "chunks.jsonl")
        if vec is None:
            # 没有向量不等于不能用：bm25 只读 chunks 文本。只是 dense 会不可用。
            vector_note = f"缺失（{vector_note}）—— 仅能 bm25，dense 不可用"
            print(f"！没有 vectors.npy，且无法从源库补齐：{vector_note}", file=sys.stderr)
            print("  该库仍可被 bm25 检索；要跑 dense，请在带 kb/wiki_zh 的机器上"
                  "重新生成或单独拷入 vectors.npy。", file=sys.stderr)
        else:
            import numpy as np

            np.save(dest / "vectors.npy", vec)

    meta = json.loads((dest / "meta.json").read_text(encoding="utf-8"))
    n_chunks = sum(1 for line in (dest / "chunks.jsonl").open(encoding="utf-8") if line.strip())
    vpath = dest / "vectors.npy"
    print(json.dumps({
        "kb": args.name,
        "root": str(dest),
        "n_docs": meta.get("n_docs"),
        "n_chunks": n_chunks,
        "embedding_dim": meta.get("embedding_dim"),
        "vectors": vpath.stat().st_size if vpath.is_file() else 0,
        "vectors_source": vector_note,
    }, ensure_ascii=False, indent=2))
    print("\n下一步：\n"
          "  1) 起服务      python serve.py --port 8100\n"
          f"  2) 跑评测      openkb-eval bench run benchmarks/demo-mini "
          f"--adapter openkb --base-url http://127.0.0.1:8100 --kb {args.name} --retriever bm25")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
