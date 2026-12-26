"""Unit tests for company insurance 8901 fresh Provider wiring and parameterization."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import yaml

from openkb_eval.agent_core.agent_settings import load_agent_settings
from openkb_eval.evolve import formal_assembly
from openkb_eval.evolve.management.service import ManagementService

ROOT = Path(__file__).resolve().parents[3]
COMPANY_CFG = ROOT / "config" / "agent.company_fresh.yaml"


def test_company_fresh_config_binds_8901_and_8093_without_secrets():
    raw = yaml.safe_load(COMPANY_CFG.read_text(encoding="utf-8"))
    svc = raw["services"]
    assert svc["target"] == "fastgpt_company_insurance"
    assert svc["adapter_id"] == "fg_whitebox_company"
    assert svc["adapter_config"] == "adapters/fg-whitebox-company/adapter.yaml"
    assert ":8093" in svc["probe"]["base_url"]
    assert ":8901" in svc["dataset"]["base_url"]
    assert ":8901/api/v1" in svc["metric"]["base_url"]
    assert "8110" not in svc["probe"]["base_url"]
    assert "8900" not in svc["metric"]["base_url"]
    text = COMPANY_CFG.read_text(encoding="utf-8")
    assert "password:" not in text.lower()
    assert "api_key:" not in text.lower()
    settings = load_agent_settings(COMPANY_CFG)
    assert settings.services.target == "fastgpt_company_insurance"


def test_metric_capability_respects_provider_fresh_measurement_flag(monkeypatch):
    monkeypatch.setenv("OPENKB_EVALAGENT_METRIC_TOKEN", "test-token-placeholder")
    settings = load_agent_settings(COMPANY_CFG)

    def fake_http(url: str, headers=None, timeout=10.0):
        if url.endswith("/healthz"):
            return 200, {
                "status": "ok",
                "provider": "openkb-eval-generic",
                "target_id": "fastgpt_company_insurance",
                "adapter_id": "fg_whitebox_company",
                "track": "PUBLIC",
                "dataset_version": "7096430d542668be",
                "fresh_measurement": True,
            }, None
        if url.endswith("/api/v1/metrics/recall_in_domain/cases/list"):
            return 200, {"items": []}, None
        return 404, None, "unexpected"

    with patch.object(formal_assembly, "_http_json", side_effect=fake_http):
        cap = formal_assembly._metric_capability(settings)
    assert cap["available"] is True
    assert cap["kind"] == "provider"
    assert cap["fresh_measurement"] is True
    assert cap["target_id"] == "fastgpt_company_insurance"

    def fake_http_readonly(url: str, headers=None, timeout=10.0):
        if url.endswith("/healthz"):
            return 200, {
                "status": "ok",
                "provider": "openkb-eval-generic",
                "target_id": "fastgpt_company_insurance",
                "adapter_id": "fg_whitebox_company",
                "track": "PUBLIC",
                "dataset_version": "7096430d542668be",
                "fresh_measurement": False,
            }, None
        if url.endswith("/api/v1/metrics/recall_in_domain/cases/list"):
            return 200, {"items": []}, None
        return 404, None, "unexpected"

    with patch.object(formal_assembly, "_http_json", side_effect=fake_http_readonly):
        cap_ro = formal_assembly._metric_capability(settings)
    assert cap_ro["available"] is True
    assert cap_ro["fresh_measurement"] is False


def test_metric_capability_fails_closed_on_mismatched_target(monkeypatch):
    monkeypatch.setenv("OPENKB_EVALAGENT_METRIC_TOKEN", "test-token-placeholder")
    settings = load_agent_settings(COMPANY_CFG)

    def fake_http_wrong_target(url: str, headers=None, timeout=10.0):
        if url.endswith("/healthz"):
            return 200, {
                "status": "ok",
                "provider": "openkb-eval-generic",
                "target_id": "fastgpt",
                "adapter_id": "fg_whitebox",
                "track": "PUBLIC",
                "dataset_version": "ed723a175597a21a",
                "fresh_measurement": True,
            }, None
        return 404, None, "unexpected"

    with patch.object(formal_assembly, "_http_json", side_effect=fake_http_wrong_target):
        cap = formal_assembly._metric_capability(settings)
    assert cap["available"] is False
    assert "不一致" in cap["reason"]


def test_formal_server_and_service_remove_hardcoded_8110_and_version_sentinel():
    fs_text = (ROOT / "formal_server.py").read_text(encoding="utf-8")
    assert '"unverified:fastgpt-effective-version-unavailable"' not in fs_text
    assert 'startswith("unverified:")' in fs_text

    svc_text = (ROOT / "src" / "openkb_eval" / "evolve" / "management" / "service.py").read_text(encoding="utf-8")
    assert "目标探针/新测量 Provider" in svc_text
    assert callable(getattr(ManagementService, "_require_measurement_service", None))


def test_formal_server_environment_exposes_errors_and_company_dataset_source():
    fs_text = (ROOT / "formal_server.py").read_text(encoding="utf-8")
    assert '"probe_error": None' in fs_text
    assert '"dataset_error": None' in fs_text
    assert "_COMPANY_DATASET_SOURCE" in fs_text
    assert "麦芽公司保险知识库" in fs_text


def test_retest_company_8901_config_declares_http_provider_and_shared_db():
    cfg_path = ROOT / "config" / "retest.company_8901.json"
    import json

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["kind"] == "eval_provider_http"
    assert ":8901" in cfg["provider_base_url"]
    assert cfg["target_id"] == "fastgpt_company_insurance"
    assert cfg["adapter_id"] == "fg_whitebox_company"
    assert cfg["corpus_fingerprint"] == "e4e06c870a061b1c"
    assert cfg["shared_db_path"] == "eval/agent_input/shared_v13_company.sqlite3"
    assert cfg["scoped_retest_authorization"]["approved"] is False
