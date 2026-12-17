"""OpenKB-Eval EvalAgent —— 只读预览服务（Preview）。

定位
----
本文件**不是** Web 管理端，也不承载任何评测业务。它只做一件事：
把 ``openkb_eval.evolve.demo`` 的模拟运行结果以只读页面的形式展示出来，
方便人工查看五阶段链路、证据、归因与提案状态。

依据：
- 用户「AI 使用规则」：交付物需要**可查看预览**，描述性总结不能作为验收依据；
- v3.0 P.4：使用 Mock 的阶段只能标记为阶段自测通过；
- PRD §4.3 / §4.4（页面进度与日志必须来自后端真实状态，不得用前端动画伪造）：
  因此本页所有数字都直接来自一次真实执行的 ``AgentRunResult``，不做任何假数据填充。

边界（与设计要求一致）
--------------------
1. 不连数据库、不连 Probe / Metric / Dataset、不调用任何模型；
2. 每次请求现场跑一遍 Mock 闭环（秒级），刷新即重跑，**不缓存、不写正式结果**；
3. 页面上所有结果都带 ``[MOCK-RUN]`` 与 ``mock_boundary`` 标记；
4. 直接复用 ``src/openkb_eval`` 的包代码，不在本文件里另写一套业务逻辑。

运行
----
    python app.py                     # 监听 $FLASK_PORT（默认 8000）
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 引导：让预览服务能找到包本身
# ---------------------------------------------------------------------------
# 正式用法是 ``pip install -e .`` 后直接 ``python app.py``；只有包尚未安装时，
# 才退回到工程内 ``src/`` 布局引导（可解释、不覆盖已安装的同名包）。
ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
try:  # pragma: no cover - 取决于解释器是否已安装本包
    import openkb_eval as _installed_pkg
except ImportError:
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
else:  # 已安装：不做任何 sys.path 改动
    del _installed_pkg

try:
    from flask import Flask, Response, request
except ImportError:  # pragma: no cover - 缺少 flask 时给出明确说明
    raise SystemExit(
        "预览服务需要 Flask。请在可联网环境中执行 `pip install -r requirements.txt`，"
        "或使用已安装 Flask 的解释器启动。"
    ) from None

app = Flask(__name__)

MOCK_PREFIX = "[MOCK-RUN]"


# ---------------------------------------------------------------------------
# 运行一次模拟闭环（复用包内统一入口）
# ---------------------------------------------------------------------------


def run_once(run_id: str) -> tuple[dict[str, Any], str | None]:
    """执行一次 Mock 闭环，返回 (渲染数据, 错误信息)。

    任何异常都如实返回，**不在页面上伪装成成功**（v3.0 R-7：运行终态明确区分）。
    """
    try:
        from openkb_eval.evolve.demo import run_demo

        started = time.perf_counter()
        result = run_demo(run_id=run_id)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
    except Exception:  # 预览服务必须把失败原因暴露出来，而不是白屏
        return {}, traceback.format_exc(limit=3)

    ctx = result.context
    log = result.log
    payload: dict[str, Any] = {
        "run_id": log.run_id,
        "terminal_state": log.terminal_state.value,
        "rules_version": log.rules_version,
        "completed_scope": log.completed_scope,
        "elapsed_ms": elapsed_ms,
        "cost": {
            "llm_calls": log.total_cost.llm_calls,
            "probe_calls": log.total_cost.probe_calls,
            "real_model_calls": 0,
        },
        "mock_boundary": log.mock_boundary.model_dump(),
        "stages": [
            {
                "stage": record.stage.value,
                "executor": record.executor.value,
                "status": record.status,
                "llm_calls": record.llm_calls,
                "probe_calls": record.probe_calls,
                "duration_ms": int((record.ended_at - record.started_at).total_seconds() * 1000),
            }
            for record in log.stages
        ],
        "incident": ctx.incident.model_dump(mode="json") if ctx.incident else None,
        "recipe": ctx.recipe.model_dump(mode="json") if ctx.recipe else None,
        "steps": [
            {
                "step_id": step.step_id,
                "tool": step.tool,
                "status": step.status.value,
                "error_code": step.error_code,
                "error_message": step.error_message,
                "evidence_refs": step.evidence_refs,
            }
            for step in (ctx.action_report.steps if ctx.action_report else [])
        ],
        "evidence": [e.model_dump(mode="json") for e in ctx.evidence],
        "attribution": (
            ctx.attribution_output.attribution.model_dump(mode="json")
            if ctx.attribution_output
            else None
        ),
        "proposals": (
            [p.model_dump(mode="json") for p in ctx.attribution_output.change_proposals]
            if ctx.attribution_output
            else []
        ),
        "notes": ctx.notes,
    }
    return payload, None


def _next_run_id() -> str:
    """每次刷新生成新的 run_id：运行记录是追加式的，不允许覆盖历史（v3.0 §7.7）。"""
    return f"RUN-PREVIEW-{int(time.time() * 1000)}"


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

_CSS = """
:root { color-scheme: light dark; }
body { font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
       margin: 0; padding: 24px 32px; line-height: 1.6; }
h1 { font-size: 22px; margin: 0 0 4px; }
.sub { color: #888; font-size: 13px; margin-bottom: 18px; }
.banner { padding: 10px 14px; border-radius: 6px; background: #fff4d6;
          border: 1px solid #e0b400; color: #6b4c00; margin-bottom: 18px; font-size: 14px; }
.card { border: 1px solid #ddd; border-radius: 8px; padding: 14px 16px; margin-bottom: 16px; }
.card h2 { font-size: 16px; margin: 0 0 10px; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { border-bottom: 1px solid #eee; padding: 6px 8px; text-align: left; vertical-align: top; }
th { background: #fafafa; font-weight: 600; }
code { background: #f3f3f3; padding: 1px 5px; border-radius: 3px; font-size: 12px; }
.ok { color: #1a7f37; } .warn { color: #9a6700; } .bad { color: #c62828; }
.mono { font-family: ui-monospace, Consolas, monospace; font-size: 12px; }
pre { background: #f7f7f7; padding: 10px; border-radius: 6px; overflow: auto; font-size: 12px; }
"""

_STATUS_CLASS = {
    "COMPLETED": "ok",
    "NO_INCIDENT": "warn",
    "INSUFFICIENT_EVIDENCE": "warn",
}


def _esc(value: Any) -> str:
    from markupsafe import escape

    return str(escape("" if value is None else value))


def _render_error(err: str) -> str:
    return (
        f"<!doctype html><meta charset='utf-8'><title>预览失败</title>"
        f"<style>{_CSS}</style><body>"
        f"<h1>EvalAgent 预览</h1>"
        f"<div class='banner'>{MOCK_PREFIX} 服务已启动，但本次运行失败——下面是真实错误。</div>"
        f"<div class='card'><h2>运行异常</h2><pre>{_esc(err)}</pre></div></body>"
    )


def _render(data: dict[str, Any]) -> str:
    state = data["terminal_state"]
    state_class = _STATUS_CLASS.get(state, "bad")
    rows = "".join(
        f"<tr><td>{_esc(s['stage'])}</td><td>{_esc(s['executor'])}</td>"
        f"<td>{_esc(s['status'])}</td><td>{s['llm_calls']}</td><td>{s['probe_calls']}</td>"
        f"<td>{s['duration_ms']} ms</td></tr>"
        for s in data["stages"]
    )
    step_rows = "".join(
        f"<tr><td>{s['step_id']}</td><td><code>{_esc(s['tool'])}</code></td>"
        f"<td class='{_STATUS_CLASS.get(s['status'], '')}'>{_esc(s['status'])}</td>"
        f"<td>{_esc(', '.join(s['evidence_refs']) or '-')}</td>"
        f"<td>{_esc(s['error_message'] or '-')}</td></tr>"
        for s in data["steps"]
    )
    evidence_rows = "".join(
        f"<tr><td><code>{_esc(e['evidence_id'])}</code></td><td>{_esc(e['source'])}</td>"
        f"<td class='mono'>{_esc(e['locator'])}</td><td>{_esc(e['produced_by_step'])}</td>"
        f"<td>{_esc(e['summary'] or '-')}</td></tr>"
        for e in data["evidence"]
    )
    attr = data["attribution"]
    attr_html = (
        "<p>无归因产物</p>"
        if attr is None
        else (
            f"<p><b>状态</b> {_esc(attr['status'])}　"
            f"<b>根因</b> {_esc(attr['root_cause_class'] or '未定位')}</p>"
            f"<p><b>假设</b> {_esc(attr['hypothesis'])}</p>"
            f"<p><b>证据链</b> "
            f"{_esc(', '.join(e['evidence_id'] for e in attr['evidence_chain']) or '-')}</p>"
            f"<p><b>缺失证据</b> {_esc('; '.join(attr['missing_evidence']) or '-')}</p>"
        )
    )
    proposal_rows = "".join(
        f"<tr><td><code>{_esc(p['proposal_id'])}</code></td>"
        f"<td>{_esc(p['proposal_type'])}</td><td>{_esc(p['target_component'])}</td>"
        f"<td>{_esc(p['risk_level'])}</td>"
        f"<td class='{'ok' if p['status'] == 'PENDING' else 'warn'}'>"
        f"{_esc(p['status'])}</td></tr>"
        for p in data["proposals"]
    )
    note_items = "".join(
        f"<li><code>{_esc(n['stage'])}</code> {_esc(n['message'])}</li>" for n in data["notes"]
    )
    boundary = data["mock_boundary"]

    return f"""<!doctype html><meta charset='utf-8'>
<title>EvalAgent 预览 · {_esc(data["run_id"])}</title><style>{_CSS}</style>
<body>
<h1>OpenKB-Eval · EvalAgent 五阶段模拟运行</h1>
<div class="sub">run_id <code>{_esc(data["run_id"])}</code>
 　规则版本 <code>{_esc(data["rules_version"])}</code>
 　耗时 {data["elapsed_ms"]} ms 　<a href="/?run_id={_next_run_id()}">重新运行</a></div>

<div class="banner">{MOCK_PREFIX} 本页展示的是<b>模拟运行</b>结果：
不调用真实模型 / Probe / Metric / Dataset，也不写入正式评测结果。
mock_boundary = <code>{_esc(json.dumps(boundary, ensure_ascii=False))}</code></div>

<div class="card"><h2>运行结果</h2>
<table>
<tr><th>终态</th><th>完成范围</th><th>模拟 LLM 调用</th><th>探针调用</th><th>真实模型调用</th></tr>
<tr><td class="{state_class}"><b>{_esc(data["terminal_state"])}</b></td>
    <td class="mono">{_esc(data["completed_scope"])}</td>
    <td>{data["cost"]["llm_calls"]}</td><td>{data["cost"]["probe_calls"]}</td>
    <td>0</td></tr>
</table></div>

<div class="card"><h2>五阶段</h2>
<table><tr><th>阶段</th><th>执行主体</th><th>状态</th><th>LLM</th><th>Probe</th><th>耗时</th></tr>
{rows}</table></div>

<div class="card"><h2>取证计划与执行</h2>
<table><tr><th>步骤</th><th>工具</th><th>状态</th><th>证据</th><th>错误</th></tr>
{step_rows}</table></div>

<div class="card"><h2>本轮证据（归因只能引用这里的 ID）</h2>
<table><tr><th>evidence_id</th><th>来源</th><th>定位</th><th>产出步骤</th><th>摘要</th></tr>
{evidence_rows}</table></div>

<div class="card"><h2>归因</h2>{attr_html}</div>

<div class="card"><h2>改进提案（停留在待审批，未执行任何变更）</h2>
<table><tr><th>提案</th><th>类型</th><th>变更对象</th><th>风险</th><th>状态</th></tr>
{proposal_rows}</table></div>

<div class="card"><h2>运行备注</h2><ul>{note_items or "<li>无</li>"}</ul></div>

<div class="card"><h2>原始运行记录（JSON）</h2>
<pre>{_esc(json.dumps(data, ensure_ascii=False, indent=2))}</pre></div>
</body>"""


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@app.errorhandler(404)
def _not_found(_err: Exception) -> tuple[Response, int]:
    return Response(
        _render_error("404：本预览服务只提供 / 、/api/run 与 /healthz"),
        status=404,
        mimetype="text/html",
    )


@app.get("/")
def index() -> str:
    run_id = request.args.get("run_id") or _next_run_id()
    data, err = run_once(run_id)
    if err is not None:
        return _render_error(err)
    return _render(data)


@app.get("/api/run")
def api_run() -> Response:
    """机器可读接口，供 CI / 调试核对（与页面同源，不额外计算）。"""
    run_id = request.args.get("run_id") or _next_run_id()
    data, err = run_once(run_id)
    if err is not None:
        return Response(
            json.dumps({"ok": False, "run_id": run_id, "error": err}, ensure_ascii=False),
            status=500,
            mimetype="application/json",
        )
    return Response(
        json.dumps({"ok": True, "run_id": run_id, "result": data}, ensure_ascii=False, indent=2),
        mimetype="application/json",
    )


@app.get("/healthz")
def healthz() -> Response:
    """存活探针：只检查包能否导入，不触发运行。"""
    try:
        import openkb_eval  # noqa: F401
    except Exception as exc:  # pragma: no cover
        return Response(f"import failed: {exc}", status=500, mimetype="text/plain")
    return Response("ok", mimetype="text/plain")


def main() -> None:
    port = int(os.environ.get("FLASK_PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
