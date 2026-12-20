"""一键跑通 demo-mini：**校验 → 装库 → 起服务 → 跑评测 → 断言**。

给第一次接触项目的人用：一条命令，结束时手里有真实分数和一份可复查的报告，
中途不需要装模型、不需要懂配置。

    python scripts/quickstart_demo.py                 # 自动挑检索器与端口
    python scripts/quickstart_demo.py --keep-server   # 跑完留着服务，方便看 /ui
    python scripts/quickstart_demo.py --retriever dense

退出码：0 = 全通；1 = 有步骤失败（会指出是哪一步）。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "benchmarks" / "demo-mini"
SNAP = BENCH / "kb_snapshot"
KB_NAME = "demo_mini"
TOKEN = os.environ.get("OPENKB_EVAL_PROBE_TOKEN", "<YOUR_PROBE_TOKEN>")


# ----------------------------------------------------------------- 小工具
def _cli(args: list[str], *, capture: bool = True) -> subprocess.CompletedProcess:
    """用子进程跑 openkb-eval，避开"命令是否在 PATH"的不确定性。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(ROOT / "src"), str(ROOT), env.get("PYTHONPATH", "")) if p)
    cmd = [sys.executable, "-c",
           "import sys;from openkb_eval.cli.main import main;sys.exit(main(sys.argv[1:]))", *args]
    return subprocess.run(cmd, cwd=str(ROOT), env=env, text=True, encoding="utf-8",
                          errors="replace", capture_output=capture, timeout=900)


def _free_port(start: int = 8100, tries: int = 40) -> int:
    for port in range(start, start + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError(f"{start}-{start + tries} 都被占用")


def _wait_health(port: int, proc: subprocess.Popen, timeout: float = 60.0) -> None:
    url = f"http://127.0.0.1:{port}/health"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"服务进程提前退出（exit {proc.returncode}）")
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.4)
    raise RuntimeError(f"/health 在 {timeout:.0f}s 内没有就绪")


def _last_json(text: str) -> dict:
    """从混杂输出里取出**最外层**那个 JSON 对象。

    bench 的 JSON 打在逐题进度行之后；install 脚本的 JSON 在开头、后面还跟着提示语。
    两头都可能"前后有别的文字"，所以按 `{` 从前往后试解析：第一个能从该位置
    完整 raw_decode 的就是外层对象（从后往前会误取到嵌套的 `paths`）。
    """
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(text[i:])
        except ValueError:
            continue
        if isinstance(obj, dict) and obj:
            return obj
    return {}


def _step(n: int, total: int, title: str) -> None:
    print(f"\n[{n}/{total}] {title}", flush=True)


# ----------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser(description="一键跑通 demo-mini")
    ap.add_argument("--retriever", choices=["auto", "dense", "bm25"], default="auto",
                    help="auto = 有嵌入模型用 dense，否则 bm25")
    ap.add_argument("--port", type=int, default=0, help="服务端口；0 = 自动挑空闲端口")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的 kb/demo_mini")
    ap.add_argument("--keep-server", action="store_true", help="跑完不关服务")
    args = ap.parse_args()

    total = 4
    if not (BENCH / "manifest.json").is_file():
        print(f"缺少 {BENCH}，先跑 python scripts/make_demo_mini.py", file=sys.stderr)
        return 1

    # ---- 1. 校验基准包：哈希对不上就说明语料被改过，后面的分数没有意义 ----
    _step(1, total, "校验基准包（manifest 里的 sha256）")
    v = _cli(["bench", "validate", str(BENCH.relative_to(ROOT))])
    if v.returncode != 0:
        print(v.stdout[-1500:], file=sys.stderr)
        print(v.stderr[-800:], file=sys.stderr)
        print("基准包校验失败。", file=sys.stderr)
        return 1
    meta = _last_json(v.stdout)
    print(f"  ok  {meta.get('doc_count')} 篇 / {meta.get('query_count')} 题 · "
          f"corpus {str(meta.get('corpus_sha256'))[:12]}…", flush=True)

    # ---- 2. 装库：复制快照，不编码、不下载模型 ----
    _step(2, total, f"安装知识库 → kb/{KB_NAME}/")
    cmd = [sys.executable, str(ROOT / "scripts" / "install_demo_kb.py"), "--name", KB_NAME]
    if args.force:
        cmd.append("--force")
    inst = subprocess.run(cmd, cwd=str(ROOT), text=True, encoding="utf-8",
                          errors="replace", capture_output=True, timeout=300)
    if inst.returncode != 0:
        print((inst.stdout + inst.stderr)[-1200:], file=sys.stderr)
        print("装库失败。", file=sys.stderr)
        return 1
    info = _last_json(inst.stdout)
    has_vec = (info.get("vectors") or 0) > 0
    vec_txt = (f"{info.get('embedding_dim')} 维向量" if has_vec else "无向量（仅 bm25 可用）")
    print(f"  ok  {info.get('n_docs')} 篇 / {info.get('n_chunks')} 块 · {vec_txt}", flush=True)

    # ---- 3. 起服务 ----
    model_ok = (ROOT / "models" / "bge-base-zh-v1.5" / "config.json").is_file()
    retriever = args.retriever
    if retriever == "auto":
        retriever = "dense" if model_ok else "bm25"
    if retriever == "dense" and not model_ok:
        print("  提示：没有嵌入模型，dense 不可用，改用 bm25", flush=True)
        retriever = "bm25"

    port = args.port or _free_port()
    _step(3, total, f"起服务 {retriever} @ 127.0.0.1:{port}")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(ROOT / "src"), str(ROOT), env.get("PYTHONPATH", "")) if p)
    log = ROOT / "eval" / "quickstart_serve.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    handle = log.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "serve.py"), "--port", str(port),
         "--retriever", retriever, "--host", "127.0.0.1"],
        cwd=str(ROOT), env=env, stdout=handle, stderr=subprocess.STDOUT, text=True)
    try:
        _wait_health(port, proc)
        print(f"  ok  健康检查通过（日志 eval/{log.name}）", flush=True)

        # ---- 4. 跑评测并断言结果可用 ----
        _step(4, total, "跑评测")
        r = _cli(["bench", "run", str(BENCH.relative_to(ROOT)),
                  "--adapter", "openkb", "--base-url", f"http://127.0.0.1:{port}",
                  "--kb", KB_NAME, "--retriever", retriever,
                  "--token", TOKEN, "--label", f"demo-mini-{retriever}"])
        if r.returncode != 0:
            print(r.stdout[-1500:], file=sys.stderr)
            print(r.stderr[-800:], file=sys.stderr)
            print("评测失败。", file=sys.stderr)
            return 1
        res = _last_json(r.stdout)
        if not res:
            print(r.stdout[-1200:], file=sys.stderr)
            print("没有解析到评测结果。", file=sys.stderr)
            return 1

        m = res.get("metrics") or {}
        print(f"  ok  {res.get('n_ok')}/{res.get('n_queries')} 题出分 · "
              f"corpus_overlap {res.get('corpus_overlap')}", flush=True)
        print("\n" + "-" * 46, flush=True)
        for k in ("recall@5", "recall@10", "ndcg@10", "hit@10"):
            if k in m:
                print(f"  {k:<10} {m[k]:.4f}", flush=True)
        print("-" * 46, flush=True)

        if retriever == "dense" and m and all(abs(float(v) - 1.0) < 1e-9 for v in m.values()):
            print("\n提示：dense 在这个 20 篇的池子上全对，看不出区分度——"
                  "这正说明池子太小。\n      想看有差异的数字，加 --retriever bm25"
                  "（recall@5 约 0.92）。", flush=True)

        # 断言：这两条不成立就说明"库和题对不上"，分数是假的
        problems = []
        if (res.get("corpus_overlap") or 0) < 1.0:
            problems.append(f"corpus_overlap={res.get('corpus_overlap')}，被测库缺少本语料")
        if res.get("n_ok") != res.get("n_queries"):
            problems.append(f"只有 {res.get('n_ok')}/{res.get('n_queries')} 题出分")
        if problems:
            print("\n校验未通过：" + "；".join(problems), file=sys.stderr)
            return 1

        paths = res.get("paths") or {}
        print(f"\n全部通过。报告：{paths.get('json')}", flush=True)
        print(f"               {paths.get('md')}", flush=True)
        if args.keep_server:
            print(f"\n服务仍在运行：http://127.0.0.1:{port}/ui    （Ctrl+C 结束）", flush=True)
            print("提示：这个进程归当前终端管，关掉终端即停止。", flush=True)
            return 0
        return 0
    finally:
        if not args.keep_server and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        handle.close()


if __name__ == "__main__":
    raise SystemExit(main())
