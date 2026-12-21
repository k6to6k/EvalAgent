"""A-compatibility checks for the migrated judge consumer and provider client.

The B-side consumer/provider were migrated without touching A's
``openkb_eval.judge.client``.  These tests pin the integration contract:

* the consumer re-reads calibration on every request (v1 -> v2 -> v1, no restart);
* tampered/missing/unknown-version calibration fails closed and leaks no secrets;
* A's ``judge.client`` API and ``answer_correctness`` still work unchanged;
* ``inspect_formal_capabilities`` reports ``judge_consumer`` as available only
  when an endpoint is configured, reachable and serving the exact expected
  judge/prompt versions -- the migrated module alone is not treated as a service.
"""
from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient

from judge_consumer import create_consumer_app
from openkb_eval.agent_core.agent_settings import Approver
from openkb_eval.evolve.formal_assembly import inspect_formal_capabilities
from openkb_eval.judge import client as a_judge_client
from openkb_eval.judge import provider_client
from openkb_eval.judge.calibration import calibration_from_dict, load_calibration

HANDOFF_ACCOUNTS = {"qa": {"role": "quality"}, "ops": {"role": "ops"}}
APPROVERS = (Approver("qa", "quality"), Approver("ops", "ops"))


def _state(version: str, prompt: str | None = None) -> dict[str, Any]:
    return {
        "judge_version": version,
        "prompt_version": prompt if prompt is not None else "p" + version[-1],
        "canary_band": {"lower": 0.8, "upper": 1.0},
        "iaa_kappa": 0.65,
    }


def _write(path: Path, payload: dict[str, Any] | str) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    path.write_text(text, encoding="utf-8")


@contextmanager
def _running_consumer(calibration: Path) -> Iterator[str]:
    """Serve the real consumer app on an ephemeral 127.0.0.1 port (no external call)."""
    app = create_consumer_app(calibration)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not server.started or not server.servers:
        raise RuntimeError("judge consumer did not start")
    port = int(server.servers[0].sockets[0].getsockname()[1])
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        if thread.is_alive():  # pragma: no cover - cleanup guard
            server.force_exit = True
            thread.join(timeout=5)


def _inspect(
    calibration: Path,
    *,
    config_path: Path | None = None,
    judge_consumer_url: str | None = None,
) -> dict[str, Any]:
    db = calibration.parent / "handoff.sqlite"
    if not db.exists():
        db.write_bytes(b"")
    return inspect_formal_capabilities(
        config_path=config_path or calibration.parent / "missing-agent.yaml",
        handoff_db=db,
        accounts=HANDOFF_ACCOUNTS,
        approvers=APPROVERS,
        calibration_path=calibration,
        judge_consumer_url=judge_consumer_url,
    )


def _by_name(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["capability"]: item for item in report["capabilities"]}


# ---------------------------------------------------------------------------
# Consumer: live reload, tamper and unknown-version fail closed
# ---------------------------------------------------------------------------


def test_consumer_reads_v1_v2_and_restores_without_restart(tmp_path: Path) -> None:
    calibration = tmp_path / "calibration.json"
    _write(calibration, _state("v1"))
    client = TestClient(create_consumer_app(calibration))

    first = client.get("/health").json()
    assert first["status"] == "ok"
    assert first["judge_version"] == "v1" and first["prompt_version"] == "p1"
    assert first["sha256"] == client.get("/v1/judge/calibration").json()["sha256"]

    _write(calibration, _state("v2"))
    second = client.get("/health").json()
    assert second["status"] == "ok"
    assert second["judge_version"] == "v2" and second["prompt_version"] == "p2"
    assert second["sha256"] != first["sha256"]
    current = client.get("/v1/judge/calibration").json()
    assert current["status"] == "ok" and current["state"]["judge_version"] == "v2"
    policy = client.post("/v1/judge/policy", json={"iaa_kappa": 0.65}).json()
    assert policy["status"] == "ok"
    assert policy["judge_version"] == "v2" and policy["prompt_version"] == "p2"
    assert policy["within_calibration"] is True
    assert policy["sha256"] == second["sha256"]

    _write(calibration, _state("v1"))
    third = client.get("/health").json()
    assert third["status"] == "ok"
    assert third["judge_version"] == "v1" and third["prompt_version"] == "p1"
    assert third["sha256"] == first["sha256"]
    restored = client.post("/v1/judge/policy", json={"iaa_kappa": 0.65}).json()
    assert restored["judge_version"] == "v1" and restored["within_calibration"] is True


def test_tampered_or_missing_calibration_fails_closed_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENKB_JUDGE_API_KEY", "KEY-SENTINEL-NEVER-PRINT")
    calibration = tmp_path / "calibration.json"
    _write(calibration, _state("v1"))
    client = TestClient(create_consumer_app(calibration))
    assert client.get("/health").json()["status"] == "ok"

    malformed: list[dict[str, Any] | str] = [
        '{"judge_version": "v1", "prompt_version": "TOP-SECRET-TAMPER"',  # broken JSON
        {"judge_version": "v1", "prompt_version": "p1", "iaa_kappa": "TOP-SECRET-TAMPER"},
        {"judge_version": "v1", "prompt_version": "p1"},  # missing canary_band
        {"judge_version": "v1", "prompt_version": "p1", "canary_band": {"lower": 1.0, "upper": 0.8}},
    ]
    for payload in malformed:
        _write(calibration, payload)
        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "error" and body["code"] == "JUDGE_CALIBRATION_INVALID"
        assert "judge_version" not in body and "sha256" not in body
        assert "TOP-SECRET-TAMPER" not in health.text
        assert "KEY-SENTINEL-NEVER-PRINT" not in health.text
        for response in (
            client.get("/v1/judge/calibration"),
            client.post("/v1/judge/policy", json={"iaa_kappa": 0.65}),
            client.post("/v1/judge/score", json={"question": "q", "answer": "a"}),
        ):
            assert response.status_code == 503
            assert response.json()["detail"]["code"] == "JUDGE_CALIBRATION_INVALID"
            assert "TOP-SECRET-TAMPER" not in response.text

    calibration.unlink()
    health = client.get("/health").json()
    assert health["status"] == "error" and health["code"] == "JUDGE_CALIBRATION_UNAVAILABLE"
    assert client.get("/v1/judge/calibration").status_code == 503
    assert client.post(
        "/v1/judge/policy", json={"iaa_kappa": 0.65},
    ).json()["detail"]["code"] == "JUDGE_CALIBRATION_UNAVAILABLE"

    # Not wedged: restoring a valid calibration makes reads work again.
    _write(calibration, _state("v1"))
    assert client.get("/health").json()["status"] == "ok"


def test_unknown_prompt_version_fails_closed_before_provider_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENKB_JUDGE_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("OPENKB_JUDGE_MODEL", "judge-test-model")
    monkeypatch.setenv("OPENKB_JUDGE_API_KEY", "KEY-SENTINEL-NEVER-PRINT")
    calibration = tmp_path / "calibration.json"
    _write(calibration, _state("v9", "p9"))
    client = TestClient(create_consumer_app(calibration))

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "error"
    assert health.json()["code"] == "JUDGE_PROMPT_VERSION_UNKNOWN"
    assert "KEY-SENTINEL-NEVER-PRINT" not in health.text
    assert client.get("/v1/judge/calibration").json()["detail"]["code"] == "JUDGE_PROMPT_VERSION_UNKNOWN"
    assert client.post(
        "/v1/judge/policy", json={"iaa_kappa": 0.65},
    ).json()["detail"]["code"] == "JUDGE_PROMPT_VERSION_UNKNOWN"

    def _must_not_call(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("unknown prompt version must not reach the provider")

    monkeypatch.setattr(provider_client.urllib.request, "urlopen", _must_not_call)
    score = client.post("/v1/judge/score", json={"question": "q", "answer": "a"})
    assert score.status_code == 503
    assert score.json()["detail"]["code"] == "JUDGE_PROMPT_VERSION_UNKNOWN"


# ---------------------------------------------------------------------------
# A judge/client.py untouched; provider_client is additive and testable offline
# ---------------------------------------------------------------------------


def test_a_judge_client_api_and_answer_correctness_remain_intact() -> None:
    from openkb_eval.judge import answer_correctness
    from openkb_eval.judge import config as judge_config
    from openkb_eval.metrics.answer_inputs import AnswerSample
    from openkb_eval.probes.strict.types import QueryResult

    # A's module keeps its own three names and does not gain B's provider class.
    assert issubclass(a_judge_client.JudgeError, ValueError)
    assert callable(a_judge_client.CompletionClient)
    assert callable(a_judge_client.ChatCompletionsClient)
    assert not hasattr(a_judge_client, "OpenAICompatJudgeClient")
    assert provider_client.OpenAICompatJudgeClient is not a_judge_client.ChatCompletionsClient
    assert callable(judge_config.client_from_environment)

    # A's URL guard/constructor still behave as before (no request is sent).
    with pytest.raises(a_judge_client.JudgeError):
        a_judge_client.ChatCompletionsClient(base_url="http://example.com/v1", api_key="k", model="m")
    a_client = a_judge_client.ChatCompletionsClient(
        base_url="https://judge.invalid/v1", api_key="k", model="m",
    )
    assert hasattr(a_client, "complete") and not hasattr(a_client, "score")
    assert a_client.judge_calls == 0

    # answer_correctness still consumes the A CompletionClient protocol.
    class _FakeCompletion:
        def complete(self, *, system: str, user: str) -> tuple[str, str]:
            assert "Judge answer correctness" in system
            assert "事实A" in user
            return json.dumps([{"id": 0, "label": "covered"}, {"id": 1, "label": "contradicted"}]), "fake-a"

    sample = AnswerSample(
        case_id="a1", dataset_id="QA-D5", track="PRIVATE", question="问题",
        response=QueryResult(answer="答案", citations=[], latency_ms=1, tokens_in=1, tokens_out=1),
        gold_answer="标准答案", key_facts=("事实A", "事实B"),
    )
    judgements = answer_correctness.AnswerCorrectnessJudge(_FakeCompletion())(sample)
    assert {fact: j.label for fact, j in judgements.items()} == {
        "事实A": "covered", "事实B": "contradicted",
    }


def test_provider_client_env_aliases_and_offline_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(provider_client.JudgeProviderError) as exc:
        provider_client.JudgeConnection.from_env({})
    assert exc.value.code == "JUDGE_PROVIDER_CONFIG_MISSING"

    # B names remain primary; A's OPENKB_EVAL_JUDGE_* names are accepted fallbacks.
    conn = provider_client.JudgeConnection.from_env({
        "OPENKB_JUDGE_BASE_URL": "https://judge.example/v1",
        "OPENKB_JUDGE_MODEL": "judge-model",
        "OPENKB_JUDGE_API_KEY": "KEY-SENTINEL-NEVER-PRINT",
        "OPENKB_JUDGE_TIMEOUT_S": "5",
        "OPENKB_JUDGE_MAX_TOKENS": "64",
    })
    assert conn.chat_completions_url == "https://judge.example/v1/chat/completions"
    summary = conn.public_summary()
    assert summary["api_key_configured"] is True
    assert "KEY-SENTINEL-NEVER-PRINT" not in json.dumps(summary)

    fallback = provider_client.JudgeConnection.from_env({
        "OPENKB_EVAL_JUDGE_BASE_URL": "http://127.0.0.1:8090/v1",
        "OPENKB_EVAL_JUDGE_MODEL": "alias-model",
        "OPENKB_EVAL_JUDGE_API_KEY": "alias-key",
    })
    assert fallback.model == "alias-model"
    assert fallback.chat_completions_url == "http://127.0.0.1:8090/v1/chat/completions"

    calibration_path = tmp_path / "calibration.json"
    _write(calibration_path, _state("v1"))
    calibration = load_calibration(calibration_path)

    calls: list[Any] = []

    class _FakeHTTPResponse:
        status = 200

        def __init__(self, payload: dict[str, Any]) -> None:
            self._body = json.dumps(payload).encode("utf-8")

        def read(self, *_args: Any) -> bytes:
            return self._body

        def __enter__(self) -> _FakeHTTPResponse:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    def fake_urlopen(request: Any, timeout: float | None = None) -> _FakeHTTPResponse:
        calls.append((request, timeout))
        return _FakeHTTPResponse({
            "id": "resp-1", "model": "judge-model",
            "choices": [{"message": {"content": json.dumps(
                {"score": 0.9, "label": "pass", "reason": "supported"},
            )}}],
            "usage": {"total_tokens": 12},
        })

    monkeypatch.setattr(provider_client.urllib.request, "urlopen", fake_urlopen)
    score = provider_client.OpenAICompatJudgeClient(conn).score(
        calibration, question="问题", answer="回答", reference="依据",
    )
    assert (score.score, score.label) == (0.9, "pass")
    assert score.judge_version == "v1" and score.prompt_version == "p1"
    assert score.model == "judge-model" and score.raw_response_id == "resp-1"
    assert len(calls) == 1
    request, timeout = calls[0]
    assert request.full_url == "https://judge.example/v1/chat/completions"
    assert request.headers.get("Authorization") == "Bearer KEY-SENTINEL-NEVER-PRINT"
    assert timeout == 5.0

    unknown = calibration_from_dict(_state("v9", "p9"))
    calls.clear()
    with pytest.raises(provider_client.JudgeProviderError) as exc:
        provider_client.OpenAICompatJudgeClient(conn).score(unknown, question="q", answer="a")
    assert exc.value.code == "JUDGE_PROMPT_VERSION_UNKNOWN"
    assert calls == []  # rejected before any network request


# ---------------------------------------------------------------------------
# formal_assembly: real consumer -> judge_consumer no longer falsely missing
# ---------------------------------------------------------------------------


def test_formal_capabilities_detect_migrated_consumer_and_keep_other_gaps(tmp_path: Path) -> None:
    calibration = tmp_path / "calibration.json"
    _write(calibration, _state("v1"))

    # No configured endpoint: the module alone is not a running service.
    without_url = _inspect(calibration, judge_consumer_url=None)
    assert "judge_consumer" in without_url["missing"]
    assert _by_name(without_url)["judge_consumer"]["available"] is False
    assert "未配置" in _by_name(without_url)["judge_consumer"]["reason"]

    with _running_consumer(calibration) as url:
        report = _inspect(calibration, judge_consumer_url=url)
        cap = _by_name(report)["judge_consumer"]
        assert cap["available"] is True, cap
        assert cap["observed_version"] == "v1" and cap["expected_version"] == "v1"
        assert cap["observed_prompt_version"] == "p1" and cap["expected_prompt_version"] == "p1"
        assert cap["consumer_status"] == "ok" and cap["url"] == url
        assert "judge_consumer" not in report["missing"]
        # Other capabilities are still inspected independently and remain honest.
        assert report["ready"] is False
        assert {"agent_config", "probe", "dataset", "metric", "llm", "live_runner"} <= set(report["missing"])
        assert _by_name(report)["server_identity"]["available"] is True
        assert _by_name(report)["judge_calibration_state"]["available"] is True
        assert "password" not in json.dumps(report).lower()

        # The same consumer process follows v1 -> v2 on disk without restart.
        _write(calibration, _state("v2"))
        upgraded = _inspect(calibration, judge_consumer_url=url)
        upgraded_cap = _by_name(upgraded)["judge_consumer"]
        assert upgraded_cap["available"] is True
        assert upgraded_cap["observed_version"] == "v2" and upgraded_cap["expected_version"] == "v2"
        assert upgraded_cap["observed_prompt_version"] == "p2"
        assert "judge_consumer" not in upgraded["missing"]

        # Unknown prompt version is refused by the consumer -> capability drops,
        # while the calibration target itself still parses as a state structure.
        _write(calibration, _state("v1", "p9"))
        unknown = _inspect(calibration, judge_consumer_url=url)
        unknown_cap = _by_name(unknown)["judge_consumer"]
        assert unknown_cap["available"] is False
        assert unknown_cap["consumer_status"] == "error"
        assert "状态非 ok" in unknown_cap["reason"] and "JUDGE_PROMPT_VERSION_UNKNOWN" in unknown_cap["reason"]
        assert "judge_consumer" in unknown["missing"]
        assert _by_name(unknown)["judge_calibration_state"]["available"] is True

        _write(calibration, _state("v1"))
        assert _by_name(_inspect(calibration, judge_consumer_url=url))["judge_consumer"]["available"] is True

    # Endpoint configured but service stopped: still honestly missing.
    stopped = _inspect(calibration, judge_consumer_url=url)
    stopped_cap = _by_name(stopped)["judge_consumer"]
    assert stopped_cap["available"] is False
    assert "消费端不可达" in stopped_cap["reason"]
    assert "judge_consumer" in stopped["missing"]


def test_formal_capabilities_reject_mismatched_consumer_revision(tmp_path: Path) -> None:
    target = tmp_path / "target-calibration.json"
    consumer_cal = tmp_path / "consumer-calibration.json"
    _write(target, _state("v1"))
    _write(consumer_cal, _state("v1"))

    with _running_consumer(consumer_cal) as url:
        initial = _by_name(_inspect(target, judge_consumer_url=url))["judge_consumer"]
        assert initial["available"] is True

        # Another judge version on the consumer side must not be reported ready.
        _write(consumer_cal, _state("v2"))
        drift = _inspect(target, judge_consumer_url=url)
        drift_cap = _by_name(drift)["judge_consumer"]
        assert drift_cap["available"] is False
        assert drift_cap["observed_version"] == "v2" and drift_cap["expected_version"] == "v1"
        assert "judge_version" in drift_cap["reason"]
        assert "judge_consumer" in drift["missing"]

        # Same judge version but another prompt version is also a mismatch.
        _write(consumer_cal, _state("v1", "p2"))
        prompt_drift = _by_name(_inspect(target, judge_consumer_url=url))["judge_consumer"]
        assert prompt_drift["available"] is False
        assert prompt_drift["observed_prompt_version"] == "p2"
        assert prompt_drift["expected_prompt_version"] == "p1"
        assert "prompt_version" in prompt_drift["reason"]

        # An unknown prompt version fails closed at the consumer, not "available".
        _write(consumer_cal, _state("v1", "p9"))
        unknown = _by_name(_inspect(target, judge_consumer_url=url))["judge_consumer"]
        assert unknown["available"] is False
        assert unknown["consumer_status"] == "error"
        assert "JUDGE_PROMPT_VERSION_UNKNOWN" in unknown["reason"]

        _write(consumer_cal, _state("v1"))
        restored = _by_name(_inspect(target, judge_consumer_url=url))["judge_consumer"]
        assert restored["available"] is True
