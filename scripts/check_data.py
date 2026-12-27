"""检查运行时数据目录是否齐全：`kb/` 与 `models/`。

    python scripts/check_data.py                     # 检查仓库根目录
    python scripts/check_data.py --root D:\\OpenKB    # 检查别的副本

这两份数据不进 Git（`.gitignore`），克隆后默认不存在。缺什么就打印什么，
并给出对应的恢复命令；恢复说明见 `docs/数据目录缺失与恢复.md`。

退出码：0 = 必需数据齐全；1 = 有缺失。
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 跑测试 / 打真机必须要的；pub_zh_v1 只影响公共基线集与 README 里的示例
REQUIRED_KBS = ("demo_kb", "wiki_zh")
OPTIONAL_KBS = ("pub_zh_v1",)
MODEL_FILES = ("config.json", "tokenizer.json")
WEIGHT_FILES = ("pytorch_model.bin", "model.safetensors")

HINTS = {
    "models": [
        "huggingface-cli download BAAI/bge-base-zh-v1.5 --local-dir models/bge-base-zh-v1.5",
        "modelscope download --model BAAI/bge-base-zh-v1.5 --local_dir models/bge-base-zh-v1.5",
        "或从有数据的同事那里拷贝 models/bge-base-zh-v1.5/（约 391 MB）",
    ],
    # demo_kb 原用 samples/ 秒建；samples 已于 2026-12-08 移出，改为从门面库拷贝
    "demo_kb": ["从 D:/openkb-facade/kb/ 拷贝现成库，或 build_kb.py --from <自有资料>"],
    "pub_zh_v1": ["python scripts/bench_build_kb.py --bench benchmarks/pub-zh-wiki-v1 --name pub_zh_v1"],
    "wiki_zh": ["python scripts/build_open_kb.py all    # 下载分片并建库，约 28 分钟"],
}


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} GB"


def _size(path: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    return total


def _model_problem(model: Path) -> str | None:
    if not model.is_dir():
        return "目录不存在"
    for name in MODEL_FILES:
        if not (model / name).is_file():
            return f"缺 {name}"
    if not any((model / name).is_file() for name in WEIGHT_FILES):
        return "缺权重（pytorch_model.bin / model.safetensors）"
    return None


def _kb_problem(kb: Path) -> str | None:
    if not kb.is_dir():
        return "目录不存在"
    if not (kb / "meta.json").is_file():
        return "缺 meta.json"
    for name in ("docs.jsonl", "chunks.jsonl"):
        if not (kb / name).is_file():
            return f"缺 {name}"
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="检查 kb/ 与 models/ 是否齐全")
    ap.add_argument("--root", default=str(ROOT), help="仓库根目录（默认本脚本所在仓库）")
    args = ap.parse_args(argv)
    root = Path(args.root).expanduser().resolve()

    print(f"检查目录：{root}")
    if not (root / "formal_server.py").is_file():
        print("这不是 OpenKB-Eval 仓库根目录：找不到 formal_server.py", flush=True)
        return 1

    failures: list[str] = []
    notes: list[str] = []

    # ---------- models
    zh = root / "models" / "bge-base-zh-v1.5"
    problem = _model_problem(zh)
    if problem:
        failures.append("models")
        print(f"[缺失] models/bge-base-zh-v1.5  {problem}")
    else:
        print(f"[就绪] models/bge-base-zh-v1.5  {_human(_size(zh))}")

    en = root / "models" / "bge-base-en-v1.5"
    if _model_problem(en):
        notes.append("models/bge-base-en-v1.5 不存在：只有建英文库时才需要，日常可忽略")
    else:
        print(f"[就绪] models/bge-base-en-v1.5  {_human(_size(en))}（可选）")

    # ---------- kb
    for name in REQUIRED_KBS + OPTIONAL_KBS:
        kb = root / "kb" / name
        problem = _kb_problem(kb)
        if problem:
            if name in REQUIRED_KBS:
                failures.append(name)
                print(f"[缺失] kb/{name}  {problem}")
            else:
                print(f"[可选缺失] kb/{name}  {problem}（只影响公共基线集）")
            continue
        extra = ""
        if not (kb / "vectors.npy").is_file():
            extra = "，无 vectors.npy（首次检索自动重建）"
        if not (kb / "qa.jsonl").is_file():
            extra += "，无 qa.jsonl（题集视图不可用）"
        print(f"[就绪] kb/{name}  {_human(_size(kb))}{extra}")

    if failures:
        print("\n缺少必需数据，按下面任选一条恢复（见 docs/数据目录缺失与恢复.md）：")
        shown: set[str] = set()
        for key in failures:
            if key in shown:
                continue
            shown.add(key)
            label = "models/bge-base-zh-v1.5" if key == "models" else f"kb/{key}"
            print(f"\n  {label}:")
            for line in HINTS[key]:
                print(f"    {line}")
        return 1

    if notes:
        for note in notes:
            print(f"[提示] {note}")
    print("\n数据齐全：可以跑 `python -m unittest discover -s tests -t .` 与 `python serve.py`。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
