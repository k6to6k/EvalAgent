import json
import secrets
from typing import Any

import httpx
import pytest

from openkb_s4.db import make_sessions
from openkb_s4.main import create_app


@pytest.mark.parametrize("url", ["sqlite+aiosqlite:///:memory:", "mysql+asyncmy://localhost/s4"])
def test_runtime_rejects_non_postgresql_database(url: str) -> None:
    with pytest.raises(ValueError, match="postgresql\\+asyncpg"):
        make_sessions(url)


async def test_standalone_preview_recovers_a_draft_from_postgresql(api: Any) -> None:
    platform, _ = api
    preview = create_app(platform.state.settings, enable_preview_drafts=True)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=preview), base_url="http://testserver",
        ) as client:
            route = "/api/s4-preview/draft"
            headers = {"Content-Type": "text/plain", "Origin": "null"}
            token = secrets.token_hex(32)
            request = {"key": token, "task": "QA-D1-DEMO-0001"}
            saved = await client.post(
                route, headers=headers, content=json.dumps({**request, "operation": "save", "text": "合成回答"}),
            )
            assert saved.status_code == 200, saved.text
            assert saved.headers["Access-Control-Allow-Origin"] == "null"
            reopened = await client.post(route, headers=headers, content=json.dumps({**request, "operation": "load"}))
            assert reopened.status_code == 200, reopened.text
            assert reopened.json() == saved.json()
    finally:
        await preview.state.engine.dispose()
