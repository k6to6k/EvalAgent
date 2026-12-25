from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from openkb_eval.evolve.agent_auto import _select_batch, run_auto_agent_after_evaluation


def _write_batch_db(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT)")
    connection.execute("CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, payload TEXT)")
    batches = {
        "private-batch": {
            "scope": {"adapter_id": "fg_whitebox", "track": "PRIVATE"},
            "results": [
                {"track": "PRIVATE", "provenance": {"trigger_level": "T2"},
                 "record_kind": "diagnostic"},
            ],
        },
        "public-batch": {
            "scope": {"adapter_id": "fg_whitebox", "track": "PUBLIC"},
            "results": [
                {"track": "PUBLIC", "provenance": {"trigger_level": "T2"},
                 "record_kind": "formal"},
                {"track": "PUBLIC", "provenance": {"trigger_level": "T2"},
                 "record_kind": "diagnostic"},
            ],
        },
    }
    for batch_id, payload in batches.items():
        connection.execute(
            "INSERT INTO eval_batch_runs VALUES (?, ?)", (batch_id, "RUN-NEW-0001"),
        )
        connection.execute(
            "INSERT INTO eval_batches VALUES (?, ?)", (batch_id, json.dumps(payload)),
        )
    connection.commit()
    connection.close()


def test_select_batch_picks_matching_public_formal_batch(tmp_path: Path) -> None:
    store = tmp_path / "report_store.db"
    _write_batch_db(store)
    selected = _select_batch(
        store, "RUN-NEW-0001",
        adapter_id="fg_whitebox", track="PUBLIC", trigger_level="T2",
    )
    assert selected is not None
    assert selected["batch_id"] == "public-batch"
    assert selected["n_results"] == 2
    assert selected["n_formal_results"] == 1
    assert _select_batch(
        store, "RUN-NEW-0001",
        adapter_id="other-adapter", track="PUBLIC", trigger_level="T2",
    ) is None


def test_auto_agent_skips_non_target_levels_without_calling_agent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OPENKB_EVAL_ROOT", str(tmp_path))
    monkeypatch.setenv("OPENKB_EVAL_AGENT_AUTO", "1")

    state = run_auto_agent_after_evaluation(
        evaluation_run_id="RUN-SKIP-0001",
        adapter_id="fg_whitebox",
        trigger_level="T1",
        formal=True,
        report_store=tmp_path / "eval/report_store.db",
    )
    assert state["status"] == "skipped"
    assert "T2/T3" in state["reason"]
    saved = tmp_path / "eval/agent_auto_runs/RUN-SKIP-0001.json"
    assert json.loads(saved.read_text(encoding="utf-8"))["status"] == "skipped"


def test_auto_agent_disabled_does_not_create_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OPENKB_EVAL_ROOT", str(tmp_path))
    monkeypatch.setenv("OPENKB_EVAL_AGENT_AUTO", "0")
    state = run_auto_agent_after_evaluation(
        evaluation_run_id="RUN-OFF-0001",
        adapter_id="fg_whitebox",
        trigger_level="T2",
        formal=True,
        report_store=tmp_path / "eval/report_store.db",
    )
    assert state["status"] == "disabled"
    assert not (tmp_path / "eval/agent_auto_runs/RUN-OFF-0001.json").exists()
