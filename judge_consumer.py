"""Local judge calibration consumer service (W1.2), adapted to the A package.

This process is an independent consumer of the judge calibration state.  It
reloads the calibration JSON on every request and exposes the effective version
and policy; it contains no model-provider secret and makes no paid calls during
health/policy reads.  ``POST /v1/judge/score`` performs one real remote
provider call bound to the calibration loaded for that request.

The remote provider client lives in :mod:`openkb_eval.judge.provider_client`;
A's :mod:`openkb_eval.judge.client` is a different API and stays untouched.

Fail-closed behaviour (A integration hardening):
  * a missing, unreadable, syntactically broken or schema-invalid calibration
    file never yields ``status == "ok"`` or a 2xx calibration/policy response;
  * an unsupported ``prompt_version`` is rejected before any provider call
    (``/health`` reports ``status == "error"`` and other reads return 503);
  * errors only expose the exception type / stable code, never file contents,
    environment values or credentials.
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

import uvicorn  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402

from openkb_eval.judge.calibration import (  # noqa: E402
    JudgeCalibration,
    calibration_to_dict,
    load_calibration,
)
from openkb_eval.judge.provider_client import (  # noqa: E402
    DEFAULT_SYSTEM_PROMPTS,
    JudgeConnection,
    JudgeProviderError,
    OpenAICompatJudgeClient,
)


class JudgeCalibrationUnavailable(RuntimeError):
    """The calibration file cannot be served safely; message carries no secrets."""

    def __init__(self, message: str, *, code: str = "JUDGE_CALIBRATION_INVALID") -> None:
        super().__init__(message)
        self.code = code


def _read_usable(calibration_path: Path) -> tuple[JudgeCalibration, dict[str, Any], str]:
    """Read and validate the calibration for one request (no caching)."""
    try:
        raw = calibration_path.read_bytes()
    except OSError as exc:
        raise JudgeCalibrationUnavailable(
            "校准文件不可读", code="JUDGE_CALIBRATION_UNAVAILABLE",
        ) from exc
    try:
        calibration = load_calibration(calibration_path)
    except Exception as exc:
        raise JudgeCalibrationUnavailable(
            f"校准文件无效：{type(exc).__name__}", code="JUDGE_CALIBRATION_INVALID",
        ) from exc
    state = calibration_to_dict(calibration)
    if state["prompt_version"] not in DEFAULT_SYSTEM_PROMPTS:
        # Unknown prompt versions cannot be scored; refuse before any provider call.
        raise JudgeCalibrationUnavailable(
            f"未知裁判提示词版本：{state['prompt_version']}",
            code="JUDGE_PROMPT_VERSION_UNKNOWN",
        )
    return calibration, state, hashlib.sha256(raw).hexdigest()


def _unavailable(exc: JudgeCalibrationUnavailable) -> HTTPException:
    return HTTPException(status_code=503, detail={"code": exc.code, "message": str(exc)})


def create_consumer_app(calibration_path: Path) -> FastAPI:
    calibration_path = Path(calibration_path)
    app = FastAPI(title="OpenKB-Eval Judge Calibration Consumer", version="1.0")

    def read() -> dict:
        _, state, digest = _read_usable(calibration_path)
        return {"state": state, "sha256": digest}

    @app.get("/health")
    def health() -> dict:
        try:
            data = read()
            provider = "not-configured"
            try:
                JudgeConnection.from_env()
                provider = "openai-compatible-configured"
            except Exception:
                pass
            return {"status": "ok", "consumer": "local-calibration-binding",
                    "judge_provider": provider,
                    "sha256": data["sha256"], **data["state"]}
        except JudgeCalibrationUnavailable as exc:
            return {"status": "error", "consumer": "local-calibration-binding",
                    "error": type(exc).__name__, "code": exc.code}
        except Exception as exc:  # pragma: no cover - defensive, no detail leak
            return {"status": "error", "consumer": "local-calibration-binding",
                    "error": type(exc).__name__}

    @app.get("/v1/judge/calibration")
    def calibration() -> dict:
        try:
            data = read()
        except JudgeCalibrationUnavailable as exc:
            raise _unavailable(exc) from exc
        return {"status": "ok", "consumer": "local-calibration-binding", **data}

    @app.post("/v1/judge/policy")
    def policy(body: dict) -> dict:
        """Evaluate a caller-supplied IAA/kappa observation against loaded calibration."""
        try:
            data = read()
        except JudgeCalibrationUnavailable as exc:
            raise _unavailable(exc) from exc
        state = data["state"]
        observed = body.get("iaa_kappa")
        kappa = state.get("iaa_kappa")
        try:
            within = (
                observed is not None and kappa is not None
                and abs(float(observed) - float(kappa)) <= 0.05
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "JUDGE_POLICY_INPUT_INVALID", "message": "iaa_kappa 必须是数值"},
            ) from exc
        return {"status": "ok", "judge_version": state["judge_version"],
                "prompt_version": state["prompt_version"], "canary_band": state["canary_band"],
                "sha256": data["sha256"], "within_calibration": within}

    @app.post("/v1/judge/score")
    def score(body: dict) -> dict:
        """Real remote judge call bound to the calibration loaded for this request."""
        try:
            calibration_state, _, digest = _read_usable(calibration_path)
        except JudgeCalibrationUnavailable as exc:
            raise _unavailable(exc) from exc
        try:
            client = OpenAICompatJudgeClient.from_env()
            result = client.score(
                calibration_state,
                question=str(body.get("question", "")),
                answer=str(body.get("answer", "")),
                reference=str(body.get("reference", "")),
                rubric=str(body.get("rubric", "")),
            )
            return {"status": "ok", "consumer": "openai-compatible-judge",
                    "calibration_sha256": digest, **result.to_dict()}
        except JudgeProviderError as exc:
            raise HTTPException(
                status_code=exc.status or 503,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Judge calibration consumer")
    parser.add_argument("--calibration", required=True, type=Path)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8123)
    args = parser.parse_args()
    if not args.calibration.is_file():
        raise SystemExit("calibration file not found")
    try:
        _read_usable(args.calibration)  # fail fast before listening
    except JudgeCalibrationUnavailable as exc:
        raise SystemExit(f"calibration rejected: {exc.code}") from exc
    uvicorn.run(create_consumer_app(args.calibration), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
