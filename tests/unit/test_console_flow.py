from __future__ import annotations

from fastapi.testclient import TestClient

from openkb_eval.service import app


def test_flow_page_route_and_view_are_registered() -> None:
    with TestClient(app) as client:
        response = client.get("/flow")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    html = response.text
    assert 'data-view="flow"' in html
    assert "async flow(){" in html
    assert 'href="/flow"' in html
    assert "probe_adapter.py" in html


def test_console_fallback_route_supports_flow_path() -> None:
    from pathlib import Path

    html = (Path(__file__).resolve().parents[2] / "web" / "console.html").read_text(
        encoding="utf-8",
    )
    assert 'location.pathname.replace(/\\/+$/, "") === "/flow" ? "flow" : "overview"' in html
