"""评测完成后的自动 EvalAgent 调度（真实服务链，不是 demo CLI）。

评测脚本写完 report_store 与 shared v1.3 后调用这里。只有 T2/T3 formal、
适配器与 Agent 配置一致且存在匹配轨道的正式批次时才会启动 Agent；运行
直接使用 ``HandoffEvolutionRuntime`` + 真实 FastGPT 共享适配器 + Provider
Metric/Dataset + 远程 DeepSeek，提案写入统一管理库。
"""

from __future__ import annotations

import json
import os
import sqlite3
import traceback
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openkb_eval.agent_core.agent_settings import DEFAULT_PROJECT_ROOT, load_agent_settings
from openkb_eval.agent_core.env_loader import load_env_file
from openkb_eval.agent_core.models import TriggerLevel
from openkb_eval.evolve.rules import FileRuleRepository
from openkb_eval.evolve.shared_input import load_shared_batch

DEFAULT_AGENT_CONFIG = "config/agent.fastgpt.provider.yaml"
DEFAULT_AGENT_DB = "eval/agent_management.sqlite3"
DEFAULT_AUTO_STATE_DIR = "eval/agent_auto_runs"
# 单轮归因证据不足时继续补查；三轮仍不足由 Agent 如实结束，不伪造提案。
DEFAULT_MAX_ROUNDS = 3
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", "disabled"}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _root() -> Path:
    raw = os.environ.get("OPENKB_EVAL_ROOT", "").strip()
    return Path(raw).resolve() if raw else DEFAULT_PROJECT_ROOT


def _path(raw: str | Path | None, default: str, root: Path) -> Path:
    value = Path(raw if raw is not None else default)
    return value if value.is_absolute() else root / value


def auto_agent_enabled() -> bool:
    raw = os.environ.get("OPENKB_EVAL_AGENT_AUTO", "1").strip().lower()
    if raw in _FALSE:
        return False
    if raw in _TRUE or raw == "":
        return True
    return True


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _claim(path: Path, payload: dict[str, Any]) -> dict[str, Any] | None:
    """原子占用一次评测的自动运行状态；已存在则返回旧状态。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"status": "running", "evaluation_run_id": payload["evaluation_run_id"]}
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2, default=str)
        stream.write("\n")
    return None


def _select_batch(
    report_store: Path,
    evaluation_run_id: str,
    *,
    adapter_id: str,
    track: str,
    trigger_level: str,
) -> dict[str, Any] | None:
    """从本次测评的 report_store 批次中选出 Agent 可消费的正式轨道批次。"""
    if not report_store.is_file():
        return None
    with closing(sqlite3.connect(str(report_store))) as connection:
        rows = connection.execute(
            "SELECT batch_id FROM eval_batch_runs WHERE run_id = ? ORDER BY rowid",
            (evaluation_run_id,),
        ).fetchall()
        for (batch_id,) in rows:
            row = connection.execute(
                "SELECT payload FROM eval_batches WHERE batch_id = ?", (batch_id,),
            ).fetchone()
            if row is None:
                continue
            try:
                payload = json.loads(row[0])
            except (TypeError, ValueError):
                continue
            scope = payload.get("scope") if isinstance(payload.get("scope"), dict) else {}
            results = payload.get("results") if isinstance(payload.get("results"), list) else []
            result_dicts = [item for item in results if isinstance(item, dict)]
            if not result_dicts:
                continue
            scope_adapter = str(scope.get("adapter_id") or "")
            if scope_adapter and scope_adapter != adapter_id:
                continue
            tracks = {
                str(item.get("track") or "").upper()
                for item in result_dicts
                if item.get("track")
            }
            if track.upper() not in tracks:
                continue
            levels = {
                str((item.get("provenance") or {}).get("trigger_level") or "")
                for item in result_dicts
                if isinstance(item.get("provenance"), dict)
            }
            if trigger_level not in levels:
                continue
            return {
                "batch_id": str(batch_id),
                "track": track.upper(),
                "adapter_id": adapter_id,
                "trigger_level": trigger_level,
                "n_results": len(result_dicts),
                "n_formal_results": sum(
                    str(item.get("record_kind") or "") == "formal" for item in result_dicts
                ),
            }
    return None


def _proposal_rows(management_db: Path, agent_run_id: str) -> list[dict[str, Any]]:
    if not management_db.is_file():
        return []
    with closing(sqlite3.connect(str(management_db))) as connection:
        rows = connection.execute(
            "SELECT c.title, c.status FROM handoff_proposal_queue q "
            "JOIN handoff_proposal_draft d ON d.proposal_ref = q.proposal_ref "
            "JOIN change_request c ON c.id = q.proposal_id "
            "WHERE d.run_id = ? ORDER BY c.id",
            (agent_run_id,),
        ).fetchall()
    return [{"title": title, "status": status} for title, status in rows]


def _has_agent_run(management_db: Path, agent_run_id: str) -> bool:
    if not management_db.is_file():
        return False
    with closing(sqlite3.connect(str(management_db))) as connection:
        row = connection.execute(
            "SELECT 1 FROM run WHERE run_code IN (?, ?) LIMIT 1",
            (agent_run_id, f"{agent_run_id}-BASELINE"),
        ).fetchone()
    return row is not None


def run_auto_agent_after_evaluation(
    *,
    evaluation_run_id: str,
    adapter_id: str,
    trigger_level: str,
    formal: bool,
    report_store: str | Path,
    shared_path: str | Path | None = None,
    agent_config: str | Path | None = None,
    management_db: str | Path | None = None,
    max_rounds: int | None = None,
) -> dict[str, Any]:
    """真实测评完成后的自动 Agent 入口；返回可落盘的状态摘要。"""
    root = _root()
    if not auto_agent_enabled():
        return {"status": "disabled", "evaluation_run_id": evaluation_run_id}
    if Path(evaluation_run_id).name != evaluation_run_id or not evaluation_run_id:
        return {"status": "skipped", "reason": "invalid evaluation run id"}

    report_store_path = _path(report_store, "eval/report_store.db", root)
    shared_db = _path(
        shared_path if shared_path is not None else os.environ.get("OPENKB_EVAL_AGENT_SHARED_DB"),
        "eval/agent_input/shared_v13.sqlite3", root,
    )
    config_path = _path(
        agent_config if agent_config is not None else os.environ.get("OPENKB_EVAL_AGENT_CONFIG"),
        DEFAULT_AGENT_CONFIG, root,
    )
    management = _path(
        management_db if management_db is not None else os.environ.get("OPENKB_EVAL_AGENT_DB"),
        DEFAULT_AGENT_DB, root,
    )
    state_dir_raw = os.environ.get("OPENKB_EVAL_AGENT_AUTO_STATE_DIR", "").strip()
    state_dir = _path(state_dir_raw or DEFAULT_AUTO_STATE_DIR, DEFAULT_AUTO_STATE_DIR, root)
    state_path = state_dir / f"{evaluation_run_id}.json"
    agent_run_id = f"AUTO-{evaluation_run_id}"

    initial = {
        "evaluation_run_id": evaluation_run_id,
        "status": "running",
        "started_at": _now(),
        "trigger_level": trigger_level,
        "formal": bool(formal),
        "adapter_id": adapter_id,
        "report_store": str(report_store_path),
        "shared_db": str(shared_db),
        "management_db": str(management),
        "agent_run_id": agent_run_id,
        "max_rounds": int(max_rounds or os.environ.get("OPENKB_EVAL_AGENT_AUTO_MAX_ROUNDS", DEFAULT_MAX_ROUNDS)),
    }
    existing = _claim(state_path, initial)
    if existing is not None:
        return {**existing, "reused": True}

    def finish(**changes: Any) -> dict[str, Any]:
        initial.update(changes)
        initial["finished_at"] = _now()
        _write_json(state_path, initial)
        return initial

    try:
        if trigger_level not in {"T2", "T3"}:
            return finish(status="skipped", reason="Agent 自动触发仅支持 T2/T3")
        if not formal:
            return finish(status="skipped", reason="仅 formal 测评自动触发 Agent")
        load_env_file(root / ".env")
        settings = load_agent_settings(config_path)
        if str(settings.services.adapter_id) != str(adapter_id):
            return finish(
                status="skipped",
                reason=f"评测适配器 {adapter_id} 与 Agent services.adapter_id={settings.services.adapter_id} 不一致",
            )
        batch = _select_batch(
            report_store_path, evaluation_run_id,
            adapter_id=str(adapter_id), track=str(settings.services.track),
            trigger_level=trigger_level,
        )
        if batch is None:
            return finish(
                status="skipped",
                reason="本次测评没有找到匹配 adapter/track/level 的正式批次",
            )
        initial["batch"] = batch
        if _has_agent_run(management, agent_run_id):
            return finish(status="skipped", reason="该 Agent run 已存在于管理库，跳过重复触发")

        rules_path = Path(settings.perception.rules_path)
        if not rules_path.is_absolute():
            rules_path = root / rules_path
        ruleset = FileRuleRepository(
            rules_path, default_window=settings.perception.default_window,
        ).load_active()
        if ruleset.is_example:
            return finish(status="skipped", reason="Agent 规则仍为示例规则")
        shared_batch = load_shared_batch(shared_db, batch["batch_id"], ruleset)
        if shared_batch.perception_input.target_id != settings.services.target:
            return finish(
                status="skipped",
                reason="shared 感知目标与 Agent services.target 不一致",
            )
        trigger = TriggerLevel(trigger_level)
        from openkb_eval.evolve.demo import _run_handoff_live
        from openkb_eval.evolve.handoff_run_store import DEFAULT_WRITER_WAIT_MS
        from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime

        evidence_path = management.with_name(management.name + ".evidence")
        with closing(sqlite3.connect(str(management))) as connection:
            runtime = HandoffEvolutionRuntime(
                connection, evidence_path, writer_wait_ms=DEFAULT_WRITER_WAIT_MS,
            )
            result = _run_handoff_live(
                runtime,
                run_id=agent_run_id,
                rules_path=rules_path,
                max_rounds=int(initial["max_rounds"]),
                llm_call_limit=settings.resolve_call_limit(trigger.value),
                trigger_level=trigger,
                settings=settings,
                replay_input=shared_batch.perception_input,
                incident_db=None,
                input_source="shared",
            )
        proposals = _proposal_rows(management, agent_run_id)
        return finish(
            status="completed",
            terminal_state=result.log.terminal_state.value,
            completed_scope=str(result.log.completed_scope),
            llm_calls=int(result.log.total_cost.llm_calls),
            rules_version=str(result.log.rules_version),
            proposal_count=len(proposals),
            proposals=proposals,
        )
    except Exception as exc:  # noqa: BLE001 - 自动运行失败必须落状态，不能吞掉评测结果
        state = finish(
            status="failed",
            error_type=type(exc).__name__,
            error=str(exc)[:2000],
            traceback=traceback.format_exc()[-4000:],
        )
        print(f"[agent-auto] 自动 Agent 运行失败：{type(exc).__name__}: {exc}", flush=True)
        return state


__all__ = [
    "DEFAULT_AGENT_CONFIG",
    "DEFAULT_AGENT_DB",
    "DEFAULT_AUTO_STATE_DIR",
    "auto_agent_enabled",
    "run_auto_agent_after_evaluation",
]
