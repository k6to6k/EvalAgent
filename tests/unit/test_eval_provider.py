"""Generic Eval Provider serves Agent's dataset/metric contracts from a profile."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from openkb_eval.eval_provider import create_app, load_profile

ROOT = Path(__file__).resolve().parents[2]


def _client(profile_name: str) -> tuple[TestClient, str, str, str]:
    profile = load_profile(ROOT / "config" / profile_name)
    client = TestClient(create_app(profile))
    trigger = "T0" if profile.target_id == "fastgpt" else "T2"
    return client, profile.target_id, profile.adapter_id, trigger


def _create_body(
    client: TestClient, target: str, adapter: str, trigger: str,
    *, metric: str = "recall_in_domain",
) -> dict:
    health = client.get("/healthz").json()
    return {
        "adapter_id": adapter,
        "dataset_ids": ["QA-D1"],
        "dataset_versions": {"QA-D1": health["dataset_version"]},
        "metric_ids": [metric],
        "sampling": {"strategy": "all"},
        "diagnostic_id": "diag-provider-test",
        "trigger_level": trigger,
        "report_format": "markdown",
    }


def test_catalog_is_profile_driven_for_two_adapters() -> None:
    fastgpt, _, _, _ = _client("eval_provider.fastgpt.yaml")
    anythingllm, _, _, _ = _client("eval_provider.anythingllm.yaml")
    first = fastgpt.get("/api/v1/datasets/catalog", params={"track": "PUBLIC"}).json()
    second = anythingllm.get("/api/v1/datasets/catalog", params={"track": "PUBLIC"}).json()

    assert first["code"] == 0 and second["code"] == 0
    first_items = {item["dataset_id"]: item for item in first["data"]["items"]}
    second_items = {item["dataset_id"]: item for item in second["data"]["items"]}
    assert first_items["QA-D1"]["case_count"] == 220
    assert first_items["QA-D1"]["version"] == "ed723a175597a21a"
    assert second_items["QA-D1"]["case_count"] == 4
    assert second_items["QA-D1"]["version"] == "92b532caeed26317"
    assert first_items["QA-D1"]["group"] == "retrieval_qa"
    assert second_items["QA-D1"]["group"] == "retrieval_qa"


def test_metric_task_roundtrip_for_both_adapters() -> None:
    for profile_name in ("eval_provider.fastgpt.yaml", "eval_provider.anythingllm.yaml"):
        client, target, adapter, trigger = _client(profile_name)
        body = _create_body(client, target, adapter, trigger)
        created = client.post("/api/v1/tasks/create", json=body)
        assert created.status_code == 202, created.text
        task_id = created.json()["task_id"]

        detail = client.get(f"/api/v1/tasks/{task_id}/detail").json()
        assert detail["task"]["id"] == task_id
        assert detail["task"]["adapter_id"] == adapter
        assert detail["task"]["tested_system"] == target
        assert detail["task"]["status"] == "completed"

        result = client.get(
            "/api/v1/metrics/recall_in_domain/detail",
            params={
                "tested_system": target,
                "task_id": task_id,
                "adapter_id": adapter,
                "dataset_id": "QA-D1",
            },
        ).json()["result"]
        assert result["task_id"] == task_id
        assert result["diagnostic_id"] == "diag-provider-test"
        assert result["metric_id"] == "recall_in_domain"
        assert result["tested_system"] == target
        assert result["adapter_id"] == adapter
        assert result["track"] == "PUBLIC"
        assert result["datasets"][0]["dataset_id"] == "QA-D1"
        assert result["provenance"]["material_origin"] == "registered_resources"


def test_metric_result_keeps_stored_measurement_and_rejects_wrong_scope() -> None:
    client, target, adapter, trigger = _client("eval_provider.fastgpt.yaml")
    body = _create_body(client, target, adapter, trigger)
    created = client.post("/api/v1/tasks/create", json=body)
    task_id = created.json()["task_id"]
    result = client.get(
        "/api/v1/metrics/recall_in_domain/detail",
        params={
            "tested_system": target,
            "task_id": task_id,
            "adapter_id": adapter,
            "dataset_id": "QA-D1",
        },
    ).json()["result"]
    stored = result
    assert stored["value"] == 0.3090909090909091
    assert stored["status"] == "red"
    assert stored["record_kind"] == "formal"
    assert stored["sample"]["valid_count"] == 220

    wrong = body | {"trigger_level": "T3"}
    response = client.post("/api/v1/tasks/create", json=wrong)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "PROVIDER_RESULT_NOT_FOUND"


def test_provider_serves_matching_t2_anchor_without_changing_result() -> None:
    client, target, adapter, _ = _client("eval_provider.fastgpt.yaml")
    body = _create_body(client, target, adapter, "T2")
    created = client.post("/api/v1/tasks/create", json=body)
    assert created.status_code == 202, created.text
    task_id = created.json()["task_id"]
    result = client.get(
        "/api/v1/metrics/recall_in_domain/detail",
        params={
            "tested_system": target,
            "task_id": task_id,
            "adapter_id": adapter,
            "dataset_id": "QA-D1",
        },
    ).json()["result"]
    with sqlite3.connect(ROOT / "eval" / "report_store.db") as connection:
        row = connection.execute(
            "SELECT payload FROM eval_batches WHERE batch_id = ?", (result["batch_id"],),
        ).fetchone()
    assert row is not None, "provider must return a batch that exists in report_store"
    stored_results = json.loads(row[0])["results"]
    assert any(
        item["metric_id"] == "recall_in_domain"
        and item["track"] == "PUBLIC"
        and item["record_kind"] == "formal"
        and item["provenance"]["trigger_level"] == "T2"
        for item in stored_results
    )
    assert result["value"] == 0.3090909090909091
    assert result["status"] == "red"
    assert result["record_kind"] == "formal"
    assert result["provenance"]["trigger_level"] == "T2"
