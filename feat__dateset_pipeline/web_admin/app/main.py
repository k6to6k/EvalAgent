"""FastAPI 应用入口：组装中间件、异常处理器与路由。"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.db.session import dispose_engine, init_engine
from app.errors import install_exception_handlers
from app.middleware.context import ContextMiddleware
from app.routers import corpora, datasets, platform


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_engine()
    # 开发/测试期按 ORM 元数据建表；正式走 Alembic 迁移
    from app.services import datasets as _svc

    await _svc.init_db()
    yield
    await dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in settings.cors_origins.split(",")],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(ContextMiddleware)
    install_exception_handlers(app)

    app.include_router(platform.router, prefix=settings.api_prefix)
    app.include_router(datasets.router, prefix=settings.api_prefix)
    app.include_router(corpora.router, prefix=settings.api_prefix)

    static_dir = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/", include_in_schema=False)
    async def console() -> FileResponse:
        return FileResponse(static_dir / "index.html")

    @app.get("/healthz")
    async def healthz():
        return {"code": 0, "message": "ok", "data": {"status": "up"}, "request_id": ""}

    return app


app = create_app()
