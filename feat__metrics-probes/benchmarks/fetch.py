"""公共基准集获取脚本。

**只对 ``commercial_ok=true`` 的语料提供自动获取**；禁商用或需人工确认许可的语料
一律不下载，只打印出处与许可说明（工程规划 §11.1 R5、协议 §1.3 语料分发边界）。

用法::

    python benchmarks/fetch.py --list
    python benchmarks/fetch.py --corpus fiqa --dest benchmarks/fiqa
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

MANIFEST = Path(__file__).resolve().parent / "manifest.json"


def load_manifest() -> dict[str, Any]:
    """读取并解析语料清单。"""
    with MANIFEST.open(encoding="utf-8") as fh:
        data: dict[str, Any] = json.load(fh)
    return data


def list_corpora(manifest: dict[str, Any]) -> None:
    """打印清单摘要。"""
    for item in manifest.get("corpora", []):
        flag = "可自动获取" if item.get("commercial_ok") is True and item.get("bundled") else "禁止自动获取"
        print(f"{item['corpus_id']:<16}{flag:<12}{item.get('license') or '未核定':<12}{item['source_url']}")


def fetch(corpus_id: str, manifest: dict[str, Any], dest: Path | None) -> int:
    """获取指定语料；不可自动获取时返回非零退出码并说明原因。"""
    corpus = next((c for c in manifest.get("corpora", []) if c["corpus_id"] == corpus_id), None)
    if corpus is None:
        print(f"unknown corpus: {corpus_id}", file=sys.stderr)
        return 2
    if not (corpus.get("commercial_ok") is True and corpus.get("bundled") is True):
        print(
            f"{corpus_id} 不允许自动获取：{corpus.get('notes', '')}\n来源：{corpus['source_url']}",
            file=sys.stderr,
        )
        return 3
    # TODO(M4): 实现随仓语料的完整性校验（SHA256SUMS）与解包；当前骨架阶段只做路由判断。
    print(f"{corpus_id} 已随仓提供，路径：{dest or corpus['path']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenKB-Eval 公共基准集获取")
    parser.add_argument("--list", action="store_true", help="列出全部语料与许可状态")
    parser.add_argument("--corpus", help="语料标识，如 fiqa")
    parser.add_argument("--dest", type=Path, help="下载目标目录")
    args = parser.parse_args(argv)

    manifest = load_manifest()
    if args.list or not args.corpus:
        list_corpora(manifest)
        return 0
    return fetch(args.corpus, manifest, args.dest)


if __name__ == "__main__":
    raise SystemExit(main())
