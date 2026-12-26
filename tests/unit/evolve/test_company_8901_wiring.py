"""Unit tests for company insurance 8901 fresh Provider wiring and parameterization."""

from __future__ import annotations

import io
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import yaml

from openkb_eval.agent_core.agent_settings import Approver, load_agent_settings
from openkb_eval.evolve import eval_provider_http_measurement, formal_assembly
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


def test_formal_server_environment_exposes_errors_and_company_dataset_source(tmp_path):
    import formal_server

    tmp_db = tmp_path / "gov.sqlite"
    with closing(sqlite3.connect(str(tmp_db))) as conn:
        conn.execute("CREATE TABLE dataset (dataset_code TEXT, is_current INTEGER)")
        conn.execute("INSERT INTO dataset VALUES ('QA-D1', 1)")
        conn.commit()

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def __init__(self, url: str) -> None:
            self.url = url

        def open(self, req, timeout=10):
            if "/probe/v1/capability" in self.url:
                raise TimeoutError("probe timed out")
            if "/api/v1/datasets/catalog" in self.url:
                payload = {
                    "data": {
                        "items": [
                            {
                                "dataset_id": "QA-D1",
                                "version": "7096430d542668be",
                                "case_count": 119,
                                "group": "retrieval_qa",
                                "track": "PUBLIC",
                            }
                        ]
                    }
                }
                return _FakeResp(json.dumps(payload, ensure_ascii=False).encode())
            raise RuntimeError(f"unexpected url: {self.url}")

    with patch.object(
        eval_provider_http_measurement,
        "build_url_opener",
        side_effect=lambda url, **kwargs: _FakeOpener(url),
    ):
        env = formal_server.build_environment_payload(
            COMPANY_CFG, tmp_db, target_id="fastgpt_company_insurance",
        )

    assert env["probe_error"] is not None
    assert "TimeoutError" in env["probe_error"]
    assert env["dataset_error"] is None
    assert env["dataset_version"] == "7096430d542668be"
    assert len(env["datasets"]) == 1
    assert "麦芽公司保险知识库" in env["datasets"][0]["source"]
    assert "湖大" not in env["datasets"][0]["source"]


def test_inspect_formal_capabilities_eval_provider_http_fail_closed(tmp_path):
    dummy_db = tmp_path / "handoff.sqlite"
    dummy_db.write_bytes(b"")
    dummy_shared = tmp_path / "shared.sqlite"
    dummy_shared.write_bytes(b"")
    dummy_rules = tmp_path / "rules.yaml"
    dummy_rules.write_text("rules: []\n", encoding="utf-8")

    def _run(wiring: dict, baseline_report: dict | None, *, provider_fresh: bool = True) -> dict:
        with (
            patch.object(formal_assembly, "_probe_capability", return_value={"capability": "probe", "available": True, "reason": "ok"}),
            patch.object(formal_assembly, "_dataset_capability", return_value={"capability": "dataset", "available": True, "reason": "ok"}),
            patch.object(
                formal_assembly,
                "_metric_capability",
                return_value={
                    "capability": "metric",
                    "available": True,
                    "kind": "provider",
                    "fresh_measurement": provider_fresh,
                    "reason": "ok",
                },
            ),
            patch.object(formal_assembly, "_llm_capability", return_value={"capability": "llm", "available": True, "reason": "ok"}),
        ):
            caps = formal_assembly.inspect_formal_capabilities(
                config_path=COMPANY_CFG,
                handoff_db=dummy_db,
                accounts=[{"user": "qa1", "role": "quality"}],
                approvers=(Approver(name="qa1", role="quality"), Approver(name="ops1", role="ops")),
                target_id="fastgpt_company_insurance",
                shared_path=str(dummy_shared),
                shared_run="RUN-20261224-0001",
                rules_path=str(dummy_rules),
                live_service_check=True,
                baseline_report=baseline_report,
                measurement_wiring=wiring,
            )
        return next(c for c in caps["capabilities"] if c["capability"] == "fresh_measurement")

    # Happy path: wired + eval_provider_http + provider_fresh + baseline qualified => available
    ok_cap = _run(
        {"wired": True, "provider_kind": "eval_provider_http", "runner_ok": True, "error": None},
        {"qualified": True, "acceptance": {"matched": True}},
    )
    assert ok_cap["available"] is True
    assert ok_cap["source"] == "eval_provider_http"

    # Fail-closed when wired=False even though remote 8901 reports fresh_measurement=True
    unwired_cap = _run(
        {"wired": False, "provider_kind": "eval_provider_http", "runner_ok": False, "error": "missing cfg"},
        {"qualified": True, "acceptance": {"matched": True}},
    )
    assert unwired_cap["available"] is False
    assert unwired_cap["source"] == "eval_provider_http"

    # Fail-closed when baseline_report.qualified=False even though wired=True and provider_fresh=True
    bad_base_cap = _run(
        {"wired": True, "provider_kind": "eval_provider_http", "runner_ok": True, "error": None},
        {"qualified": False, "acceptance": {"matched": False}},
    )
    assert bad_base_cap["available"] is False

    # Fail-closed with explicit non-empty reason when provider_fresh=False
    stale_cap = _run(
        {"wired": True, "provider_kind": "eval_provider_http", "runner_ok": True, "error": None},
        {"qualified": True, "acceptance": {"matched": True}},
        provider_fresh=False,
    )
    assert stale_cap["available"] is False
    assert "fresh_measurement=true" in stale_cap["reason"]


def test_retest_company_8901_config_declares_http_provider_and_shared_db():
    cfg_path = ROOT / "config" / "retest.company_8901.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["kind"] == "eval_provider_http"
    assert ":8901" in cfg["provider_base_url"]
    assert cfg["target_id"] == "fastgpt_company_insurance"
    assert cfg["adapter_id"] == "fg_whitebox_company"
    assert cfg["corpus_fingerprint"] == "e4e06c870a061b1c"
    assert cfg["shared_db_path"] == "eval/agent_input/shared_v13_company.sqlite3"
    assert cfg["scoped_retest_authorization"]["approved"] is False
