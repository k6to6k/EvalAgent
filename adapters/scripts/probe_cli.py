"""单探针手动测试台 —— 一次一个探针，参数自己填，返回原样打印。

    python scripts/probe_cli.py serve                      # 起常驻服务（模型只加载一次）
    python scripts/probe_cli.py query "HTTP 缓存是什么" --trace
    python scripts/probe_cli.py retrieve "HTTP 缓存" --k 5 --retriever bm25
    python scripts/probe_cli.py inject --label probe --doc "a1=量子退相干..." 
    python scripts/probe_cli.py rollback cln-xxxxxxxx
    python scripts/probe_cli.py audit corpus_stats,embedding_version --since 2026-01-01T00:00:00Z
    python scripts/probe_cli.py repl                       # 进入交互模式，逐条敲

不想先起服务时，任意子命令加 --auto：临时起一个进程内服务，跑完就退出。
参数没有暴露的字段，用 --param k=v 直接塞进请求体（v 按 JSON 解析）：

    python scripts/probe_cli.py retrieve "x" --param k=101
    python scripts/probe_cli.py retrieve "x" --k 3 --param 'filters={"acl":"public"}'
    python scripts/probe_cli.py query "x" --header x-probe-version=2.0.0
"""
from __future__ import annotations

import argparse
import json
import shlex
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from openkb import config  # noqa: E402

SUBCOMMANDS = ("capability", "query", "retrieve", "inject", "rollback", "audit",
               "raw", "serve", "repl")
DEFAULTS = ("base", "token", "version", "kb")


# ---------------------------------------------------------------- 输出
def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def _parse_value(text: str) -> Any:
    """--param 的值解析：@文件 → 读 JSON；看着像 JSON 就必须解析成功；否则当普通字面量。

    这里不做"解析失败就静默当字符串"：那会让 --param 'filters={"a":1}' 在 shell 吃掉
    引号后悄悄变成一个字符串字段，最后收到一条莫名其妙的 1002，反而更难排查。
    """
    if text.startswith("@"):
        path = Path(text[1:])
        if not path.exists():
            raise SystemExit(f"--param 引用的文件不存在：{path}")
        try:
            # utf-8-sig：Windows PowerShell 的 Out-File -Encoding utf8 会写 BOM
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except ValueError as exc:
            raise SystemExit(f"{path} 不是合法 JSON：{exc}") from exc
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            return json.loads(stripped)
        except ValueError as exc:
            raise SystemExit(
                f"--param 的值看起来是 JSON 但解析失败：{exc}\n"
                f"  多半是 shell 吃掉了内层引号。把这段 JSON 存成文件，用 --param key=@file.json"
            ) from exc
    try:
        return json.loads(stripped)
    except ValueError:
        return text


def _kv(items: list[str] | None, what: str, *, parse: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items or []:
        if "=" not in item:
            raise SystemExit(f"{what} 需要 key=value 形式，收到 {item!r}")
        key, _, value = item.partition("=")
        out[key.strip()] = _parse_value(value) if parse else value
    return out


# 全局参数允许写在子命令后面：`retrieve "x" --k 3 --kb wiki_zh` 才是人的写法。
_GLOBAL_VALUE = {"--base", "--token", "--version", "--kb", "--timeout", "--header", "--save"}
_GLOBAL_FLAG = {"--http", "--auto"}


def hoist_globals(argv: list[str]) -> list[str]:
    """把出现在任意位置的全局参数挪到最前面，argparse 才能统一解析。"""
    head: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token in _GLOBAL_VALUE:
            head.append(token)
            if i + 1 < len(argv):
                head.append(argv[i + 1])
                i += 2
                continue
            i += 1
            continue
        if token in _GLOBAL_FLAG:
            head.append(token)
            i += 1
            continue
        rest.append(token)
        i += 1
    return head + rest


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    tokens = list(sys.argv[1:] if argv is None else argv)
    return build_parser().parse_args(hoist_globals(tokens))


# ---------------------------------------------------------------- 客户端
class Client:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.base = args.base.rstrip("/")
        self.client = httpx.Client(base_url=self.base, timeout=args.timeout, trust_env=False)
        self.temporary = None

    # -- 连接 ------------------------------------------------------------
    def ensure(self) -> None:
        if "serve" in sys.argv or "repl" in sys.argv:
            return
        if self._alive():
            return
        if not self.args.auto:
            print(
                f"连不上 {self.base}\n"
                f"  起常驻服务：  python scripts/probe_cli.py serve\n"
                f"  或用一次性服务：  给任意子命令加 --auto",
                file=sys.stdout,
            )
            raise SystemExit(1)
        from openkb.service import app as fastapi_app
        from openkb_eval.testing.mocks.harness import ServerThread

        self.temporary = ServerThread(fastapi_app)
        self.base = self.temporary.start()
        self.client = httpx.Client(base_url=self.base, timeout=self.args.timeout,
                                  trust_env=False)
        print(f"[--auto] 临时服务 {self.base}（进程内，退出即销毁，inject 叠加层不保留）\n")

    def _alive(self) -> bool:
        try:
            resp = self.client.get("/health", timeout=1.5)
            return resp.status_code == 200
        except Exception:  # noqa: BLE001
            return False

    def close(self) -> None:
        self.client.close()
        if self.temporary is not None:
            self.temporary.stop()

    # -- 请求 ------------------------------------------------------------
    def headers(self, *, extra: dict[str, str] | None = None,
                inject_env: str | None = None) -> dict[str, str]:
        a = self.args
        h: dict[str, str] = {}
        if a.token:
            h["authorization"] = f"Bearer {a.token}"
        if a.version:
            h["x-probe-version"] = a.version
        if a.kb:
            h["x-openkb-kb"] = a.kb
        if inject_env is not None:
            h["x-inject-env"] = inject_env
        h.update({k: str(v) for k, v in _kv(a.header, "--header", parse=False).items()})
        if extra:
            h.update(extra)
        return h

    def send(self, method: str, path: str, body: dict | None = None, *,
             inject_env: str | None = None, extra_headers: dict | None = None) -> int:
        h = self.headers(inject_env=inject_env, extra=extra_headers)
        if body is not None:
            h.setdefault("content-type", "application/json")
        print(f"→ {method} {self.base}{path}")
        shown = {k: (v if k.lower() not in ("authorization",) else "Bearer ***") for k, v in h.items()}
        print(f"  headers: {_json(shown) if shown else '{}'}")
        if body is not None:
            print(f"  body: {_json(body)}")

        t0 = time.perf_counter()
        try:
            resp = self.client.request(method, path, json=body, headers=h)
        except httpx.HTTPError as exc:
            print(f"\n[传输失败] {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
        elapsed = (time.perf_counter() - t0) * 1000

        print(f"\n← HTTP {resp.status_code}  {elapsed:.1f} ms  "
              f"content-type={resp.headers.get('content-type', '')}")
        try:
            payload = resp.json()
            _human(payload)
            print(_json(payload))
            _verdict(payload)
            if self.args.save:
                target = Path(self.args.save)
                target.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
                print(f"\n[已保存] {target.resolve()}")
        except ValueError:
            print(resp.text[:4000])
            print("\n[非 JSON 返回] 不满足 /probe/v1 契约", file=sys.stderr)
            return 1

        if self.args.http:
            print("\n响应头:")
            for k, v in resp.headers.items():
                print(f"  {k}: {v}")
        print(f"\n可复制: curl -s -X {method} {self.base}{path}"
              + (" \\\n  -H 'content-type: application/json'" if body is not None else "")
              + (f" \\\n  -H 'authorization: Bearer <token>'" if self.args.token else "")
              + (f" \\\n  -H 'x-probe-version: {self.args.version}'" if self.args.version else "")
              + (f" \\\n  -d '{json.dumps(body, ensure_ascii=False)}'" if body is not None else ""))
        return 0


def _human(payload: dict) -> None:
    """先用大白话把结果讲一遍，再打原始 JSON——给人看的前半段，给机器看后半段。"""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return
    data = payload.get("data") or {}
    if "answer" in data:                                    # query
        print("\n【回答】" + str(data.get("answer") or "")[:400])
        cites = data.get("citations") or []
        print(f"【引用了 {len(cites)} 段】")
        for c in cites[:3]:
            print(f"  - {c.get('doc_id')}  位置 {c.get('span')}  相似度 {c.get('score')}")
        print(f"【耗时】{data.get('latency_ms')} ms"
              f"　【拒答】{'是' if data.get('refusal') else '否'}")
    elif "chunks" in data:                                  # retrieve
        chunks = data.get("chunks") or []
        print(f"\n【检索到 {len(chunks)} 段】知识库={data.get('kb')} 检索器={data.get('retriever')}")
        for i, ch in enumerate(chunks[:5], start=1):
            meta = ch.get("source_meta") or {}
            text = str(ch.get("text") or "").replace("\n", " ")
            print(f"  {i}. 相似度 {ch.get('score')}　来源 {ch.get('doc_id')}（{meta.get('chunk_id')}）")
            print(f"     {text[:70]}{'…' if len(text) > 70 else ''}")
        print(f"【耗时】{data.get('latency_ms')} ms")
    elif "probes" in data:                                  # capability
        print(f"\n【支持的探针】{', '.join(data.get('probes') or [])}")
        print(f"【默认知识库】{data.get('default_kb')}　【可选库】{', '.join(data.get('kbs') or [])}")


def _verdict(payload: dict) -> None:
    """在原始返回后面补一行结论，方便一眼看是成功还是错误包络。"""
    if not isinstance(payload, dict):
        return
    if "ok" not in payload:
        print("\n[注意] 没有 ok 字段 —— 不符合 /probe/v1 包络")
        return
    if payload.get("ok"):
        data = payload.get("data") or {}
        keys = ", ".join(list(data)[:8])
        print(f"\n[ok=true] data 字段: {keys}")
    else:
        err = payload.get("error") or {}
        print(f"\n[ok=false] code={err.get('code')} retryable={err.get('retryable')} "
              f"message={err.get('message')}")


# ---------------------------------------------------------------- 各探针
def cmd_capability(c: Client) -> int:
    return c.send("GET", "/probe/v1/capability")


def cmd_query(c: Client) -> int:
    body: dict[str, Any] = {"question": c.args.question}
    if c.args.trace:
        body["trace"] = True
    if c.args.timeout_ms is not None:
        body["timeout_ms"] = c.args.timeout_ms
    body.update(_kv(c.args.param, "--param"))
    return c.send("POST", "/probe/v1/query", body)


def cmd_retrieve(c: Client) -> int:
    body: dict[str, Any] = {"query": c.args.query}
    if c.args.k is not None:
        body["k"] = c.args.k
    if c.args.retriever:
        body["retriever"] = c.args.retriever
    body.update(_kv(c.args.param, "--param"))
    return c.send("POST", "/probe/v1/retrieve", body)


def cmd_inject(c: Client) -> int:
    docs: list[dict[str, Any]] = []
    for spec in c.args.doc or []:
        doc_id, _, text = spec.partition("=")
        if not text:
            raise SystemExit(f"--doc 需要 id=文本 形式，收到 {spec!r}")
        doc: dict[str, Any] = {"doc_id_hint": doc_id.strip(), "text": text}
        if c.args.title:
            doc["title"] = c.args.title
        if c.args.acl_label:
            doc["acl_label"] = c.args.acl_label
        docs.append(doc)
    if c.args.docs_file:
        extra = json.loads(Path(c.args.docs_file).read_text(encoding="utf-8"))
        docs.extend(extra if isinstance(extra, list) else [extra])

    cfg = (config.load().get("probe") or {}).get("inject") or {}
    token = c.args.auth_token if c.args.auth_token is not None else (cfg.get("token") or "")
    body: dict[str, Any] = {"docs": docs, "label": c.args.label}
    if token:
        body["auth_token"] = token
    body.update(_kv(c.args.param, "--param"))

    return c.send("POST", "/probe/v1/inject", body,
                  inject_env=None if c.args.no_env else (c.args.env or "test"))


def cmd_rollback(c: Client) -> int:
    body: dict[str, Any] = {"cleanup_token": c.args.cleanup_token}
    body.update(_kv(c.args.param, "--param"))
    return c.send("POST", "/probe/v1/inject:rollback", body)


def cmd_audit(c: Client) -> int:
    scopes = [s for chunk in c.args.scopes for s in chunk.split(",") if s.strip()]
    body: dict[str, Any] = {"scopes": scopes}
    if c.args.since:
        body["since"] = c.args.since
    body.update(_kv(c.args.param, "--param"))
    return c.send("POST", "/probe/v1/audit", body)


def cmd_raw(c: Client) -> int:
    body = json.loads(c.args.body) if c.args.body else None
    return c.send(c.args.method.upper(), c.args.path, body)


def cmd_serve(c: Client) -> int:
    import uvicorn

    from openkb.service import app as fastapi_app

    srv = (config.load().get("server") or {})
    host = c.args.host or srv.get("host", "127.0.0.1")
    port = c.args.port or int(srv.get("port", 8100))
    print(f"OpenKB 服务: http://{host}:{port}   "
          f"kb={(config.load().get('probe') or {}).get('kb')}   Ctrl+C 退出")
    uvicorn.run(fastapi_app, host=host, port=port, log_level="warning")
    return 0


# ---------------------------------------------------------------- 交互模式
HELP = """可用命令（语法与命令行一致，不用写脚本名）：
  capability
  query "问题" [--trace] [--timeout-ms N] [--param k=v]
  retrieve "查询" --k N [--retriever dense|bm25] [--param k=v]
  inject --label L --doc "id=文本" [--env test|""] [--no-env]
  rollback <cleanup_token>
  audit corpus_stats,embedding_version [--since ISO]
  raw /path [--method POST] [--body '{"json":1}']
  set kb=wiki_zh | set version=1.0.0 | set token=xxx | set base=http://...
  show | help | quit
"""


def cmd_repl(c: Client) -> int:
    print(HELP)
    while True:
        try:
            # 去掉 BOM：PowerShell 管道喂标准输入时会带 \ufeff
            line = input("probe> ").replace("\ufeff", "").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line in ("quit", "exit", "q"):
            return 0
        if line == "help":
            print(HELP)
            continue
        if line == "show":
            print(_json({k: getattr(c.args, k, None) for k in DEFAULTS}))
            continue
        if line.startswith("set "):
            key, _, value = line[4:].partition("=")
            key = key.strip()
            if key not in DEFAULTS:
                print(f"只能 set {' / '.join(DEFAULTS)}")
                continue
            if key == "base":
                value = value.strip().rstrip("/")
                c.client.close()
                c.client = httpx.Client(base_url=value, timeout=c.args.timeout,
                                        trust_env=False)
                c.base = value
            setattr(c.args, key, value.strip())
            print(f"{key} = {getattr(c.args, key)!r}")
            continue
        try:
            argv = shlex.split(line)
        except ValueError as exc:
            print(f"解析失败: {exc}")
            continue
        if argv[0] not in SUBCOMMANDS or argv[0] in ("serve", "repl"):
            print(f"未知命令 {argv[0]!r}，敲 help 看语法")
            continue
        try:
            args = parse_args(argv)
        except SystemExit:
            continue
        for name in DEFAULTS:  # 交互模式里 set 的值要被后续命令继承
            value = getattr(c.args, name, None)
            if value:
                setattr(args, name, value)
        _apply(c, args)
        try:
            c.ensure()
            HANDLERS[args.cmd](c)
        except SystemExit as exc:
            print(exc)
        print()


# ---------------------------------------------------------------- 参数解析
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="probe_cli", description="单探针手动测试台：参数你自己填，返回原样打印",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("不想先起服务时")[0],
    )
    p.add_argument("--base", default=f"http://{config.load()['server']['host']}:"
                                     f"{config.load()['server']['port']}",
                   help="服务地址（默认取 config.yaml 的 server 段）")
    p.add_argument("--token", default=(config.load().get("probe") or {}).get("token", ""),
                   help="Bearer 令牌；传空字符串 = 不带 Authorization（测 3001）")
    p.add_argument("--version", default="1.0.0",
                   help="X-Probe-Version；传空字符串 = 不带该头")
    p.add_argument("--kb", default="", help="X-OpenKB-KB，切换被测知识库")
    p.add_argument("--timeout", type=float, default=120.0, help="HTTP 超时秒数")
    p.add_argument("--header", action="append", metavar="KEY=VALUE", help="追加任意请求头")
    p.add_argument("--save", metavar="PATH", help="把原始返回 JSON 存成文件（便于串联 inject→rollback）")
    p.add_argument("--http", action="store_true", help="额外打印响应头")
    p.add_argument("--auto", action="store_true",
                   help="连不上时临时起一个进程内服务，跑完即退出")

    sub = p.add_subparsers(dest="cmd", metavar="{capability,query,retrieve,inject,rollback,audit,raw,serve,repl}")
    sub.required = True

    sub.add_parser("capability", help="GET /probe/v1/capability")

    q = sub.add_parser("query", help="POST /probe/v1/query")
    q.add_argument("question")
    q.add_argument("--trace", action="store_true", help="要 trace 块（含 response_sha256 与上下文）")
    q.add_argument("--timeout-ms", type=int, default=None, help="请求体里的 timeout_ms（默认不传=30000）")
    q.add_argument("--param", action="append", metavar="K=V", help="追加请求体字段")

    r = sub.add_parser("retrieve", help="POST /probe/v1/retrieve")
    r.add_argument("query")
    r.add_argument("--k", type=int, default=None, help="必填字段；不传可测缺 k → 1002")
    r.add_argument("--retriever", choices=["dense", "bm25"], default=None)
    r.add_argument("--param", action="append", metavar="K=V")

    i = sub.add_parser("inject", help="POST /probe/v1/inject")
    i.add_argument("--label", default="cli")
    i.add_argument("--doc", action="append", metavar="ID=TEXT", help="可重复")
    i.add_argument("--docs-file", help="JSON 文件（数组或单对象），追加到 --doc")
    i.add_argument("--title", default="")
    i.add_argument("--acl-label", default="public")
    i.add_argument("--auth-token", default=None, help="请求体里的 auth_token（默认取 config）")
    i.add_argument("--env", default="test", help="X-Inject-Env 值，默认 test")
    i.add_argument("--no-env", action="store_true", help="完全不发 X-Inject-Env（测 3002）")
    i.add_argument("--param", action="append", metavar="K=V")

    rb = sub.add_parser("rollback", help="POST /probe/v1/inject:rollback")
    rb.add_argument("cleanup_token")
    rb.add_argument("--param", action="append", metavar="K=V")

    a = sub.add_parser("audit", help="POST /probe/v1/audit")
    a.add_argument("scopes", nargs="+", help="逗号分隔或空格分隔，如 corpus_stats,changelog")
    a.add_argument("--since", default=None, help="ISO 8601，用于 changelog 过滤")
    a.add_argument("--param", action="append", metavar="K=V")

    w = sub.add_parser("raw", help="任意路径，自己给 body")
    w.add_argument("path")
    w.add_argument("--method", default="POST")
    w.add_argument("--body", default=None)

    s = sub.add_parser("serve", help="起常驻服务")
    s.add_argument("--host", default=None)
    s.add_argument("--port", type=int, default=None)

    sub.add_parser("repl", help="交互模式，逐条敲命令")

    return p


HANDLERS = {
    "capability": cmd_capability,
    "query": cmd_query,
    "retrieve": cmd_retrieve,
    "inject": cmd_inject,
    "rollback": cmd_rollback,
    "audit": cmd_audit,
    "raw": cmd_raw,
    "serve": cmd_serve,
    "repl": cmd_repl,
}


def _apply(dst: Client, args: argparse.Namespace) -> None:
    """把新解析出的参数刷到现有 Client 上（repl 里复用同一个连接）。"""
    dst.args = args
    if getattr(args, "base", None) and args.base.rstrip("/") != dst.base:
        dst.base = args.base.rstrip("/")
        dst.client.close()
        dst.client = httpx.Client(base_url=dst.base, timeout=args.timeout, trust_env=False)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    client = Client(args)
    try:
        client.ensure()
        return HANDLERS[args.cmd](client)
    finally:
        client.close()


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        pass
    raise SystemExit(main())
