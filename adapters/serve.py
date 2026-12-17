"""启动 OpenKB HTTP 服务：python serve.py [--host 127.0.0.1] [--port 8100] [--no-warmup]"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb import config, kbstore  # noqa: E402

DOC = "docs/数据目录缺失与恢复.md"


def _model_path() -> Path:
    return config.model_path(config.load()["embedding"]["model_zh"])


def _preflight() -> bool:
    """启动先看运行时数据在不在：缺了当场说清楚怎么补，别等第一次提问才 500。"""
    problems: list[str] = []

    model = _model_path()
    if not (model / "config.json").is_file():
        problems.append(
            f"缺嵌入模型：{model}\n"
            f"    下载：huggingface-cli download BAAI/bge-base-zh-v1.5 --local-dir {model}\n"
            f"    或从有数据的同事那里拷 models/bge-base-zh-v1.5/（约 391 MB）"
        )

    if not config.KB_DIR.is_dir() or not any(config.KB_DIR.glob("*/meta.json")):
        problems.append(
            f"缺知识库：{config.KB_DIR}（目录不存在或里面没有 */meta.json）\n"
            f"    最小可用：python scripts/build_kb.py --name demo_kb --from samples\n"
            f"    拷现成的：kb/wiki_zh（421 MB）与 kb/pub_zh_v1（32 MB）"
        )

    if not problems:
        return True

    print("！运行时数据不完整：/ui 能打开，但真实问答、检索与部分测试会失败。", flush=True)
    for item in problems:
        print(f"  - {item}", flush=True)
    print(f"  完整恢复办法见 {DOC}；自检：python scripts/check_data.py", flush=True)
    return False


def main() -> None:
    c = config.load()["server"]
    ap = argparse.ArgumentParser(description="OpenKB 检索/问答服务")
    ap.add_argument("--host", default=c["host"])
    ap.add_argument("--port", type=int, default=int(c["port"]))
    ap.add_argument("--reload", action="store_true")
    ap.add_argument("--no-warmup", action="store_true",
                    help="不在启动时加载嵌入模型（第一次提问会慢二十来秒）")
    args = ap.parse_args()

    ready = _preflight()

    if ready and not args.no_warmup:
        print("预热嵌入模型……（只需一次，约二三十秒）", flush=True)
        spent = kbstore.warmup()
        print(f"预热完成，用时 {spent}s。", flush=True)
    elif not ready:
        print("已跳过模型预热（数据不完整）。", flush=True)

    import uvicorn

    from openkb.service import app

    print(f"服务地址：http://{args.host}:{args.port}    控制台：/ui    接口文档：/docs", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, reload=args.reload, log_level="info")


if __name__ == "__main__":
    main()
