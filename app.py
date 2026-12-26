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

from contextlib import closing
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, TypedDict

# ---------------------------------------------------------------------------
# 引导：让预览服务找到**本工程**的包
# ---------------------------------------------------------------------------
# 历史故障（已在真实环境复现，勿回退）：
#   机器上若装了另一份 ``openkb_eval``（例如 editable 指向别的 checkout），裸
#   ``import openkb_eval`` 会**静默**用那份包：场景来自本工程（指标已按代码归一，
#   如 ``recall_cross_domain``），规则却来自另一份（旧编号 ``M1-02``），于是感知阶段
#   判定「指标没有适用的已启用规则」→ ``RULE_CONFIG_ERROR`` → 终态 ``ABORTED``，
#   页面表现就是「五阶段只停在感知」。此时前端并无 bug，是代码来源串了。
# 因此这里显式把**同级** ``src/`` 顶到 ``sys.path`` 最前：预览服务只服务本工程代码。
# 本工程 ``src/`` 不存在时（例如只拷贝了 app.py 的部署场景）才退回已安装的包。
ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
LOCAL_PACKAGE_INIT = SRC / "openkb_eval" / "__init__.py"

if LOCAL_PACKAGE_INIT.is_file():
    while str(SRC) in sys.path:  # 允许重复调用（测试里会重复加载本模块）
        sys.path.remove(str(SRC))
    sys.path.insert(0, str(SRC))

import openkb_eval  # noqa: E402  必须在 sys.path 调整之后导入

#: 实际生效的包路径。随 ``/api/run`` 返回并打到启动日志里——「跑的是哪份代码」
#: 必须是可观测事实，不能靠猜（上面那次故障就是猜不出来的）。
PACKAGE_FILE = Path(openkb_eval.__file__).resolve()

try:
    from flask import Flask, Response, request
except ImportError:  # pragma: no cover - 缺少 flask 时给出明确说明
    raise SystemExit(
        "预览服务需要 Flask。请在可联网环境中执行 `pip install -r requirements.txt`，"
        "或使用已安装 Flask 的解释器启动。"
    ) from None

app = Flask(__name__)

MOCK_PREFIX = "[MOCK-RUN]"

FIXTURES = ROOT / "fixtures"

DEFAULT_SCENARIO_ID = "normal"


class _ScenarioEntry(TypedDict):
    """白名单条目：页面只能在这些固定场景里选，路径一律由代码拼出。"""

    label: str
    expected_terminal_state: str
    is_default: bool
    path: Path
    rules_path: Path | None


# 场景白名单：id → 固定 fixture。路径从 ``ROOT`` 推出，不含任何硬编码盘符，
# 也不会把用户输入拼进文件路径（``request.args['scenario']`` 只用于查表）。
SCENARIOS: dict[str, _ScenarioEntry] = {
    "normal": {
        "label": "① 跨域召回下滑（默认，完整五阶段）",
        "expected_terminal_state": "COMPLETED",
        "is_default": True,
        "path": FIXTURES / "scenario_cross_domain_recall.yaml",
        "rules_path": None,
    },
    "insufficient": {
        "label": "② 证据不足（不产出提案）",
        "expected_terminal_state": "INSUFFICIENT_EVIDENCE",
        "is_default": False,
        "path": FIXTURES / "scenario_insufficient_evidence.yaml",
        "rules_path": None,
    },
    "plan_failed": {
        "label": "③ 计划被拒（工具未注册）→ A1 默认取证 → 证据不足",
        "expected_terminal_state": "INSUFFICIENT_EVIDENCE",
        "is_default": False,
        "path": FIXTURES / "scenario_plan_failed.yaml",
        "rules_path": None,
    },
    "same_domain": {
        "label": "④ 同域召回下滑（含待审批提案）",
        "expected_terminal_state": "COMPLETED",
        "is_default": False,
        "path": FIXTURES / "scenario_same_domain_recall_drop.yaml",
        # 该场景需要单独启用 recall_in_domain 规则；共享规则文件里的 EX-003 是禁用态，
        # 因此这里指向场景专用规则文件（仍是示例规则，is_example: true）。
        "rules_path": FIXTURES / "rules_same_domain.yaml",
    },
}

# 旧页面把默认场景叫 ``live``；保留为 ``normal`` 的别名，避免历史链接 400。
_SCENARIO_ALIASES: dict[str, str] = {"live": DEFAULT_SCENARIO_ID}


def _resolve_scenario(scenario_id: str) -> tuple[str, _ScenarioEntry] | None:
    """按白名单解析场景；未登记一律返回 ``None``（由调用方转成 400 / 错误页）。"""
    key = _SCENARIO_ALIASES.get(scenario_id, scenario_id)
    entry = SCENARIOS.get(key)
    if entry is None:
        return None
    return key, entry


def _scenario_not_allowed(scenario_id: str) -> Response:
    body = {
        "ok": False,
        "error_code": "SCENARIO_NOT_ALLOWED",
        "message": f"未知场景：{scenario_id}；可选值见 /api/scenarios",
    }
    return Response(json.dumps(body, ensure_ascii=False), status=400, mimetype="application/json")


def _rel(path: Path) -> str:
    """对外展示的代码/配置来源路径。

    工程内一律用相对工程根的写法（不把服务器绝对路径带进页面）；工程外则保留绝对
    路径 —— 那说明「跑的不是本工程的代码」，属于必须被看见的异常，隐藏它等于让
    ``RULE_CONFIG_ERROR`` 这类串包故障再次无法解释。
    """
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(ROOT).as_posix()
    except ValueError:
        return resolved.as_posix()


# ---------------------------------------------------------------------------
# 运行一次模拟闭环（复用包内统一入口）
# ---------------------------------------------------------------------------


def _build_payload(
    ctx: Any,
    log: Any,
    *,
    elapsed_ms: int,
    rules_path: str | Path,
    scenario_key: str | None = None,
    scenario_label: str | None = None,
    expected_terminal_state: str | None = None,
) -> dict[str, Any]:
    """把一次 ``AgentRunResult`` 的 context + log 投影成前端可渲染的 payload。

    mock 与真实（live）两种链路返回的 ``AgentRunResult`` 结构一致，
    故二者共用同一段投影逻辑；差异只在 ``scenario_*`` 标识（mock 有、live 无）
    与 ``is_mock``（mock=True / live=False）。
    """
    payload: dict[str, Any] = {
        "scenario_id": scenario_key,
        "scenario_label": scenario_label,
        "expected_terminal_state": expected_terminal_state,
        "is_mock": ctx.is_mock,
        "run_id": log.run_id,
        "terminal_state": log.terminal_state.value,
        "rules_version": log.rules_version,
        # 本次实际使用的代码与规则来源：串包/串规则时页面能一眼看出，而不是只剩一个错误码。
        "package_file": _rel(PACKAGE_FILE),
        "rules_file": _rel(Path(rules_path)),
        "completed_scope": log.completed_scope,
        "elapsed_ms": elapsed_ms,
        "cost": {
            "llm_calls": log.total_cost.llm_calls,
            "probe_calls": log.total_cost.probe_calls,
            "tokens_in": log.total_cost.tokens_in,
            "tokens_out": log.total_cost.tokens_out,
            "real_model_calls": 0,
        },
        "mock_boundary": log.mock_boundary.model_dump(),
        "stages": [
            {
                "stage": record.stage.value,
                "executor": record.executor.value,
                "status": record.status,
                "phase_status": record.phase_status,
                "round": record.round,
                "input_ref": record.input_ref,
                "output_ref": record.output_ref,
                "llm_calls": record.llm_calls,
                "probe_calls": record.probe_calls,
                "duration_ms": int((record.ended_at - record.started_at).total_seconds() * 1000),
                "started_at": record.started_at.isoformat(),
                "ended_at": record.ended_at.isoformat(),
            }
            for record in log.stages
        ],
        "incident": ctx.incident.model_dump(mode="json") if ctx.incident else None,
        "incident_outcome": ctx.perception.outcome.value if ctx.perception else None,
        # 感知阶段的**人话说明**：成功时是「命中 N 条建单规则…」，未立案时就是
        # 「指标 X 没有适用的已启用规则」这类原因。只给一个 RULE_CONFIG_ERROR 错误码，
        # 排查时只能靠猜——这正是上次「停在感知」难以定位的主因。
        "perception_note": ctx.perception.reason if ctx.perception else None,
        "recipe": ctx.recipe.model_dump(mode="json") if ctx.recipe else None,
        "steps": [
            {
                "step_id": step.step_id,
                "tool": step.tool,
                "status": step.status.value,
                "error_code": step.error_code,
                "error_message": step.error_message,
                "evidence_refs": step.evidence_refs,
                "duration_ms": step.duration_ms,
                "retry_count": step.retry_count,
                "is_mock": step.is_mock,
            }
            for step in (ctx.action_report.steps if ctx.action_report else [])
        ],
        "evidence": [e.model_dump(mode="json") for e in ctx.evidence],
        "attribution": (
            ctx.attribution_output.attribution.model_dump(mode="json")
            if ctx.attribution_output
            else None
        ),
        "attribution_status": (
            ctx.attribution_output.attribution.status.value if ctx.attribution_output else None
        ),
        "proposals": (
            [p.model_dump(mode="json") for p in ctx.attribution_output.change_proposals]
            if ctx.attribution_output
            else []
        ),
        # 单轮运行不记录逐次 LLM 调用，也不产生多轮轮次；空数组表示「未采集/未启用」，
        # 页面据此显示「未采集」，而不是编造一条假调用。
        "llm_calls": [],
        "rounds": [],
        "notes": ctx.notes,
    }
    return payload


# 真实回放链路的固定输入（与 data/wiki_e2e/run_live_win.ps1 完全一致）。
_LIVE_RUN_JSON = ROOT / "data" / "wiki_e2e" / "RUN-20261215-WIKI-E2E.json"
_LIVE_QUESTIONS = ROOT / "data" / "replay" / "adapter-20261208" / "eval" / "datasets" / "QA-D3" / "cases.jsonl"
_LIVE_RULES = ROOT / "data" / "wiki_e2e" / "wiki_multi_hop_rules.yaml"
_LIVE_CONFIG = ROOT / "data" / "wiki_e2e" / "agent.yaml"
_LIVE_METRIC = "recall_multi_hop"

# 共享库联调链路的固定输入（--shared 通道，253 题）。
_SHARED_DB = ROOT / "data" / "wiki_e2e" / "shared_v13.sqlite3"
_SHARED_RUN_CODE_ENV = "OPENKB_SHARED_RUN_CODE"


def run_live_once(
    run_id: str, progress_cb: Any | None = None
) -> tuple[dict[str, Any], str | None]:
    """执行一次**真实联调**：真实 LLM + 真实 Probe / Metric / Dataset 三服务。

    走 ``run_demo`` 的默认真实路径（不传 ``mock``），感知输入来自历史批次回放
    （``load_replay_sample`` 读回放 RUN 与题库，等价于 ``run_live_win.ps1`` 的入参）。
    前置：探针 8120 / 指标 8782 / 目录 8790 三个服务已在线，且 ``.env`` 已填
    token 与 LLM key；否则 ``validate_services`` / 连接会如实抛错，本函数把错误原文
    返回给页面，绝不伪装成功。

    ``progress_cb(stage_name, round)``：可选进度回调，每个阶段执行前触发，
    用于把「当前阶段」实时回传给前端进度条。
    """
    try:
        from openkb_eval.evolve.demo import run_demo
        from openkb_eval.evolve.replay_input import load_replay_sample
        from openkb_eval.evolve.entry_config import load_settings
        from openkb_eval.agent_core.models import TriggerLevel

        replay = load_replay_sample(_LIVE_RUN_JSON, _LIVE_QUESTIONS, _LIVE_METRIC)
        settings = load_settings(str(_LIVE_CONFIG))
        started = time.perf_counter()
        result = run_demo(
            rules_path=_LIVE_RULES,
            run_id=run_id,
            settings=settings,
            trigger_level=TriggerLevel.T2,
            replay_input=replay.perception_input,
            max_rounds=3,
            # 不传 mock → 走 _run_live_demo 真实联调链路
            stage_observer=(
                (lambda name, rnd: progress_cb(name.value, rnd))
                if progress_cb is not None
                else None
            ),
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
    except Exception:  # 预览服务必须把失败原因暴露出来，而不是白屏
        return {}, traceback.format_exc(limit=3)

    payload = _build_payload(
        result.context,
        result.log,
        elapsed_ms=elapsed_ms,
        rules_path=_LIVE_RULES,
        # live 链路无「白名单场景」概念，标识置空，前端据此显示 [LIVE-RUN] 而非 [MOCK-RUN]。
        scenario_key=None,
        scenario_label=None,
        expected_terminal_state=None,
    )
    return payload, None


def _run_has_diagnostic_marker(conn: Any, run_id: int) -> bool:
    """判断一条 run 是否为「诊断批」。

    与读侧 ``shared_input._read_point`` 的判定保持一致：只要该 run 任一
    ``run_metric.caliber_json`` 的顶层或某个 scope 带 ``diagnostic_id``，即视为
    诊断批（属于智能体取证写回的材料，不能作为立案感知的锚点）。
    解析失败时保守视为「非诊断」（不影响正常 formal 批次锚定）。
    """
    import json

    rows = conn.execute(
        "SELECT caliber_json FROM run_metric WHERE run_id = ?", (run_id,)
    ).fetchall()
    for (caliber_json,) in rows:
        try:
            payload = json.loads(caliber_json or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("diagnostic_id"):
            return True
        for scope in payload.get("scopes") or []:
            if isinstance(scope, dict) and scope.get("diagnostic_id"):
                return True
    return False


def _latest_shared_run_code() -> str:
    """读取共享库 run 表里最近一条**可锚定**的 run_code（作为缺省锚定）。

    「可锚定」= 非诊断批：读侧立案感知只认可 formal 批次，诊断批（带 diagnostic_id）
    会被判为 UNCERTAIN「诊断批或合成材料不参与正式判断」。因此这里在挑选锚点时
    跳过诊断批，返回最近一条 clean 的 formal 批次，避免「最新一条是诊断批 → 感知必败」。

    共享库、run 表任一不存在或为空时如实抛错，由调用方转成页面错误，不伪装成功。
    """
    import sqlite3

    if not _SHARED_DB.is_file():
        raise RuntimeError(f"共享库文件不存在：{_SHARED_DB}（请先 shared_db.py init）")
    with closing(sqlite3.connect(_SHARED_DB)) as conn:
        candidates = conn.execute(
            "SELECT id, run_code FROM run ORDER BY started_at DESC"
        ).fetchall()
        if not candidates:
            raise RuntimeError("共享库 run 表无记录（请先让指标服务 --shared 跑批写入）")
        for run_id, run_code in candidates:
            if not _run_has_diagnostic_marker(conn, run_id):
                return str(run_code)
    raise RuntimeError(
        "共享库 run 表只有诊断批，无可锚定的 formal 批次（请先有正式批次写入）"
    )


def run_shared_once(
    run_id: str, run_code: str | None = None, progress_cb: Any | None = None
) -> tuple[dict[str, Any], str | None]:
    """执行一次**共享库联调**：智能体 ``--shared`` 读回共享库，跑五阶段。

    与 ``run_live_once`` 的区别：感知输入来自共享库（指标服务 ``--shared`` 写入的
    253 题结果），而非 ``--replay`` 回放的 21 题。走 ``run_demo`` 的 ``shared`` 参数
    （不传 ``mock`` → 真实联调链路）。前置：共享库已初始化、指标服务已跑批写入。
    失败时把错误原文返回给页面，绝不伪装成功。

    ``progress_cb(stage_name, round)``：可选进度回调，每个阶段执行前触发。
    """
    try:
        from openkb_eval.evolve.demo import run_demo
        from openkb_eval.evolve.entry_config import load_settings
        from openkb_eval.agent_core.models import TriggerLevel

        code = run_code or os.environ.get(_SHARED_RUN_CODE_ENV) or _latest_shared_run_code()
        settings = load_settings(str(_LIVE_CONFIG))
        started = time.perf_counter()
        result = run_demo(
            rules_path=_LIVE_RULES,
            run_id=run_id,
            settings=settings,
            trigger_level=TriggerLevel.T2,
            shared=(_SHARED_DB, code),
            max_rounds=3,
            stage_observer=(
                (lambda name, rnd: progress_cb(name.value, rnd))
                if progress_cb is not None
                else None
            ),
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
    except Exception:  # 预览服务必须把失败原因暴露出来，而不是白屏
        return {}, traceback.format_exc(limit=3)

    payload = _build_payload(
        result.context,
        result.log,
        elapsed_ms=elapsed_ms,
        rules_path=_LIVE_RULES,
        scenario_key=None,
        scenario_label=None,
        expected_terminal_state=None,
    )
    payload["input_source"] = "shared"
    payload["shared_run_code"] = code
    return payload, None


def run_once(
    run_id: str, scenario_id: str = DEFAULT_SCENARIO_ID
) -> tuple[dict[str, Any], str | None]:
    """按白名单场景执行一次 Mock 闭环，返回 (渲染数据, 错误信息)。

    场景只按 id 查表，绝不把用户输入拼进路径。任何异常都如实返回，
    **不在页面上伪装成成功**（v3.0 R-7：运行终态明确区分）。
    """
    resolved = _resolve_scenario(scenario_id)
    if resolved is None:
        return {}, f"SCENARIO_NOT_ALLOWED: 未知场景 {scenario_id}"
    scenario_key, entry = resolved
    try:
        from openkb_eval.evolve.demo import DEFAULT_RULES, run_demo

        #: 未显式指定时用包内默认规则；页面据此说明「本次按哪份规则判定」。
        rules_path = entry["rules_path"] if entry["rules_path"] is not None else DEFAULT_RULES
        started = time.perf_counter()
        result = run_demo(scenario_path=entry["path"], rules_path=rules_path, run_id=run_id, mock=True)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
    except Exception:  # 预览服务必须把失败原因暴露出来，而不是白屏
        return {}, traceback.format_exc(limit=3)

    payload = _build_payload(
        result.context,
        result.log,
        elapsed_ms=elapsed_ms,
        rules_path=rules_path,
        scenario_key=scenario_key,
        scenario_label=entry["label"],
        expected_terminal_state=entry["expected_terminal_state"],
    )
    return payload, None


def _next_run_id() -> str:
    """每次刷新生成新的 run_id：运行记录是追加式的，不允许覆盖历史（v3.0 §7.7）。"""
    return f"RUN-PREVIEW-{int(time.time() * 1000)}"


# ---------------------------------------------------------------------------
# 异步任务（LIVE / SHARED 真实链路耗时数分钟，前端轮询进度而非同步阻塞）
# ---------------------------------------------------------------------------
#: task_id -> {"status": "running"|"done"|"failed", "result": ..., "error": ...,
#:             "started_at": ..., "finished_at": ..., "kind": "live"|"shared",
#:             "progress": {"stage": ..., "round": ...} | None}
_TASKS: dict[str, dict[str, Any]] = {}
_TASKS_LOCK = threading.Lock()

#: 五阶段顺序（与 StageName.STAGE_ORDER 一致），前端据此渲染进度条。
_STAGE_ORDER = ("PERCEIVING", "PLANNING", "ACTING", "ATTRIBUTING", "EVOLVING")

#: 阶段名 → 前端展示的中文标签。
_STAGE_LABELS = {
    "PERCEIVING": "感知",
    "PLANNING": "规划",
    "ACTING": "行动",
    "ATTRIBUTING": "归因",
    "EVOLVING": "进化",
}


def _submit_task(kind: str, fn: Any, *args: Any) -> str:
    """在后台线程执行 fn(*args)，返回 task_id；结果写入 ``_TASKS`` 供轮询。

    仅用于 LIVE/SHARED 这类长耗时任务；MOCK 仍走同步（秒回）。
    后台执行时给 ``fn`` 注入 ``progress_cb`` 关键字参数，用于把「当前阶段 + 轮次」
    实时写进 ``_TASKS[task_id]["progress"]``，前端据此渲染阶段级进度条。
    """
    task_id = f"task-{int(time.time() * 1000)}-{kind}"
    with _TASKS_LOCK:
        _TASKS[task_id] = {
            "status": "running", "result": None, "error": None,
            "started_at": time.time(), "finished_at": None, "kind": kind,
            "progress": None,
        }

    def _progress_cb(stage: str, rnd: int) -> None:
        with _TASKS_LOCK:
            _TASKS[task_id]["progress"] = {"stage": stage, "round": rnd}

    def _worker() -> None:
        try:
            payload, err = fn(*args, progress_cb=_progress_cb)
            with _TASKS_LOCK:
                if err is not None:
                    _TASKS[task_id].update({"status": "failed", "error": err})
                else:
                    _TASKS[task_id].update({"status": "done", "result": payload})
                _TASKS[task_id]["finished_at"] = time.time()
        except Exception:  # 兜底：任何未预期异常都落为 failed，不吞掉
            with _TASKS_LOCK:
                _TASKS[task_id].update({
                    "status": "failed", "error": traceback.format_exc(limit=5),
                    "finished_at": time.time(),
                })

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    return task_id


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
def _not_found(_err: Exception) -> Response:
    return Response(
        _render_error(
            "404：本预览服务只提供 / 、/visualize 、/api/run 、/api/scenarios 与 /healthz"
        ),
        status=404,
        mimetype="text/html",
    )


@app.get("/")
def index() -> str:
    scenario_id = request.args.get("scenario") or DEFAULT_SCENARIO_ID
    if _resolve_scenario(scenario_id) is None:
        return _render_error(f"SCENARIO_NOT_ALLOWED: 未知场景 {scenario_id}")
    run_id = request.args.get("run_id") or _next_run_id()
    data, err = run_once(run_id, scenario_id)
    if err is not None:
        return _render_error(err)
    return _render(data)


@app.get("/visualize")
def visualize() -> Response:
    """可视化工作台：真前端页面，通过 fetch('/api/run') 读真实运行结果。

    与 ``/`` 的区别：``/`` 是后端一次运行后直接吐 HTML；本页把「取数」和「渲染」
    拆开，页面点「重新运行」即重新请求 ``/api/run``，前端零写死数据——改代码后
    刷新即可看到真实产出的变化。同源静态托管，不另起服务、不改业务逻辑。
    """
    from flask import send_from_directory

    # 主入口：五阶段运行过程演示页（接后端 /api/run 实时数据）
    # 强制不缓存：前端频繁改动，304 会让浏览器一直用旧 JS，表现为「改了没用/卡住」。
    resp = send_from_directory(str(ROOT), "stage_demo.html", mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.get("/api/scenarios")
def api_scenarios() -> Response:
    """场景白名单：只暴露 id / 文案 / 期望终态，**不暴露服务器路径**。"""
    items = [
        {
            "id": scenario_id,
            "label": entry["label"],
            "expected_terminal_state": entry["expected_terminal_state"],
            "is_default": entry["is_default"],
        }
        for scenario_id, entry in SCENARIOS.items()
    ]
    body = {"ok": True, "scenarios": items}
    return Response(json.dumps(body, ensure_ascii=False, indent=2), mimetype="application/json")


@app.get("/api/run")
def api_run() -> Response:
    """机器可读接口，供 CI / 调试核对（与页面同源，不额外计算）。"""
    scenario_id = request.args.get("scenario") or DEFAULT_SCENARIO_ID
    if _resolve_scenario(scenario_id) is None:
        return _scenario_not_allowed(scenario_id)
    run_id = request.args.get("run_id") or _next_run_id()
    data, err = run_once(run_id, scenario_id)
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


@app.get("/api/run-live")
def api_run_live() -> Response:
    """真实联调入口：提交后台任务，返回 task_id，前端轮询 /api/task/<task_id>。

    与旧版（同步阻塞）不同：真实链路耗时数分钟，本接口立即返回 task_id，
    由前端按 /api/task/<task_id> 轮询进度与结果，避免页面卡在「正在跑」。
    """
    run_id = request.args.get("run_id") or _next_run_id()
    task_id = _submit_task("live", run_live_once, run_id)
    return Response(
        json.dumps({"ok": True, "task_id": task_id, "run_id": run_id}, ensure_ascii=False),
        mimetype="application/json",
    )


@app.get("/api/run-shared")
def api_run_shared() -> Response:
    """共享库联调入口：提交后台任务，返回 task_id，前端轮询 /api/task/<task_id>。

    感知输入来自共享库（指标服务 --shared 写入的 253 题结果），而非回放 21 题。
    支持 ``?run_code=`` 显式锚定，缺省取共享库最新 run。
    """
    run_id = request.args.get("run_id") or _next_run_id()
    run_code = request.args.get("run_code") or None
    task_id = _submit_task("shared", run_shared_once, run_id, run_code)
    return Response(
        json.dumps({"ok": True, "task_id": task_id, "run_id": run_id}, ensure_ascii=False),
        mimetype="application/json",
    )


@app.get("/api/task/<task_id>")
def api_task(task_id: str) -> Response:
    """轮询异步任务状态。返回 ``{status, result?, error?, elapsed_s, kind}``。

    status: running / done / failed。
    """
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
    if task is None:
        return Response(
            json.dumps({"status": "not_found", "task_id": task_id}, ensure_ascii=False),
            status=404,
            mimetype="application/json",
        )
    elapsed_s = round(time.time() - task["started_at"], 1)
    body = {
        "status": task["status"],
        "kind": task["kind"],
        "elapsed_s": elapsed_s,
        "progress": task.get("progress"),
    }
    if task["status"] == "done":
        body["result"] = task["result"]
    elif task["status"] == "failed":
        body["error"] = task["error"]
    return Response(json.dumps(body, ensure_ascii=False), mimetype="application/json")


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
    from openkb_eval.evolve.demo import DEFAULT_RULES

    # 启动即声明「跑的是哪份代码、哪份规则」：串包故障在第一行日志就能看出来。
    print(f"{MOCK_PREFIX} 包={_rel(PACKAGE_FILE)}")
    print(f"{MOCK_PREFIX} 默认规则={_rel(DEFAULT_RULES)}")
    if ROOT not in PACKAGE_FILE.parents:
        # 进程启动前 ``openkb_eval`` 已被别的 checkout 抢先导入时，sys.path 已无法挽回；
        # 这种情况必须吵出来，否则又只剩页面上的「停在感知」。
        print(
            f"{MOCK_PREFIX} ⚠ 当前加载的包不在本工程内：{PACKAGE_FILE}\n"
            f"{MOCK_PREFIX}   请先卸载/重装该包（pip uninstall openkb_eval）后再启动本服务。"
        )
    print(f"{MOCK_PREFIX} 监听 http://127.0.0.1:{port}   工作台 /visualize")
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
