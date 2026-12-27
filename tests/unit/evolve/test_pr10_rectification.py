"""PR10 合并前整改（P0-1~P0-5）专项测试。

覆盖：
- P0-1：company_fresh.yaml 空 base_url/model 回落 .env（_apply_env_overrides 值非空判据）
- P0-2：空批次同步不得误报成功（synced_runs > 0 门槛）
- P0-4：11-P04 验证成功判据包含规划合法性（overall_ok 含 valid_recipes）
- P0-5：11-P03 live 如实返回 NOT_IMPLEMENTED，不伪造线上验证成功
"""

from __future__ import annotations

import inspect
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from openkb_eval.agent_core.agent_settings import load_agent_settings
from openkb_eval.evolve.company_shared_sync import (
    init_empty_v13_shared_db,
    sync_report_store_with_corpus_fingerprint,
)

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

CORPUS_FP = "e4e06c870a061b1c"


def test_p01_empty_base_url_model_falls_back_to_env(monkeypatch) -> None:
    """P0-1：company_fresh.yaml 空 base_url/model 不得占位阻止 .env 模型切换。"""
    gateway = "https://model-api-v3.myaifast.com/maiya/v1"
    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_BASE_URL", gateway)
    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_MODEL", "GLM-5.3-Flash")
    settings = load_agent_settings(str(ROOT / "config" / "agent.company_fresh.yaml"))
    assert settings.llm.base_url == gateway
    assert settings.llm.model == "GLM-5.3-Flash"
    assert settings.llm.timeout_s == 300
    assert settings.llm.max_retries == 2


def test_p02_empty_batch_sync_reports_failure(tmp_path: Path) -> None:
    """P0-2：空批次同步（0 run）不得认定为同步成功。"""
    store = tmp_path / "report_store_empty.db"
    with closing(sqlite3.connect(store)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS eval_batches (batch_id TEXT, payload TEXT)")

    shared_db = tmp_path / "shared_empty.sqlite3"
    init_empty_v13_shared_db(shared_db)

    result = sync_report_store_with_corpus_fingerprint(
        store,
        shared_db,
        corpus_fingerprint=CORPUS_FP,
        batch_ids=["nonexistent-batch"],
    )
    assert result["ok"] is False
    assert result["synced_runs"] == 0


def test_p04_overall_ok_includes_recipe_validity() -> None:
    """P0-4：11-P04 live 成功判据必须包含规划合法性（valid_recipes）。"""
    import verify_ab_11p04_dual_model as p04

    src = inspect.getsource(p04.run_live)
    assert "valid_recipes" in src
    assert "overall_ok = both_callable and both_valid_attr and valid_recipes" in src


def test_p05_11p03_live_returns_not_implemented(monkeypatch) -> None:
    """P0-5：11-P03 live 如实返回 NOT_IMPLEMENTED，不伪造线上验证成功。"""
    import verify_ab_11p03_multi_round as p03

    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_BASE_URL", "https://model-api-v3.myaifast.com/maiya/v1")
    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_API_KEY", "test-key")
    monkeypatch.setenv("OPENKB_EVALAGENT_LLM_MODEL", "deepseek-v4.1-flash")
    report = p03.run_live_check()
    assert report["status"] == "NOT_IMPLEMENTED"
    assert report["ok"] is False
    assert report["evidence_level"] == "not_implemented"
