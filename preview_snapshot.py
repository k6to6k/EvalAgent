"""OpenKB-Eval 预览服务：指标目录页 + 控制台（只读快照）。

三个入口
--------
* ``/``       —— **控制台**：本仓真实前端（``web/index.html`` + ``web/assets``），原样服务
* ``/catalog``—— 指标目录（现场读 ``src/openkb_eval``，不是静态 HTML）
* ``/ui/api/…`` —— 从前端真实请求过的响应快照里回放（``data/api/ui/*.json``）

根路径给控制台而不是目录页：预览一打开就该看到"这套系统长什么样"，
指标目录是补充说明，不该挡在前面。

为什么控制台走快照
------------------
前端要的是 ``/ui/api/overview``、``/ui/api/runs`` 这些接口。它们的真实实现在
``openkb/dashboard.py``，依赖整条评测运行时（numpy / fastapi / 参考 SUT / 知识库 / 嵌入模型）。
预览沙箱装不下也不该装这些，所以把本地跑出来的**真实响应**存成 JSON，这里按路径回放。
好处是页面上的数字仍然来自一次真实评测（RUN-20261130-0011），不是编的；
代价是只读、不可交互提问——探针类接口没有快照，会明确返回"该接口未包含在快照中"。

依赖
----
只有 **flask**。指标目录那几个模块按文件路径加载，绕过包 ``__init__``，不会牵出 numpy。

运行
----
    python preview.py            # 端口取 FLASK_PORT → PORT → 8000
"""

from __future__ import annotations

import html
import importlib.util
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

from flask import Flask, Response, abort, send_from_directory

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
WEB = ROOT / "web"
SNAP = ROOT / "data" / "api" / "ui"

MODULES = {
    "registry": ("指标目录", "openkb_eval/core/registry.py"),
    "errors": ("协议码表", "openkb_eval/core/errors.py"),
    "mapping": ("语义映射", "openkb_eval/metrics/extended/mapping.py"),
    "types": ("探针类型", "openkb_eval/probes/types.py"),
}


def _load(key: str) -> ModuleType:
    """按文件路径加载，不执行父包的 __init__（避免拖入 numpy 等运行期依赖）。"""
    name, rel = MODULES[key]
    path = SRC / rel
    if not path.is_file():
        raise FileNotFoundError(f"找不到 {rel}（{name}）")
    spec = importlib.util.spec_from_file_location(f"_preview_{key}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 {rel}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module          # dataclass 需要在 sys.modules 里找到自己
    spec.loader.exec_module(module)
    return module


def collect() -> dict:
    data: dict = {"error": "", "trace": "", "metrics": [], "extended": [], "codes": [],
                  "scope_count": 0, "scopes": []}
    try:
        registry = _load("registry")
        errors = _load("errors")
        mapping = _load("mapping")
        types = _load("types")
        data["metrics"] = [
            {"mid": m.mid, "name": m.name, "tier": m.tier,
             "probes": ", ".join(m.probes) or "—",
             "fields": ", ".join(m.fields) or "—",
             "scopes": ", ".join(m.scopes) or "—",
             "deferred": (m.deferred or "").strip()}
            for m in registry.METRIC_CATALOG
        ]
        data["extended"] = [
            {"semantic": e.semantic, "mid": e.mid,
             "name": getattr(e, "display_name", e.name), "tier": e.tier,
             "entrypoint": e.entrypoint or "—", "missing": (e.missing or "").strip()}
            for e in mapping.EXTENDED_METRICS
        ]
        data["codes"] = [{"code": c, "symbol": s, "retryable": bool(r)}
                         for c, (s, r) in sorted(errors.CODE_TABLE.items())]
        scopes = getattr(types, "AUDIT_SCOPES", ()) or ()
        data["scope_count"] = len(scopes)
        data["scopes"] = list(scopes)
    except Exception:                          # noqa: BLE001 - 预览页要把失败原因显示出来
        data["error"] = "加载包模块失败"
        data["trace"] = traceback.format_exc()
    return data


CSS = """
:root{--bg:#f7f8fa;--card:#fff;--line:#e6e8ec;--text:#1f2329;--muted:#6b7280;--accent:#185fa5}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
  font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
header{padding:22px 28px 16px;border-bottom:1px solid var(--line);background:var(--card)}
h1{margin:0 0 4px;font-size:18px;font-weight:600}
.sub{color:var(--muted);font-size:12.5px}
.sub a{color:var(--accent);text-decoration:none;margin-left:10px}
.sub a:hover{text-decoration:underline}
main{padding:20px 28px 40px;max-width:1180px}
.kpis{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:18px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;
  padding:12px 16px;min-width:130px}
.kpi .k{color:var(--muted);font-size:12px}
.kpi .v{font-size:22px;font-weight:600;line-height:1.2}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;
  margin-bottom:16px;overflow:hidden}
h2{margin:0;padding:12px 16px;font-size:14px;font-weight:600;border-bottom:1px solid var(--line)}
h2 span{color:var(--muted);font-weight:400;font-size:12px;margin-left:8px}
table{width:100%;border-collapse:collapse;font-size:12.6px}
th,td{padding:8px 14px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}
th{background:#fafbfc;color:var(--muted);font-weight:500;white-space:nowrap}
tr:last-child td{border-bottom:none}
code{font-family:ui-monospace,Consolas,monospace;font-size:12px}
.mid{font-family:ui-monospace,Consolas,monospace;color:var(--accent);white-space:nowrap}
.tag{display:inline-block;padding:0 6px;border:1px solid var(--line);border-radius:4px;
  font-size:11px;color:var(--muted);background:#fcfcfd}
.no{color:#a32d2d}
pre{margin:0;padding:14px 16px;overflow:auto;background:#fbfbfc;font-size:12px}
footer{color:var(--muted);font-size:12px;margin-top:8px}
"""


def _row(cells: list[str], cls: str = "") -> str:
    klass = f' class="{cls}"' if cls else ""
    return "<tr{}>{}</tr>".format(klass, "".join(cells))


def render(data: dict) -> str:
    e = html.escape
    # 用 timezone.utc 而非 datetime.UTC：pyproject 声明 requires-python>=3.10，
    # 而 datetime.UTC 是 3.11 才有的别名。
    stamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")  # noqa: UP017
    has_ui = (WEB / "index.html").is_file()
    link = ('<a href="/">← 回到控制台</a>' if has_ui
            else '<span style="color:#a32d2d">未上传 web/，控制台不可用</span>')
    parts: list[str] = []

    if data["error"]:
        parts.append(f'<section><h2>预览不可用<span>{e(data["error"])}</span></h2>'
                     f"<pre>{e(data['trace'])}</pre></section>")
    else:
        metrics, extended = data["metrics"], data["extended"]
        deferred = sum(1 for m in metrics if m["deferred"])
        parts.append('<div class="kpis">' + "".join(
            f'<div class="kpi"><div class="k">{k}</div><div class="v">{v}</div></div>'
            for k, v in [("指标编号", len(metrics)), ("扩展语义", len(extended)),
                         ("审计 scope", data["scope_count"]), ("协议错误码", len(data["codes"])),
                         ("未实装编号", deferred)]) + "</div>")

        rows = [_row(["<th>编号</th>", "<th>名称</th>", "<th>层级</th>", "<th>必需探针</th>",
                      "<th>必需字段</th>", "<th>必需 scope</th>", "<th>状态</th>"])]
        for m in metrics:
            status = (f'<span class="no">{e(m["deferred"])}</span>' if m["deferred"]
                      else '<span class="tag">可计算</span>')
            rows.append(_row([f'<td class="mid">{e(m["mid"])}</td>', f"<td>{e(m['name'])}</td>",
                              f"<td>{e(m['tier'])}</td>", f'<td><code>{e(m["probes"])}</code></td>',
                              f'<td><code>{e(m["fields"])}</code></td>',
                              f'<td><code>{e(m["scopes"])}</code></td>', f"<td>{status}</td>"]))
        parts.append('<section><h2>指标台账<span>core/registry.METRIC_CATALOG</span></h2>'
                     f'<table>{"".join(rows)}</table></section>')

        rows = [_row(["<th>语义名</th>", "<th>编号</th>", "<th>展示名</th>", "<th>计算入口</th>",
                      "<th>缺口</th>"])]
        for x in extended:
            gap = f'<span class="no">{e(x["missing"])}</span>' if x["missing"] else "—"
            rows.append(_row([f'<td><code>{e(x["semantic"])}</code></td>',
                              f'<td class="mid">{e(x["mid"])}</td>', f"<td>{e(x['name'])}</td>",
                              f'<td><code>{e(x["entrypoint"])}</code></td>', f"<td>{gap}</td>"]))
        parts.append(f'<section><h2>扩展指标全量<span>{len(extended)} 项 · '
                     f'metrics/extended/mapping.py</span></h2><table>{"".join(rows)}</table></section>')

        rows = [_row(["<th>码</th>", "<th>符号</th>", "<th>可重试</th>"])]
        for c in data["codes"]:
            rows.append(_row([f'<td class="mid">{c["code"]}</td>', f"<td>{e(c['symbol'])}</td>",
                              f'<td>{"是" if c["retryable"] else "否"}</td>']))
        parts.append('<section><h2>协议错误码<span>core/errors.CODE_TABLE</span></h2>'
                     f'<table>{"".join(rows)}</table></section>')

        if data.get("scopes"):
            parts.append('<section><h2>审计 scope<span>probes/types.AUDIT_SCOPES</span></h2>'
                         f'<pre>{e(chr(10).join(data["scopes"]))}</pre></section>')

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenKB-Eval · 指标目录预览</title><style>{CSS}</style></head>
<body>
<header>
  <h1>OpenKB-Eval · 指标目录</h1>
  <div class="sub">只读预览 · 数据取自 <code>src/openkb_eval</code> · 生成于 {e(stamp)}{link}</div>
</header>
<main>{''.join(parts)}
<footer>本页不运行评测、不连接外部系统；内容随代码变化，不是静态 HTML。</footer>
</main></body></html>"""


app = Flask(__name__)
_STARTED = time.time()
_catalog = collect()


@app.get("/")
def index():                                  # noqa: ANN202
    """根路径直接给控制台；没有 web/ 时才退回目录页。"""
    if (WEB / "index.html").is_file():
        return _console()
    return render(_catalog)


@app.get("/catalog")
def catalog():                                # noqa: ANN202
    return render(_catalog)


@app.get("/health")
def health():                                 # noqa: ANN202
    """字段名照抄真后端（``uptime_s`` / ``loaded_kbs``）。

    前端拿到 health 就直接拼字符串展示，字段少一个就会显示 ``uptime undefineds``——
    "通了但看起来像坏了"，比直接失败更难判断。
    """
    kbs: list[str] = []
    ov = SNAP / "overview.json"
    if ov.is_file():
        try:
            kbs = [k["name"] for k in (json.loads(ov.read_text(encoding="utf-8")).get("kbs") or [])]
        except (ValueError, KeyError):
            kbs = []
    return {"ok": not _catalog["error"],
            "uptime_s": round(time.time() - _STARTED, 1),
            "loaded_kbs": kbs, "kbs_on_disk": kbs,
            "mode": "preview-snapshot"}


def _snapshot_map() -> dict:
    """把 data/api/ui 下的快照按**前端请求的路径**建索引。

    键形如 ``/ui/api/runs/RUN-...``，页面里 fetch 直接从内存取，不发请求。
    这样做是为了绕开预览平台的鉴权链：它的令牌只挂在进站 URL 上，
    子请求带不上，实测每条子请求都 401。数据仍是真实归档，只是换了个投递方式。
    """
    out: dict = {}
    if not SNAP.is_dir():
        return out
    for path in SNAP.rglob("*.json"):
        rel = path.relative_to(SNAP).with_suffix("").as_posix()
        try:
            out[f"/ui/api/{rel}"] = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
    return out


def _inline_snapshot() -> str:
    """把快照 + 一个 fetch 垫片塞进页面。**必须在 app.js 之前**。"""
    data = dict(_snapshot_map())
    data["/health"] = {"ok": True, "uptime_s": 0,
                       "loaded_kbs": sorted({k.split("/")[4] for k in data
                                             if k.startswith("/ui/api/kb/")}),
                       "kbs_on_disk": [], "mode": "preview-snapshot"}
    blob = json.dumps(data, ensure_ascii=False)
    return (
        "<script>\n"
        f"window.__SNAP__ = {blob};\n"
        "(function () {\n"
        "  function reply(obj) {\n"
        "    return new Response(JSON.stringify(obj), {status: 200,\n"
        "      headers: {'content-type': 'application/json'}});\n"
        "  }\n"
        "  window.fetch = function (input) {\n"
        "    var u = typeof input === 'string' ? input : (input && input.url) || '';\n"
        "    var p = u.split('?')[0].split('#')[0];\n"
        "    if (p.charAt(0) !== '/') p = '/' + p;\n"
        "    var hit = window.__SNAP__[p];\n"
        "    if (hit !== undefined) return Promise.resolve(reply(hit));\n"
        "    return Promise.resolve(reply({\n"
        "      detail: '该接口未包含在预览快照中：' + p,\n"
        "      available: Object.keys(window.__SNAP__)\n"
        "    }));\n"
        "  };\n"
        "})();\n"
        "</script>"
    )


NAV = ('<a href="/catalog" onclick="this.href=\x27/catalog\x27+location.search" '
       'style="position:fixed;right:16px;bottom:16px;z-index:9;'
       'padding:7px 12px;border-radius:16px;background:#185fa5;color:#fff;'
       'font:12px/1.2 -apple-system,\"Microsoft YaHei\",sans-serif;'
       'text-decoration:none;box-shadow:0 2px 8px rgba(0,0,0,.18)">指标目录</a>')


def _console() -> Response:
    """控制台首页：**内联** CSS/JS，并把接口路径改写成相对当前页面。

    内联不是为了省请求，是因为预览平台的挂载路径不可知：资源用绝对路径会 404，
    表现就是"有 DOM 没样式、脚本也没跑"。内联之后页面自身就是一个文件，
    放哪儿都能正确渲染。

    **接口不走网络**：预览平台的授权令牌只挂在进站 URL 上，子请求带不上
    （实测 `GET .../preview/282/health` 恒为 401）。所以把快照打包进页面，
    再垫一层 `fetch` 从内存应答。数据仍是真实归档，页面也因此不再依赖任何鉴权。

    只在预览时这么做，``web/index.html`` 保持原样。
    """
    html_text = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "assets" / "app.css").read_text(encoding="utf-8")
    js = (WEB / "assets" / "app.js").read_text(encoding="utf-8")

    html_text = re.sub(r'<link[^>]*app\.css[^>]*>', lambda _: f"<style>{css}</style>",
                       html_text, count=1)
    html_text = re.sub(r'<script[^>]*app\.js[^>]*>\s*</script>',
                       lambda _: f"{_inline_snapshot()}<script>{js}</script>",
                       html_text, count=1)
    html_text = html_text.replace("</body>", NAV + "</body>", 1)
    return Response(html_text, mimetype="text/html")


@app.get("/ui")
@app.get("/ui/")
def ui():                                     # noqa: ANN202
    if not (WEB / "index.html").is_file():
        abort(404, description="web/ 未上传")
    return _console()


@app.get("/ui/assets/<path:name>")
def ui_asset(name: str):                      # noqa: ANN202
    return send_from_directory(WEB / "assets", name)


@app.route("/ui/api/<path:name>", methods=["GET", "POST"])
def ui_api(name: str):                        # noqa: ANN202
    """按路径回放前端真实响应。查询串忽略——快照只存了一页。"""
    target = (SNAP / name).with_suffix(".json")
    if target.is_file():
        return Response(target.read_text(encoding="utf-8"), mimetype="application/json")
    available = sorted(p.relative_to(SNAP).as_posix() for p in SNAP.rglob("*.json"))
    return Response(
        json.dumps({"detail": f"该接口未包含在预览快照中：/ui/api/{name}",
                    "available": available}, ensure_ascii=False),
        status=200, mimetype="application/json")


def main() -> int:
    port = int(os.environ.get("FLASK_PORT") or os.environ.get("PORT") or "8000")
    # 平台预览必须 0.0.0.0；本机自查想只监听回环时用 PREVIEW_HOST=127.0.0.1。
    host = os.environ.get("PREVIEW_HOST") or "0.0.0.0"
    print(f"预览服务：http://0.0.0.0:{port}", flush=True)
    print(f"  控制台   /        前端 {WEB}", flush=True)
    print(f"  指标目录 /catalog 源码 {SRC}", flush=True)
    print(f"  快照 api /ui/api  数据 {SNAP}", flush=True)
    if _catalog["error"]:
        print(_catalog["trace"], file=sys.stderr, flush=True)
    app.run(host=host, port=port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
