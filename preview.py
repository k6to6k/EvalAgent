"""部署入口：用**真实后端**启动控制台（缺嵌入模型时自动退回 bm25）。

和 ``preview_snapshot.py`` 的区别
--------------------------------
那个用本地抓下来的接口快照回放，页面能看但不可交互——提问、探针、翻页全是死的。
这个跑的是 ``openkb/service.py`` 里那套真应用：检索、问答、``/probe/v1``、
``/ui/api/*`` 全部现场计算，知识库也是真的。

为什么只跑 bm25
---------------
dense 要 bge-base-zh-v1.5（391 MB）+ torch（约 2 GB），部署镜像装不下也装不完。
bm25 只依赖 numpy，检索 / 问答 / 探针 / 指标全部可用。缺模型时自动切 bm25，
并把实际用的检索器记在启动日志里——不假装 dense 可用。

为什么要内联 CSS/JS
-------------------
平台把服务挂在 ``/api/dev/environment/server/preview/<id>`` 子路径下，
而 ``web/index.html`` 里写的是绝对路径 ``/ui/assets/app.css``：浏览器会去域名根找，
必然 404（表现是"有 DOM 没样式、脚本没跑"）。平台注入的拦截器只改 fetch/XHR/跳转，
不改 ``<link>`` 与 ``<script src>``，所以资源必须内联。**接口不内联**，仍走真实网络。

运行
----
    python preview.py                 # 端口取 FLASK_PORT → PORT → 8000
    OPENKB_RETRIEVER=bm25 python preview.py
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
SRC = ROOT / "src"
# 控制台的「指标变化」「适配器 SLO」两页要 import openkb_eval（评测包在 src/ 下）。
# 部署环境不会 `pip install -e .`，所以把 src 也放进搜索路径——它只依赖标准库。
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SRC))

from openkb import config  # noqa: E402


def _pick_retriever() -> tuple[str, str]:
    """决定本次用哪个检索器，并说明理由。

    优先级：显式环境变量 > 有嵌入模型就按配置 > 没有就 bm25。
    直接改 ``config.load()`` 返回的那个 dict（``_cache`` 是同一个对象），
    后续 ``dashboard`` / ``probe`` 里的 ``config.load()`` 都看得到，
    因此不必动 ``config.yaml``——本地开发仍按配置文件走。
    """
    cfg = config.load()
    forced = os.environ.get("OPENKB_RETRIEVER", "").strip()
    if forced:
        cfg["retrieval"]["retriever"] = forced
        cfg["probe"]["retriever"] = forced
        return forced, f"环境变量 OPENKB_RETRIEVER={forced}"

    model = config.model_path(cfg["embedding"]["model_zh"])
    if (model / "config.json").is_file():
        return str(cfg["retrieval"]["retriever"]), "config.yaml（模型已就位）"

    cfg["retrieval"]["retriever"] = "bm25"
    cfg["probe"]["retriever"] = "bm25"
    return "bm25", f"缺嵌入模型 {model.name}/，自动退回词法检索"


#: 在 app.js 之前注入的令牌垫片。
#:
#: 平台的进站令牌是 URL 上的 ``?_pv=``，随后被 302 换成 ``Set-Cookie: pv_<id>;``
#: 并把 query 从地址栏抹掉。**顶层打开时** cookie 正常，一切正常；但页面被嵌进
#: 第三方 iframe（IDE 预览面板）时，``SameSite=Lax`` 的 cookie 不会被发送，
#: 于是每个子请求 401 —— 实测 ``document.cookie === ""``、``location.search === ""``。
#:
#: 所以令牌只能由**服务端**补：``InlinedConsole`` 从请求的 Cookie 头里取到
#: ``pv_<id>``（HttpOnly 只挡 JS，不挡服务端），渲染进 ``window.__PV__``。
#: 垫片只做一件事——给同源、以 ``/`` 开头的请求补 ``_pv``；路径前缀仍交给平台拦截器。
TOKEN_SHIM = """<script>
(function () {
  var m = /[?&]_pv=([^&]+)/.exec(location.search || '');
  var pv = m ? decodeURIComponent(m[1]) : (window.__PV__ || '');
  if (!pv) return;
  var tag = '_pv=' + encodeURIComponent(pv);
  var orig = window.fetch;
  window.fetch = function (input, init) {
    if (typeof input === 'string' && input.charAt(0) === '/' &&
        input.indexOf('http') !== 0 && input.lastIndexOf('//', 0) !== 0 &&
        input.indexOf('_pv=') === -1) {
      input += (input.indexOf('?') === -1 ? '?' : '&') + tag;
    }
    return orig.call(this, input, init);
  };
  // 同源绝对路径的链接（OpenAPI 文档、原始 capability）也带上令牌，
  // 否则点开就是 401。
  function fixLinks() {
    var links = document.querySelectorAll('a[href^="/"]');
    for (var i = 0; i < links.length; i++) {
      var href = links[i].getAttribute('href') || '';
      if (href.indexOf('_pv=') === -1) {
        links[i].setAttribute('href', href + (href.indexOf('?') === -1 ? '?' : '&') + tag);
      }
    }
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', fixLinks);
  } else {
    fixLinks();
  }
})();
</script>"""


def _preview_token(scope) -> str:  # noqa: ANN001 - ASGI scope
    """从 query 或 Cookie 头里取进站令牌。

    优先 ``?_pv=``（未经过 302 时还在地址上）；否则取 ``pv_<id>`` cookie——
    平台转发请求时会把 Cookie 头一并带过来，服务端看得见，哪怕是 HttpOnly。
    """
    qs = scope.get("query_string", b"").decode("latin-1")
    for part in qs.split("&"):
        if part.startswith("_pv="):
            return unquote(part[4:])
    for key, value in scope.get("headers") or []:
        if key == b"cookie":
            for item in value.decode("latin-1").split(";"):
                name, _, val = item.strip().partition("=")
                if name.startswith("pv_") and val:
                    return val
    return ""


def _console_html(retriever: str, token: str = "") -> str:
    """把 ``web/index.html`` 的 CSS/JS 内联成自包含页面。

    只改投递方式，不改内容：``web/index.html`` 一个字没动。
    两类内容级适配：
    * 检索器下拉框——没有嵌入模型时把 dense 置灰、默认选 bm25，
      并把"首次会加载嵌入模型"那句提示换掉，否则用户点下去只会拿到 503；
    * ``window.__PV__``——把服务端拿到的进站令牌塞给页面，供垫片补 query。
    """
    page = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "assets" / "app.css").read_text(encoding="utf-8")
    js = (WEB / "assets" / "app.js").read_text(encoding="utf-8")

    if retriever != "dense":
        page = page.replace(
            '<option value="dense">dense 向量</option><option value="bm25">bm25 词法</option>',
            '<option value="dense" disabled>dense 向量（本环境未部署模型）</option>'
            '<option value="bm25" selected>bm25 词法</option>',
        )
        page = page.replace(
            "首次检索会加载嵌入模型（约 20 秒），之后走进程内缓存。",
            "本环境未部署嵌入模型：检索走 bm25 词法，无需加载模型。",
        )

    seed = ""
    if token:
        # JSON 编码即可安全嵌入 script；令牌是 base64/点号，不含引号。
        seed = f"<script>window.__PV__ = {json.dumps(token)};</script>"
    page = re.sub(r'<link[^>]*app\.css[^>]*>', lambda _: f"<style>{css}</style>", page, count=1)
    page = re.sub(r'<script[^>]*app\.js[^>]*>\s*</script>',
                  lambda _: f"{seed}{TOKEN_SHIM}<script>{js}</script>", page, count=1)
    return page


class InlinedConsole:
    """ASGI 中间件：``/`` 与 ``/ui`` 返回内联版控制台，其余全部透传。"""

    def __init__(self, app, retriever: str = "dense") -> None:  # noqa: ANN001
        self.app = app
        self.retriever = retriever
        self._cache: dict[str, bytes] = {}

    def _render(self, token: str) -> bytes:
        # 令牌每次重启会换，所以按令牌缓存；同一令牌只渲染一次。
        if token not in self._cache:
            if len(self._cache) > 8:
                self._cache.clear()
            self._cache[token] = _console_html(self.retriever, token).encode("utf-8")
        return self._cache[token]

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope["type"] == "http" and scope["path"] == "/_pvh":
            # 诊断用：代理到底把哪些头转给了后端。只回键名，不回值。
            cookie = ""
            for key, value in scope.get("headers") or []:
                if key == b"cookie":
                    cookie = value.decode("latin-1")
            keys = [c.strip().split("=")[0] for c in cookie.split(";") if c.strip()]
            body = json.dumps({
                "header_names": sorted(k.decode("latin-1") for k, _ in scope.get("headers") or []),
                "cookie_keys": keys,
                "query": scope.get("query_string", b"").decode("latin-1")[:120],
                "token_seen": bool(_preview_token(scope)),
            }, ensure_ascii=False).encode("utf-8")
            await send({
                "type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"application/json; charset=utf-8"),
                            (b"cache-control", b"no-store"),
                            (b"content-length", str(len(body)).encode())],
            })
            await send({"type": "http.response.body", "body": body})
            return

        if scope["type"] == "http" and scope["path"].rstrip("/") in ("", "/ui"):
            body = self._render(_preview_token(scope))
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"cache-control", b"no-store"),
                    (b"content-length", str(len(body)).encode()),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def main() -> None:
    retriever, why = _pick_retriever()
    port = int(os.environ.get("FLASK_PORT") or os.environ.get("PORT") or "8000")
    host = os.environ.get("PREVIEW_HOST") or "0.0.0.0"

    from openkb.service import app as api  # noqa: E402 - 必须在改完 config 之后导入

    print(f"[preview] 检索器 {retriever}（{why}）", flush=True)
    print(f"[preview] 知识库目录 {config.KB_DIR}", flush=True)
    for meta in sorted(config.KB_DIR.glob("*/meta.json")):
        print(f"[preview]   · {meta.parent.name}", flush=True)
    print("[preview] 控制台 /ui    根路径 /    接口文档 /docs", flush=True)

    import uvicorn

    uvicorn.run(InlinedConsole(api, retriever), host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
