"""Build a simulated multi-week FastGPT corpus-growth sequence for EvalAgent.

Each stage runs the normal ``fg_whitebox x LOCAL-2026`` 107-question T0 formal
evaluation against an in-memory FastGPT snapshot (database untouched). The
existing metrics writer emits the shared v1.3 input. Only the shared-DB dates
of the new synthetic batch_ids are then moved to artificial weeks; real
batches and the evaluator's report store timestamps are never changed.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

DEFAULT_STAGES = "500,900,1300,1613"
DEFAULT_DATES = "2026-10-05,2026-10-12,2026-10-19,2026-10-26"
DEFAULT_PORT = 8112
REPORT_STORE = ROOT / "eval" / "report_store.db"
QA = ROOT / "eval" / "datasets" / "LOCAL-2026" / "qa.jsonl"
SHARED_INPUT = ROOT / "eval" / "agent_input" / "shared_v13.sqlite3"
MANIFEST = ROOT / "eval" / "agent_input" / "simulation_manifest.json"
RUNTIME = ROOT / "eval" / "agent_input" / "simulation_runtime"


def _json(url: str, timeout: float = 5.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def _wait_snapshot(port: int, doc_count: int, timeout_s: float = 120.0) -> dict:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            data = _json(f"http://127.0.0.1:{port}/version")
            if int(data.get("documents") or 0) == doc_count:
                return data
            last = data
        except Exception as exc:  # noqa: BLE001 - process may still be starting
            last = str(exc)
        time.sleep(0.5)
    raise RuntimeError(f"snapshot {port}/{doc_count} not ready: {last}")


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=8)


def _delete_simulated_rows(batch_ids: list[str]) -> None:
    if not batch_ids:
        return
    with sqlite3.connect(SHARED_INPUT) as db:
        marks = ",".join("?" for _ in batch_ids)
        run_ids = [
            row[0]
            for row in db.execute(
                f"SELECT id FROM run WHERE run_code IN ({marks})", batch_ids
            )
        ]
        if run_ids:
            rmarks = ",".join("?" for _ in run_ids)
            db.execute(f"DELETE FROM run_metric WHERE run_id IN ({rmarks})", run_ids)
            db.execute(f"DELETE FROM run_dataset WHERE run_id IN ({rmarks})", run_ids)
            db.execute(f"DELETE FROM evidence WHERE related_run_id IN ({rmarks})", run_ids)
            db.execute(f"DELETE FROM run WHERE id IN ({rmarks})", run_ids)


def _prepare_adapter(stage: int, port: int) -> tuple[Path, dict]:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    base = yaml.safe_load(
        (ROOT / "adapters" / "fg-whitebox" / "adapter.yaml").read_text(encoding="utf-8")
    )
    config = copy.deepcopy(base)
    config["base_url"] = f"http://127.0.0.1:{port}"
    config_path = RUNTIME / f"fg_whitebox_stage_{stage}.yaml"
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    registry_path = RUNTIME / "adapter_registry.json"
    registry_path.write_text(
        json.dumps({"fg_whitebox": {"config": config, "config_path": str(config_path)}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return registry_path, config


def _batch_ids_after(before_rowids: set[int]) -> list[str]:
    with sqlite3.connect(REPORT_STORE) as db:
        rows = list(db.execute("SELECT rowid, batch_id FROM eval_batches"))
    return [batch_id for rowid, batch_id in rows if rowid not in before_rowids]


def _read_batches(batch_ids: list[str]) -> list[dict]:
    if not batch_ids:
        return []
    with sqlite3.connect(REPORT_STORE) as db:
        marks = ",".join("?" for _ in batch_ids)
        return [
            json.loads(payload)
            for (payload,) in db.execute(
                f"SELECT payload FROM eval_batches WHERE batch_id IN ({marks})", batch_ids
            )
        ]


def _apply_simulated_date(batch_ids: list[str], day: date) -> None:
    started = datetime(day.year, day.month, day.day, 9, 0, tzinfo=UTC)
    finished = started + timedelta(minutes=3)
    with sqlite3.connect(SHARED_INPUT) as db:
        for batch_id in batch_ids:
            row = db.execute("SELECT id FROM run WHERE run_code=?", (batch_id,)).fetchone()
            if row is None:
                raise RuntimeError(f"shared writer missing run_code {batch_id}")
            run_id = int(row[0])
            db.execute(
                "UPDATE run SET started_at=?, finished_at=?, created_at=? WHERE id=?",
                (started.isoformat(), finished.isoformat(), started.isoformat(), run_id),
            )
            db.execute(
                "UPDATE run_metric SET computed_at=? WHERE run_id=?",
                (finished.isoformat(), run_id),
            )


def _save_manifest(manifest: dict) -> None:
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    temp = MANIFEST.with_suffix(".json.tmp")
    temp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(MANIFEST)


def _require_monday(raw: str) -> date:
    value = date.fromisoformat(raw)
    if value.weekday() != 0:
        raise SystemExit(f"date {raw} is not a Monday")
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stages", default=DEFAULT_STAGES)
    parser.add_argument("--dates", default=DEFAULT_DATES)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--qa", default=str(QA))
    parser.add_argument("--fresh", action="store_true", help="remove previous simulated rows listed in manifest")
    args = parser.parse_args()
    qa_path = Path(args.qa)
    if not qa_path.is_absolute():
        qa_path = ROOT / qa_path
    stages = [int(item) for item in args.stages.split(",") if item.strip()]
    dates = [_require_monday(item.strip()) for item in args.dates.split(",") if item.strip()]
    if len(stages) != len(dates):
        raise SystemExit("stages and dates must have the same length")
    if len(set(stages)) != len(stages):
        raise SystemExit("stages must be unique")
    if any(later <= earlier for earlier, later in zip(dates, dates[1:], strict=False)):
        raise SystemExit("dates must be strictly increasing")

    previous = {}
    if MANIFEST.is_file():
        old = json.loads(MANIFEST.read_text(encoding="utf-8"))
        previous = {int(item["doc_count"]): item for item in old.get("stages", [])}
        if args.fresh:
            _delete_simulated_rows([
                batch_id
                for item in old.get("stages", [])
                for batch_id in item.get("batch_ids", [])
            ])
            previous = {}
    manifest = {
        "description": "Simulated FastGPT corpus growth for EvalAgent shared-input trend check",
        "target_system": "fastgpt",
        "adapter": "fg_whitebox",
        "dataset": qa_path.parent.name,
        "qa_path": str(qa_path),
        "question_dataset_version": None,
        "shared_db": str(SHARED_INPUT),
        "dates_note": "only shared-DB dates of synthetic batches are fabricated; report_store dates remain actual",
        "stages": [],
    }
    for index, doc_count in enumerate(stages):
        day = dates[index]
        if doc_count in previous:
            item = previous[doc_count]
            manifest["stages"].append({**item, "date": day.isoformat()})
            continue
        stage = index + 1
        RUNTIME.mkdir(parents=True, exist_ok=True)
        snapshot_log = RUNTIME / f"snapshot_{doc_count}.log"
        run_log = RUNTIME / f"eval_{doc_count}.log"
        registry_path, _config = _prepare_adapter(stage, args.port)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        env["PYTHONIOENCODING"] = "utf-8"
        env["OPENKB_EVAL_ADAPTER_REGISTRY"] = str(registry_path)
        env["OPENKB_EVAL_AGENT_SHARED_DB"] = str(SHARED_INPUT)
        snapshot_handle = snapshot_log.open("w", encoding="utf-8")
        snapshot = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts" / "fastgpt_snapshot_server.py"),
             "--port", str(args.port), "--doc-count", str(doc_count),
             "--qa", str(qa_path), "--label", f"sim-{doc_count}"],
            cwd=str(ROOT), stdout=snapshot_handle, stderr=subprocess.STDOUT, env=env,
        )
        try:
            version_info = _wait_snapshot(args.port, doc_count)
            snapshot_meta = json.loads(
                snapshot_log.read_text(encoding="utf-8").splitlines()[0]
            )
            with sqlite3.connect(REPORT_STORE) as db:
                before_rowids = {row[0] for row in db.execute("SELECT rowid FROM eval_batches")}
            command = [
                sys.executable, str(ROOT / "scripts" / "metrics_run_adapter.py"),
                "--adapter", "fg_whitebox", "--qa", str(qa_path),
                "--trigger-level", "T0", "--formal", "--quiet",
                "--targets", str(ROOT / "config" / "metric_targets.json"),
                "--out", str(ROOT / "eval" / "runs"),
                "--store", str(REPORT_STORE),
            ]
            with run_log.open("w", encoding="utf-8") as handle:
                completed = subprocess.run(
                    command, cwd=str(ROOT), env=env, stdout=handle, stderr=subprocess.STDOUT,
                    timeout=1800, check=False,
                )
            if completed.returncode != 0:
                raise RuntimeError(f"evaluation stage {doc_count} failed; see {run_log}")
            new_ids = _batch_ids_after(before_rowids)
            if not new_ids:
                raise RuntimeError(f"evaluation stage {doc_count} produced no report batches")
            _apply_simulated_date(new_ids, day)
            batches = _read_batches(new_ids)
            assert len(batches) == len(new_ids)
            main = max(batches, key=lambda item: len(item.get("results") or []))
            with sqlite3.connect(REPORT_STORE) as db:
                run_ids = [
                    row[0]
                    for batch_id in new_ids
                    for row in db.execute(
                        "SELECT run_id FROM eval_batch_runs WHERE batch_id=?", (batch_id,)
                    )
                ]
            dataset_versions = sorted({
                str(entry.get("version"))
                for item in batches
                for result in (item.get("results") or [])
                for entry in (result.get("datasets") or [])
                if isinstance(entry, dict) and entry.get("version")
            })
            entry = {
                "stage": stage,
                "doc_count": int(version_info.get("documents") or doc_count),
                "chunk_count": int(version_info.get("chunks") or 0),
                "unique_doc_keys": int(snapshot_meta.get("unique_doc_keys") or 0),
                "corpus_version": str(version_info.get("versionHash") or ""),
                "date": day.isoformat(),
                "week": day.isoformat(),
                "batch_ids": new_ids,
                "main_batch_id": str(main.get("batch_id") or ""),
                "run_ids": sorted(set(run_ids)),
                "dataset_versions": dataset_versions,
                "actual_eval_started_at": str(main.get("started_at") or ""),
                "actual_eval_finished_at": str(main.get("finished_at") or ""),
            }
            manifest["stages"].append(entry)
            if dataset_versions:
                manifest["question_dataset_version"] = dataset_versions[0]
            manifest["stages"] = sorted(manifest["stages"], key=lambda item: item["stage"])
            manifest["latest_batch_id"] = str(main.get("batch_id") or "")
            _save_manifest(manifest)
            print(json.dumps(entry, ensure_ascii=False), flush=True)
        finally:
            _stop(snapshot)
            snapshot_handle.close()

    manifest["stages"] = sorted(manifest["stages"], key=lambda item: item["stage"])
    if manifest["stages"]:
        manifest["latest_batch_id"] = manifest["stages"][-1]["main_batch_id"]
        last = manifest["stages"][-1]
        manifest["question_dataset_version"] = (
            last.get("dataset_versions") or [manifest.get("question_dataset_version")]
        )[0]
    _save_manifest(manifest)
    print("WROTE", MANIFEST)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
