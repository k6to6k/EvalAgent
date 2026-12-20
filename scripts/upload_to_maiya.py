"""把本地代码逐个文件上传到麦芽工作区（maiya.myaifast.com）的指定分支。

    # 1) 先看要传哪些（不写任何东西）
    python scripts/upload_to_maiya.py --branch 1964 --root src --dry-run

    # 2) 真正上传（cookie 从环境变量读，别写进命令行历史）
    set MAIYA_COOKIE=<从浏览器复制的 Cookie 整串>
    python scripts/upload_to_maiya.py --branch 1964 --root src

    # 3) 断了就接着传（已成功的记在 .upload-state.json 里，不会重传）
    python scripts/upload_to_maiya.py --branch 1964 --root src --resume

**为什么不用页面点**：一个目录几十上百个文件，页面上逐个新建/粘贴正文既慢又容易漏。
平台自己的前端走的就是这几个 JSON 接口，脚本等价于把浏览器里的操作重复一遍。

**鉴权**：站点是"Bearer token 放 localStorage"那一路，不是 Cookie 会话——
前端拦截器每次请求都加 ``token`` 与 ``Authorization: Bearer <token>`` 两个头
（token 取自 `localStorage['mai-portal_token']`）。

    Edge → F12 → Application → Local Storage → mai-portal_token → 复制值
    set MAIYA_TOKEN=eyJhbGciOi...

也可以用 `--token`/`--cookie` 直接传。两者都给时都发，便于排查是哪一种生效。

**接口选择**：先读 `--endpoint`（默认 working_tree_save）。不同版本字段名可能不同，
所以第一次上传成功后会把"哪个接口 + 哪套字段"记进 state，后续全部沿用；
若第一个接口返回非 0，自动换下一个候选再试，并打印实际用了哪个。
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://maiya.myaifast.com"
API = f"{BASE}/api"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"

#: 候选接口，(路径, 额外字段组合)。按"最像前端行为"的顺序排。
ENDPOINTS: list[tuple[str, str]] = [
    ("/dev/system_project/branch/working_tree_save", "file_path+content"),
    ("/dev/project/branch/update-code", "file_path+content"),
    ("/dev/system_project/branch/working_tree_save", "path+content"),
    ("/session/file_update", "file_path+content"),
]

SKIP_DIRS = {"__pycache__", ".git", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".idea", ".venv"}
#: 这个平台的包络是 ``{"code": 200, "message": "成功"}``，不是 0。
#: 早期版本按 0 判成功，结果把上传成功的文件全记成失败（文件其实已经写进去了）。
OK_CODES = (0, 200)

SKIP_SUFFIX = {".pyc", ".pyo", ".so", ".dll", ".dylib", ".npy", ".pt", ".bin", ".zip", ".png", ".jpg"}


def _auth(args: argparse.Namespace) -> dict[str, str]:
    """组装鉴权头。token 是主路径（前端就是这么发的），Cookie 作为附加/兜底。"""
    token = (os.environ.get(args.token_env, "") or args.token or "").strip()
    cookie = (os.environ.get(args.cookie_env, "") or "").strip()
    if not cookie and args.cookie_file:
        p = Path(args.cookie_file)
        if p.is_file():
            cookie = p.read_text(encoding="utf-8").strip()
    if not token and not cookie:
        sys.exit(
            f"没有登录态。请提供 token：环境变量 {args.token_env} 或 --token。\n"
            f"取法：Edge 打开目标页面 → F12 → Application → Local Storage → "
            f"mai-portal_token，复制值（很长的一串）。\n"
            f"也可以在 Network 里任选一个 api 请求，看 Request Headers 的 "
            f"`token:` 或 `Authorization: Bearer ...`。")
    headers: dict[str, str] = {}
    if token:
        headers["token"] = token
        headers["Authorization"] = f"Bearer {token}"
    if cookie:
        headers["Cookie"] = " ".join(cookie.split())
    return headers


def _post(path: str, payload: dict, auth: dict[str, str], *, timeout: int = 60) -> tuple[int, dict]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{API}{path}", data=body, method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": UA,
            "Referer": f"{BASE}/workspace",
            "Origin": BASE,
            **auth,
        })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:            # 4xx/5xx 也带 JSON，别直接抛
        text = exc.read().decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        return -1, {"message": f"网络错误：{exc.reason}"}
    try:
        data = json.loads(text)
    except ValueError:
        return -1, {"message": text[:200]}
    return int(data.get("code", -1)), data


def _payload(kind: str, branch: int, remote_path: str, content: str, project: int | None) -> dict:
    base = {"branch_id": branch, "content": content}
    if kind == "path+content":
        base["path"] = remote_path
    else:
        base["file_path"] = remote_path
    if project is not None:
        base["project_id"] = project
    return base


def collect(root: Path, *, only: str = "", prefix: str = "",
            excludes: list[str] | None = None,
            skips: list[str] | None = None) -> list[tuple[Path, str]]:
    """返回 [(本地路径, 远端路径)]。远端路径带前导 `/`，与平台示例 `/.env.example` 一致。"""
    out: list[tuple[Path, str]] = []
    base = root if root.is_dir() else root.parent
    for path in sorted(root.rglob("*")) if root.is_dir() else [root]:
        if not path.is_file():
            continue
        parts = set(path.parts)
        if parts & SKIP_DIRS or path.suffix.lower() in SKIP_SUFFIX:
            continue
        if "egg-info" in str(path):
            continue
        if only and only not in path.as_posix():
            continue
        # 按**路径段**排除，不做子串匹配：--exclude kb 不该顺手把 openkb/ 也排掉。
        if any(seg in path.relative_to(base).parts for seg in excludes if seg):
            continue
        # 文件级跳过：按相对路径做通配匹配（如 --skip "*.npy" --skip "*.bak"），
        # 用来只传知识库的文本部分、不传几千万字节的向量与备份。
        rel_posix = path.relative_to(base).as_posix()
        if any(fnmatch.fnmatch(rel_posix, pat) for pat in skips or [] if pat):
            continue
        rel = path.relative_to(base).as_posix()
        out.append((path, f"{prefix}/{rel}".replace("//", "/")))
    return out


def _state_path() -> Path:
    return Path(os.environ.get("TEMP", ".")) / "maiya-upload-state.json"


def _load_state() -> dict:
    p = _state_path()
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            return {}
    return {}


def _save_state(state: dict) -> None:
    _state_path().write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="把目录逐个文件上传到麦芽工作区分支")
    ap.add_argument("--branch", type=int, required=True, help="分支 id（示例里是 1964）")
    ap.add_argument("--project", type=int, default=0, help="项目 id（436），可选")
    ap.add_argument("--root", default="src", help="要上传的本地目录或单文件")
    ap.add_argument("--prefix", default="", help="远端路径前缀，如 /openkb-eval")
    ap.add_argument("--only", default="", help="只传路径含该子串的文件")
    ap.add_argument("--skip", action="append", default=[],
                    help="跳过匹配这些通配符的文件（可多次），如 --skip '\''*.npy'\'' --skip '\''*.bak'\''")
    ap.add_argument("--exclude", action="append", default=[],
                    help="跳过这些目录/路径片段（可多次），如 --exclude kb --exclude models")
    ap.add_argument("--limit", type=int, default=0, help="最多传几个（调试用）")
    ap.add_argument("--endpoint", default="", help="指定接口路径，默认自动选")
    ap.add_argument("--token", default="", help="登录 token（localStorage 的 mai-portal_token）")
    ap.add_argument("--token-env", default="MAIYA_TOKEN")
    ap.add_argument("--cookie", default="", help="可选：额外的 Cookie 串")
    ap.add_argument("--cookie-env", default="MAIYA_COOKIE")
    ap.add_argument("--cookie-file", default="")
    ap.add_argument("--resume", action="store_true", help="跳过 state 里已成功的文件")
    ap.add_argument("--dry-run", action="store_true", help="只列清单，不发请求")
    ap.add_argument("--check", action="store_true", help="只用只读接口验一次登录态，不写任何东西")
    ap.add_argument("--sleep", type=float, default=0.12, help="每次请求间隔秒数")
    args = ap.parse_args()

    root = Path(args.root)
    if not root.exists():
        print(f"路径不存在：{root}", file=sys.stderr)
        return 2
    # 前缀按"相对片段"理解（src / openkb-eval）。写成 /src 会被 Git Bash 的
    # MSYS 路径转换吃掉，变成 D:/.../src —— 这不是脚本能控的，索性只收相对形式。
    prefix = f"/{args.prefix.strip('/')}" if args.prefix.strip("/") else ""
    files = collect(root, only=args.only, prefix=prefix, excludes=args.exclude,
                    skips=args.skip)
    if not files:
        print("没有可上传的文件", file=sys.stderr)
        return 2
    if args.limit:
        files = files[:args.limit]

    total_bytes = sum(p.stat().st_size for p, _ in files)
    print(f"待传 {len(files)} 个文件，合计 {total_bytes / 1024:.0f} KB"
          f"（branch={args.branch}"
          f"{f', prefix={prefix}' if prefix else ''}）")
    if args.dry_run:
        for local, remote in files[:40]:
            print(f"  {remote}   {local.stat().st_size:>7d}B")
        if len(files) > 40:
            print(f"  … 其余 {len(files) - 40} 个")
        return 0

    auth = _auth(args)
    project = args.project or None
    if args.check:
        code, data = _post("/dev/system_project/get_branch_structure",
                           {"branch_id": args.branch}, auth)
        print(f"登录态检查：code={code} {(data.get('message') or '')[:120]}")
        return 0 if code in OK_CODES else 1
    state = _load_state() if args.resume else {}
    done: set[str] = set(state.get("done") or []) if args.resume else set()
    plan = state.get("endpoint") or args.endpoint or ""
    variant = state.get("variant") or ""

    ok = skipped = failed = 0
    first_error = ""
    for index, (local, remote) in enumerate(files, 1):
        if remote in done:
            skipped += 1
            continue
        try:
            content = local.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            print(f"  [{index}/{len(files)}] 跳过（非 UTF-8）：{remote}")
            continue

        candidates = [(plan, variant)] if plan and variant else ENDPOINTS
        success = False
        code, data = 0, {}
        for path, kind in candidates:
            code, data = _post(path, _payload(kind, args.branch, remote, content, project), auth)
            if code in OK_CODES:
                success = True
                if not plan:
                    plan, variant = path, kind
                    state.update(endpoint=path, variant=kind)
                    print(f"  · 首个文件成功，锁定接口 {path}（{kind}）")
                break
            if code != 400:      # 400 多半是字段名不对，值得换候选；其余（401/500）直接算失败
                break

        if success:
            ok += 1
            done.add(remote)
            if index % 20 == 0 or index == len(files):
                state["done"] = sorted(done)
                _save_state(state)
            print(f"  [{index}/{len(files)}] ok  {remote}")
        else:
            failed += 1
            msg = (data or {}).get("message") or (data or {}).get("error") or ""
            if not first_error:
                first_error = f"{code} {msg}"
            print(f"  [{index}/{len(files)}] 失败 {remote} → code={code} {msg[:120]}")
            if code in (401, 403):
                print("登录态无效或已过期，停止。请重新复制 Cookie。", file=sys.stderr)
                break
        time.sleep(args.sleep)

    state["done"] = sorted(done)
    _save_state(state)
    print(f"\n完成：成功 {ok}，跳过 {skipped}，失败 {failed}")
    if failed:
        print(f"首个失败原因：{first_error}")
        print(f"断点已记在 {_state_path()}，修好后加 --resume 继续")
        return 1
    print("提示：working_tree_save 只是写入工作区，是否需要在页面上点一次「提交」才算落库，取决于平台版本。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
