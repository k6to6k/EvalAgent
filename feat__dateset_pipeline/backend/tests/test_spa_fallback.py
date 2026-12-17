"""SPA 兜底不得吞掉未知 /api 路径：必须返回 JSON 404 而不是 200 + HTML。

回归背景：静态服务注册了 `GET /{full_path:path}` 并把未匹配路径一律回落到
index.html。调用方用错前缀（如把 v2 接口写成 v1）时会拿到 200 HTML，看起来
像成功，掩盖了版本/路径错误。
"""
from pathlib import Path

import httpx
import pytest

from openkb_s4.config import Settings
from openkb_s4.main import create_app


@pytest.fixture()
def spa_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>S4</title>", encoding="utf-8")
    (dist / "assets" / "index.js").write_text("console.log(1)", encoding="utf-8")
    monkeypatch.setenv("S4_STATIC_DIR", str(dist))
    return create_app(Settings(database_url="postgresql+asyncpg://127.0.0.1:1/unused", data_dir=tmp_path))


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


async def test_unknown_api_get_returns_json_404(spa_app) -> None:
    async with _client(spa_app) as client:
        for path in ("/api/s4/v1/this-does-not-exist",
                     "/api/s4/v2/this-does-not-exist",
                     "/api/s4/v1/quality-actions",
                     "/api/whatever"):
            response = await client.get(path)
            assert response.status_code == 404, path
            assert response.headers["content-type"].startswith("application/json"), path
            body = response.json()
            assert body["error_code"] == "API_NOT_FOUND", path
            assert body["request_id"], path
    await spa_app.state.engine.dispose()


async def test_unknown_api_non_get_returns_json_404(spa_app) -> None:
    async with _client(spa_app) as client:
        for method in ("post", "put", "patch", "delete"):
            response = await getattr(client, method)("/api/s4/v2/not-here")
            assert response.status_code == 404, method
            assert response.json()["error_code"] == "API_NOT_FOUND", method
    await spa_app.state.engine.dispose()


async def test_real_api_routes_still_win(spa_app) -> None:
    async with _client(spa_app) as client:
        live = await client.get("/api/s4/v1/health/live")
        assert live.status_code == 200
        assert live.json()["status"] == "alive"
        # 未登录访问真实接口仍是 401，而不是被兜底成 404 或 HTML
        unauthorized = await client.get("/api/s4/v1/users")
        assert unauthorized.status_code == 401
        assert unauthorized.json()["error_code"] == "UNAUTHENTICATED"
    await spa_app.state.engine.dispose()


async def test_spa_and_assets_still_served(spa_app) -> None:
    async with _client(spa_app) as client:
        page = await client.get("/v13/batches")
        assert page.status_code == 200
        assert page.headers["content-type"].startswith("text/html")
        assert "S4" in page.text

        asset = await client.get("/assets/index.js")
        assert asset.status_code == 200
        assert "javascript" in asset.headers["content-type"]

        missing_asset = await client.get("/assets/missing.js")
        assert missing_asset.status_code == 404
        assert missing_asset.headers["content-type"].startswith("application/json")
    await spa_app.state.engine.dispose()
