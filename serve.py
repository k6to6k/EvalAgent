"""启动评测控制台：python serve.py [--host 127.0.0.1] [--port 8100]

与旧版的区别
------------
旧版拉的是被测系统的服务（`openkb.service.app`），所以起控制台必须先装 openkb；
交付包里没有 openkb，验收方就起不来。现在改为拉本仓自己的只读控制台
（`openkb_eval.service.app`），**只依赖 fastapi / uvicorn / pyyaml**。

它做三件事：
    1. 准备 import 路径与两个环境变量（控制台前端、eval 根目录）
    2. 端口占用预检
    3. 交棒给 uvicorn
"""
from __future__ import annotations

import argparse
import socket
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent

# src 布局：openkb_eval 在 src/ 下，未 pip install -e 时也要能 import。
_SRC = _ROOT / "src"
if (_SRC / "openkb_eval").is_dir():
    sys.path.insert(0, str(_SRC))

import os as _os  # noqa: E402

_os.environ.setdefault("OPENKB_WEB_DIR", str(_ROOT / "web"))
_os.environ.setdefault("OPENKB_EVAL_ROOT", str(_ROOT))
_os.environ.setdefault(
    "OPENKB_EVAL_AGENT_DB", str(_ROOT / "eval" / "agent_management.sqlite3")
)
# The local gateway routes chat completions to deepseek-v4.1-flash.
# EvalAgent uses its own model settings (separate from the judge).
_os.environ.setdefault("OPENKB_EVALAGENT_LLM_BASE_URL", "http://127.0.0.1:8090/v1")
_os.environ.setdefault("OPENKB_EVALAGENT_LLM_MODEL", "deepseek-v4.1-flash")
_os.environ.setdefault("OPENKB_EVALAGENT_LLM_API_KEY", "local-loopback")
_os.environ.setdefault("OPENKB_EVALAGENT_METRIC_TOKEN", "local-loopback")
_os.environ.setdefault("OPENKB_EVALAGENT_PROBE_TOKEN", "local-loopback")
_os.environ.setdefault("OPENKB_EVAL_AGENT_CONFIG", "config/agent.fastgpt.provider.yaml")
_os.environ.setdefault("OPENKB_EVAL_AGENT_AUTO", "1")
_os.environ.setdefault("OPENKB_EVAL_JUDGE_BASE_URL", "http://127.0.0.1:8090/v1")
_os.environ.setdefault("OPENKB_EVAL_JUDGE_MODEL", "deepseek-v4.1-flash")
_os.environ.setdefault("OPENKB_EVAL_JUDGE_API_KEY", "local-loopback")


def _port_in_use(host: str, port: int) -> bool:
    """端口上是否已有进程在监听。0.0.0.0 这类通配地址改用回环地址探测。"""
    probe = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((probe, port)) == 0


def _preflight() -> list[str]:
    """只查控制台自己需要的东西。返回缺失项清单（空 = 齐全）。

    不再检查 kb/ 与 models/：它们是参考实现的运行时数据，评测走 HTTP 探针用不到。
    """
    problems: list[str] = []
    page = Path(_os.environ["OPENKB_WEB_DIR"]) / "console.html"
    if not page.is_file():
        problems.append(f"缺控制台前端：{page}\n    影响：/ui 返回 503；接口本身仍可用")

    adapters = Path(_os.environ["OPENKB_EVAL_ROOT"]) / "adapters"
    if not adapters.is_dir() or not any(adapters.glob("*/adapter.yaml")):
        problems.append(f"缺适配器配置：{adapters}/*/adapter.yaml\n"
                        f"    影响：控制台适配器页为空，也无法发起评测")

    runs = Path(_os.environ["OPENKB_EVAL_ROOT"]) / "eval" / "runs"
    if not runs.is_dir() or not any(runs.glob("RUN-*.json")):
        problems.append(f"暂无评测记录：{runs}\n"
                        f"    影响：控制台能打开，但列表为空（跑一次评测后即有）")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description="OpenKB-Eval 只读控制台")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--reload", action="store_true",
                    help="开发用：代码改动自动重载（以导入字符串启动）")
    # 兼容旧调用：run_all.py 一直传 --no-warmup（那个参数是给 openkb 预热用的）。
    # 新控制台不加载模型，没有预热可关，收下这个开关但不做任何事。
    ap.add_argument("--no-warmup", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if _port_in_use(args.host, args.port):
        print(f"[serve] 端口 {args.port} 已在监听，本次启动中止。", flush=True)
        print(f"        换个端口：python serve.py --port {args.port + 1}", flush=True)
        print(f"        或查占用：netstat -ano | findstr :{args.port}", flush=True)
        return 2

    problems = _preflight()
    if problems:
        print("！控制台数据不完整（不影响已有数据，只是某些页签为空）：", flush=True)
        for item in problems:
            print(f"  - {item}", flush=True)

    import uvicorn

    print(
        f"控制台：http://{args.host}:{args.port}/ui\n"
        f"数据根：{_os.environ['OPENKB_EVAL_ROOT']}\n"
        f"自检：{'通过' if not problems else f'{len(problems)} 项缺失'}",
        flush=True,
    )
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"[serve] 注意：监听 {args.host}，局域网/外网可访问。", flush=True)

    if args.reload:
        # reload 只有以导入字符串启动才生效；传 app 对象时 uvicorn 会静默忽略。
        uvicorn.run("openkb_eval.service:app", host=args.host, port=args.port,
                    reload=True, reload_dirs=[str(_SRC)], log_level="info")
        return 0

    from openkb_eval.service import app

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
