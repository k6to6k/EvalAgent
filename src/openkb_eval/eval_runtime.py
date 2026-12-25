"""评测运行时：从控制台按 T0–T3 启动一次真实评测。

评测仍在独立子进程里执行 ``scripts/metrics_run_adapter.py``，避免长任务占用
FastAPI 事件循环；本模块负责选档、触发去重、启动/停止、进度与日志查询。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import yaml
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .adapters.sdk import load_registry
from .core.registry import default_registry
from .metric_driver.tiering import executable_codes_for_level, tier_options
from .pipeline.evidence import ResultStore, default_report_store_path
from .pipeline.scheduler import TriggerScheduler

ROOT = Path(os.environ.get("OPENKB_EVAL_ROOT") or Path(__file__).resolve().parents[2])
WEB = Path(os.environ.get("OPENKB_WEB_DIR") or (ROOT / "web"))
LIVE = ROOT / "eval" / "live_progress.json"
LOG_DIR = ROOT / "eval" / "runtime_logs"
ADAPTERS = ROOT / "adapters"
DATASETS = ROOT / "eval" / "datasets"
# The run page offers the full regression bank only. Specialized and
# domain-specific volumes remain in eval/datasets for CLI, reports, and
# historical runs.
RUNTIME_DATASETS = frozenset({"LOCAL-2026"})
router = APIRouter()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _store_path() -> Path:
    path = Path(default_report_store_path())
    return path if path.is_absolute() else ROOT / path


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_live(payload: dict[str, Any]) -> None:
    LIVE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LIVE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, LIVE)


def _adapter_config(entry: dict[str, Any]) -> dict[str, Any]:
    config = entry.get("config") or {}
    config_path = entry.get("config_path")
    if config_path:
        path = Path(config_path)
        if path.is_file():
            try:
                fresh = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                if isinstance(fresh, dict):
                    config = fresh
            except (OSError, yaml.YAMLError):
                pass
    return config if isinstance(config, dict) else {}


def _adapters() -> list[dict[str, Any]]:
    registry = load_registry()
    items: list[dict[str, Any]] = []
    for name, entry in sorted(registry.items()):
        config = _adapter_config(entry)
        modes = config.get("modes") or []
        items.append({
            "name": name,
            "label": name,
            "mode": modes[0] if modes else "",
            "modes": modes,
            "tested_system": (config.get("sut") or {}).get("name") or "",
            "base_url": config.get("base_url") or "",
        })
    if items:
        return items
    # 注册表为空时仍列出磁盘上的配置，便于用户看到问题；启动失败会给出明确日志。
    if not ADAPTERS.is_dir():
        return []
    for folder in sorted(ADAPTERS.iterdir()):
        path = folder / "adapter.yaml"
        if not path.is_file():
            continue
        try:
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        modes = config.get("modes") or []
        items.append({
            "name": config.get("name") or folder.name,
            "label": f"{config.get('name') or folder.name}（未注册）",
            "mode": modes[0] if modes else "",
            "modes": modes,
            "tested_system": (config.get("sut") or {}).get("name") or "",
            "base_url": config.get("base_url") or "",
        })
    return items


def _datasets() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not DATASETS.is_dir():
        return items
    for folder in sorted(DATASETS.iterdir()):
        if not folder.is_dir() or folder.name not in RUNTIME_DATASETS:
            continue
        qa = folder / "qa.jsonl"
        cases = folder / "cases.jsonl"
        file = qa if qa.is_file() else cases if cases.is_file() else None
        if file is None:
            continue
        try:
            n_cases = sum(1 for line in file.read_text(encoding="utf-8").splitlines() if line.strip())
        except OSError:
            n_cases = 0
        items.append({
            "name": folder.name,
            "label": f"{folder.name}（{n_cases} 题）",
            "file": str(file.relative_to(ROOT)).replace("\\", "/"),
            "n_cases": n_cases,
        })
    return items


def _defaults(tiers: list[dict], adapters: list[dict], datasets: list[dict]) -> dict[str, Any]:
    names = {item["name"] for item in adapters}
    dataset_names = {item["name"] for item in datasets}
    return {
        "tier": "T0" if any(item["level"] == "T0" for item in tiers) else (tiers[0]["level"] if tiers else ""),
        "adapter": "fg_whitebox" if "fg_whitebox" in names else (adapters[0]["name"] if adapters else ""),
        "dataset": "LOCAL-2026" if "LOCAL-2026" in dataset_names
        else (datasets[0]["name"] if datasets else ""),
        "formal": False,
    }


def _tail(path: Path, limit: int = 4000) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if len(raw) <= limit:
        return raw.decode("utf-8", "replace")
    return raw[-limit:].decode("utf-8", "replace")


@dataclass
class _Job:
    job_id: str
    event_id: str
    tier: str
    formal: bool
    adapter: str
    dataset: str
    qa_path: str
    limit: int | None
    safety_replay: str | None
    log_path: Path
    command: list[str]
    process: subprocess.Popen[str] | None = None
    log_handle: IO[str] | None = None
    status: str = "starting"
    started_at: str = field(default_factory=_now)
    started_ts: float = field(default_factory=time.time)
    finished_at: str | None = None
    exit_code: int | None = None
    error: str | None = None
    cancelled: bool = False

    def public(self) -> dict[str, Any]:
        try:
            log_path = str(self.log_path.relative_to(ROOT)).replace("\\", "/")
        except ValueError:
            log_path = str(self.log_path)
        return {
            "job_id": self.job_id,
            "tier": self.tier,
            "formal": self.formal,
            "adapter": self.adapter,
            "dataset": self.dataset,
            "limit": self.limit,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "error": self.error,
            "log_path": log_path,
        }


class RuntimeManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._job: _Job | None = None

    def _active(self, job: _Job | None) -> bool:
        return bool(job and job.process is not None and job.process.poll() is None)

    def options(self) -> dict[str, Any]:
        tiers = tier_options()
        adapters = _adapters()
        datasets = _datasets()
        return {
            "tiers": tiers,
            "adapters": adapters,
            "datasets": datasets,
            "defaults": _defaults(tiers, adapters, datasets),
            "live": _read_json(LIVE),
        }

    def start(self, body: StartBody) -> dict[str, Any]:
        tiers = {item["level"]: item for item in tier_options()}
        if body.tier not in tiers:
            raise HTTPException(400, "未知评测档位")
        adapters = {item["name"] for item in _adapters()}
        if body.adapter not in adapters:
            raise HTTPException(400, "适配器未注册或不存在")
        datasets = {item["name"]: item for item in _datasets()}
        if body.dataset not in datasets:
            raise HTTPException(400, "题库不存在")
        if body.limit is not None and body.limit < 1:
            raise HTTPException(400, "题数上限须大于 0")
        if body.safety_replay and (body.tier != "T0" or body.formal):
            raise HTTPException(400, "安全回放只适用于 T0，且不能与正式合同同时使用")
        replay_path: Path | None = None
        if body.safety_replay:
            candidate = Path(body.safety_replay)
            if not candidate.is_absolute():
                candidate = ROOT / candidate
            candidate = candidate.resolve()
            if not candidate.is_relative_to(ROOT.resolve()) or not candidate.is_file():
                raise HTTPException(400, "安全回放文件必须在项目目录内且存在")
            replay_path = candidate

        with self._lock:
            if self._active(self._job):
                raise HTTPException(409, "已有评测正在运行，请先等待或停止")
            job_id = "run-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
            event_id = "ui-run:" + job_id
            codes = executable_codes_for_level(
                body.tier, formal=body.formal,
                diagnostic_replay=replay_path is not None,
            )
            store = ResultStore(_store_path())
            scheduler = TriggerScheduler(default_registry(), store)
            try:
                claimed = scheduler.claim(
                    event_id, body.tier, codes=codes,
                    extra={
                        "source": "console",
                        "formal": body.formal,
                        "diagnostic_replay": replay_path is not None,
                    },
                )
            except Exception as exc:  # noqa: BLE001 - 返回可读启动错误
                raise HTTPException(500, f"触发档案写入失败：{exc}") from exc
            if not claimed:
                raise HTTPException(409, "该触发事件已执行过")

            dataset = datasets[body.dataset]
            qa_path = ROOT / dataset["file"]
            command = [
                sys.executable, "-u", str(ROOT / "scripts" / "metrics_run_adapter.py"),
                "--adapter", body.adapter, "--qa", str(qa_path),
                "--trigger-level", body.tier, "--quiet",
            ]
            if body.formal:
                command.append("--formal")
            if body.limit is not None:
                command.extend(["--limit", str(body.limit)])
            if replay_path is not None:
                command.extend(["--safety-replay", str(replay_path)])
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            log_path = LOG_DIR / f"{job_id}.log"
            log_handle = log_path.open("a", encoding="utf-8")
            job = _Job(
                job_id=job_id, event_id=event_id, tier=body.tier, formal=body.formal,
                adapter=body.adapter, dataset=body.dataset, qa_path=str(qa_path),
                limit=body.limit,
                safety_replay=str(replay_path) if replay_path is not None else None,
                log_path=log_path, command=command, log_handle=log_handle,
            )
            env = os.environ.copy()
            env.setdefault("OPENKB_EVAL_ROOT", str(ROOT))
            env.setdefault("OPENKB_WEB_DIR", str(WEB))
            env.setdefault("PYTHONIOENCODING", "utf-8")
            try:
                _write_live({
                    "status": "starting",
                    "started_at": job.started_at,
                    "started_ts": job.started_ts,
                    "updated_at": "",
                    "updated_ts": 0.0,
                    "current": {},
                    "history": [],
                    "run_id": None,
                    "trigger_level": job.tier,
                    "formal": job.formal,
                    "diagnostic_replay": replay_path is not None,
                })
                job.process = subprocess.Popen(
                    command, cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
                    stdout=log_handle, stderr=subprocess.STDOUT,
                    text=True,
                )
            except OSError as exc:
                scheduler.finish(event_id, "failed")
                log_handle.close()
                job.status = "failed"
                job.error = str(exc)
                self._job = job
                raise HTTPException(500, f"评测进程启动失败：{exc}") from exc
            self._job = job
            threading.Thread(target=self._watch, args=(job, scheduler), daemon=True).start()
            return {"active": True, "job": job.public(), "live": _read_json(LIVE)}

    def _watch(self, job: _Job, scheduler: TriggerScheduler) -> None:
        process = job.process
        exit_code = process.wait() if process is not None else 1
        with self._lock:
            if job.cancelled:
                job.status = "stopped"
            else:
                job.status = "done" if exit_code == 0 else "failed"
            job.exit_code = exit_code
            job.finished_at = _now()
            if exit_code != 0 and not job.cancelled:
                job.error = f"评测进程退出码 {exit_code}"
            if job.log_handle is not None:
                try:
                    job.log_handle.close()
                except OSError:
                    pass
                job.log_handle = None
        try:
            scheduler.finish(job.event_id, "completed" if exit_code == 0 and not job.cancelled else "failed")
        except Exception:  # noqa: BLE001 - 进程结果以 job 状态为准
            pass
        if exit_code != 0:
            live = _read_json(LIVE)
            if live.get("status") not in {"done", "failed"}:
                live.update({
                    "status": "failed",
                    "error": job.error or "评测进程异常",
                    "updated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                    "updated_ts": time.time(),
                })
                try:
                    _write_live(live)
                except OSError:
                    pass

    def status(self) -> dict[str, Any]:
        with self._lock:
            job = self._job
            public = job.public() if job else None
            active = self._active(job)
            log_tail = _tail(job.log_path) if job and job.status in {"failed", "stopped"} else ""
        return {"active": active, "job": public, "live": _read_json(LIVE), "log_tail": log_tail}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            job = self._job
            if not self._active(job):
                raise HTTPException(409, "当前没有可停止的评测")
            assert job is not None and job.process is not None
            job.cancelled = True
            try:
                job.process.terminate()
            except OSError as exc:
                raise HTTPException(500, f"停止评测失败：{exc}") from exc
            return {"active": False, "job": job.public(), "message": "已请求停止，等待进程退出"}


class StartBody(BaseModel):
    tier: str
    adapter: str
    dataset: str
    limit: int | None = Field(default=None, ge=1)
    formal: bool = False
    safety_replay: str | None = None


manager = RuntimeManager()


@router.get("/ui/api/run/options")
def runtime_options() -> dict[str, Any]:
    return manager.options()


@router.post("/ui/api/run/start")
def runtime_start(body: StartBody) -> dict[str, Any]:
    return manager.start(body)


@router.post("/ui/api/run/stop")
def runtime_stop() -> dict[str, Any]:
    return manager.stop()


@router.get("/ui/api/run/status")
def runtime_status() -> dict[str, Any]:
    return manager.status()


@router.get("/run", include_in_schema=False)
def runtime_page() -> FileResponse:
    page = WEB / "run.html"
    if not page.is_file():
        raise HTTPException(404, "评测运行时页面尚未安装")
    return FileResponse(page, media_type="text/html; charset=utf-8")
