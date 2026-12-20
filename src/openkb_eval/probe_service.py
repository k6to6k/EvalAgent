"""统一探针协议 HTTP 服务：FastAPI + pydantic v2 + 自动 OpenAPI 3。

服务属于当前测评产品，不是旧参考知识库 SUT。它把配置好的第三方适配器
（通常是 HTTPJSONAdapter）统一暴露为 ``/probe/v1/*`` 协议，供评测引擎或
EvalAgent 通过 HTTP/JSON 调用。底层仍由 Adapter → ProbeLayer → 目标系统 API。

启动：
    python -m openkb_eval.probe_service --config adapters/fg-whitebox/adapter.yaml --port 8110
"""

from __future__ import annotations

import argparse
import os
import secrets
from pathlib import Path
from typing import Any

import yaml
from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from openkb_eval.adapters.generic_http import HTTPJSONAdapter
from openkb_eval.core.errors import AuthFailed, PolicyRejected, ProbeError

PROBE_VERSION = "1.0.0"


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=8192)
    timeout_ms: int = Field(default=30_000, ge=1)
    trace: bool = False
    filters: dict[str, Any] | None = None


class RetrieveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=8192)
    k: int = Field(default=10, ge=1, le=100)
    filters: dict[str, Any] | None = None
    timeout_ms: int = Field(default=10_000, ge=1)
    retriever: str | None = None


class AuditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scopes: list[str] = Field(min_length=1)
    since: str | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=100, ge=1, le=5000)
    target: dict[str, Any] | None = None


class InjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    docs: list[dict[str, Any]]
    label: str = Field(min_length=1)
    auth_token: str | None = None


class RollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cleanup_token: str = Field(min_length=1)


class ProbeEnvelope(BaseModel):
    """统一探针信封；OpenAPI 会生成其完整 schema。"""

    model_config = ConfigDict(extra="allow")
    ok: bool
    probe_version: str
    data: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


def _envelope_ok(data: Any, probe_version: str = PROBE_VERSION) -> ProbeEnvelope:
    return ProbeEnvelope(ok=True, data=dict(data), probe_version=probe_version)


def _error_content(error: ProbeError) -> dict[str, Any]:
    return {
        "ok": False,
        "error": error.to_dict()["error"],
        "probe_version": PROBE_VERSION,
    }


def create_app(
    *, adapter: Any | None = None, config_path: str | Path | None = None,
    service_token: str | None = None, inject_token: str | None = None,
) -> FastAPI:
    """创建探针协议服务；测试可注入 adapter。"""
    if adapter is None:
        if config_path is None:
            raise ValueError("需要 config_path 或 adapter")
        path = Path(config_path)
        if not path.is_absolute():
            path = Path(__file__).resolve().parents[2] / path
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(config, dict):
            raise ValueError("探针服务配置必须是 YAML 对象")
        adapter = HTTPJSONAdapter(config)
    layer = getattr(adapter, "probe_layer", adapter)

    app = FastAPI(
        title="OpenKB-Eval Probe Protocol",
        version=PROBE_VERSION,
        description="OpenKB-Eval 统一探针协议（FastAPI + pydantic v2）",
    )
    app.state.adapter = adapter
    app.state.probe_layer = layer

    def _auth(authorization: str | None = Header(default=None)) -> None:
        if not service_token:
            return
        expected = f"Bearer {service_token}"
        if not authorization or not secrets.compare_digest(authorization, expected):
            raise AuthFailed("服务访问令牌无效", probe_name="capability")

    @app.exception_handler(ProbeError)
    async def probe_error_handler(_request: Request, exc: ProbeError) -> JSONResponse:
        return JSONResponse(status_code=200, content=_error_content(exc))

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        _request: Request, exc: RequestValidationError,
    ) -> JSONResponse:
        errors = [
            {"loc": ".".join(str(part) for part in item.get("loc", ())),
             "msg": str(item.get("msg") or "invalid"), "type": str(item.get("type") or "")}
            for item in exc.errors()
        ]
        error = {
            "code": 1002, "symbol": "INVALID_ARGUMENT", "message": "请求字段不符合探针协议",
            "retryable": False, "kind": "request_validation", "detail": {"errors": errors},
        }
        return JSONResponse(
            status_code=200,
            content={"ok": False, "error": error, "probe_version": PROBE_VERSION},
        )

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "service": "openkb-eval-probe", "probe_version": PROBE_VERSION}

    @app.get("/probe/v1/capability", response_model=ProbeEnvelope,
             dependencies=[Depends(_auth)])
    def capability() -> ProbeEnvelope:
        manifest = layer.manifest()
        return _envelope_ok(manifest.to_dict(), getattr(manifest, "probe_version", PROBE_VERSION))

    @app.post("/probe/v1/query", response_model=ProbeEnvelope,
              dependencies=[Depends(_auth)])
    def query(body: QueryRequest) -> ProbeEnvelope:
        result = layer.query(body.question, timeout_ms=body.timeout_ms,
                             trace=body.trace, filters=body.filters)
        return _envelope_ok(result.to_dict(), getattr(result, "probe_version", PROBE_VERSION))

    @app.post("/probe/v1/retrieve", response_model=ProbeEnvelope,
              dependencies=[Depends(_auth)])
    def retrieve(body: RetrieveRequest) -> ProbeEnvelope:
        result = layer.retrieve(body.query, k=body.k, filters=body.filters,
                                timeout_ms=body.timeout_ms,
                                retriever=body.retriever)
        return _envelope_ok(result.to_dict(), getattr(result, "probe_version", PROBE_VERSION))

    @app.post("/probe/v1/audit", response_model=ProbeEnvelope,
              dependencies=[Depends(_auth)])
    def audit(body: AuditRequest) -> ProbeEnvelope:
        result = layer.audit(body.scopes, since=body.since, page=body.page,
                             page_size=body.page_size, target=body.target)
        return _envelope_ok(result.to_dict(), getattr(result, "probe_version", PROBE_VERSION))

    @app.post("/probe/v1/inject", response_model=ProbeEnvelope,
              dependencies=[Depends(_auth)])
    def inject(
        body: InjectRequest,
        x_inject_env: str | None = Header(default=None, alias="X-Inject-Env"),
    ) -> ProbeEnvelope:
        if x_inject_env != "test":
            raise PolicyRejected("inject 需要 X-Inject-Env: test", probe_name="inject")
        token = body.auth_token or inject_token or getattr(adapter, "inject_token", "")
        if inject_token and token != inject_token:
            raise AuthFailed("inject 专用令牌无效", probe_name="inject")
        result = layer.inject(body.docs, body.label, auth_token=token or None)
        return _envelope_ok(result.to_dict(), getattr(result, "probe_version", PROBE_VERSION))

    @app.post("/probe/v1/inject/rollback", response_model=ProbeEnvelope,
              dependencies=[Depends(_auth)])
    @app.post("/probe/v1/inject:rollback", response_model=ProbeEnvelope,
              dependencies=[Depends(_auth)], include_in_schema=False)
    def rollback(body: RollbackRequest) -> ProbeEnvelope:
        result = layer.rollback(body.cleanup_token)
        return _envelope_ok(result.to_dict(), getattr(result, "probe_version", PROBE_VERSION))

    return app


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    parser = argparse.ArgumentParser(description="OpenKB-Eval 统一探针协议服务")
    parser.add_argument("--config", default=os.environ.get("OPENKB_EVAL_PROBE_SERVICE_CONFIG", ""),
                        help="适配器 YAML 配置，例如 adapters/fg-whitebox/adapter.yaml")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8110)
    parser.add_argument("--token", default=os.environ.get("OPENKB_EVAL_PROBE_SERVICE_TOKEN", ""))
    args = parser.parse_args(argv)
    if not args.config:
        parser.error("需要 --config 或 OPENKB_EVAL_PROBE_SERVICE_CONFIG")
    app = create_app(config_path=args.config, service_token=args.token or None)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "AuditRequest", "InjectRequest", "ProbeEnvelope", "QueryRequest",
    "RetrieveRequest", "RollbackRequest", "create_app", "main",
]
