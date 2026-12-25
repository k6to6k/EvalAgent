"""用麦芽平台的免费 AI 跑一次生成（agent 形态，非 chat/completions）。

平台没有暴露 OpenAI 风格的补全接口（`/api/ai/*` 全是 404）。可用链路是：

    1. POST /api/comm/user/ai/token      取 ai_access_token（约 1 天）
    2. POST /api/session/create          建会话 → session_code
    3. POST /api/demand/create           提需求 → demand_id（异步执行）
    4. POST /api/demand/detail           轮询，结果在 demand.result_summary

注意：这是「麦芽·全栈官」agent，full_auto 执行，除了文本还可能顺手创建
代码项目等 output。适合要内容，不适合要毫秒级纯补全。

用法：
    python scripts/maiya_ai.py --token <mai-portal_token> --prompt "生成3道评测题"
    python scripts/maiya_ai.py --prompt-file q.txt --model GLM-5.3 --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "https://maiya.myaifast.com"
DEFAULT_MODEL = "deepseek-v4.1-flash"


def _post(path: str, body: dict, token: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode(), method="POST")
    req.add_header("token", token)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return {"code": exc.code, "message": exc.read().decode("utf-8", "replace")[:400]}
    except Exception as exc:  # noqa: BLE001
        return {"code": 0, "message": str(exc)[:400]}


def _require_token(args: argparse.Namespace) -> str:
    token = (args.token or os.environ.get("MAIYA_TOKEN", "")).strip()
    if not token:
        sys.exit("需要 token：--token 或环境变量 MAIYA_TOKEN（localStorage 的 mai-portal_token）")
    return token


def ask(prompt: str, *, token: str, model: str = DEFAULT_MODEL,
        poll_seconds: int = 4, max_wait: int = 600, quiet: bool = False) -> dict:
    """跑一次生成，返回 {ok, demand_id, session_code, text, outputs}。"""
    tok = _post("/api/comm/user/ai/token", {}, token)
    if tok.get("code") != 200:
        return {"ok": False, "stage": "ai_token", "error": tok}
    ai_token = (tok.get("data") or {}).get("ai_access_token", "")

    sess = _post("/api/session/create", {"session_name": "maiya-ai-cli"}, token)
    if sess.get("code") != 200:
        return {"ok": False, "stage": "session", "error": sess}
    session_code = (sess.get("data") or {}).get("session_code", "")

    dem = _post("/api/demand/create", {
        "session_code": session_code,
        "demand_type": "test_case",
        "name": "maiya-ai-cli",
        "model_code": model,
        "demand_content": prompt,
    }, token)
    if dem.get("code") != 200:
        return {"ok": False, "stage": "demand", "error": dem}
    demand_id = (dem.get("data") or {}).get("demand_id")

    deadline = time.time() + max_wait
    last_text = ""
    while time.time() < deadline:
        detail = _post("/api/demand/detail",
                       {"demand_id": demand_id, "session_code": session_code}, token)
        data = detail.get("data") or {}
        demand = data.get("demand") or {}
        text = demand.get("result_summary") or ""
        if text and text != last_text:
            last_text = text
            if not quiet:
                print(f"… 生成中，已产出 {len(text)} 字", file=sys.stderr)
        status = demand.get("status")
        # 状态码不稳定：以 result_summary 稳定 + 有终态标记为准
        if text and (status in (2, 3, "2", "3", "done", "success") or
                     not data.get("ai_todos")):
            if not quiet:
                print(f"… 完成 status={status}", file=sys.stderr)
            return {
                "ok": True,
                "demand_id": demand_id,
                "session_code": session_code,
                "model": demand.get("model_code") or model,
                "assistant": demand.get("assistant_name"),
                "text": text,
                "outputs": [
                    {"type": o.get("output_type"), "name": (o.get("output_detail") or {}).get("name")}
                    for o in (data.get("outputs") or [])
                ],
                "ai_token_expires": (tok.get("data") or {}).get("expires_datetime"),
            }
        time.sleep(poll_seconds)
    return {"ok": False, "stage": "timeout", "demand_id": demand_id,
            "session_code": session_code, "partial_text": last_text}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--token", default="", help="mai-portal_token（或 MAIYA_TOKEN）")
    ap.add_argument("--prompt", default="")
    ap.add_argument("--prompt-file", default="")
    ap.add_argument("--model", default=DEFAULT_MODEL,
                    help="deepseek-v4.1-flash / GLM-5.3 / qwen4-max / kimi-k3 …")
    ap.add_argument("--poll", type=int, default=4, help="轮询间隔秒")
    ap.add_argument("--max-wait", type=int, default=600)
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args()

    token = _require_token(args)
    prompt = args.prompt or (
        open(args.prompt_file, encoding="utf-8").read() if args.prompt_file else "")
    if not prompt.strip():
        sys.exit("需要 --prompt 或 --prompt-file")

    result = ask(prompt, token=token, model=args.model,
                 poll_seconds=args.poll, max_wait=args.max_wait)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result.get("ok"):
        print(result["text"])
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
