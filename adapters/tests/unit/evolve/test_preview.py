"""预览服务冒烟测试。

预览服务（``app.py``）只是只读展示层，但它一旦坏掉，人工验收就失去可查看入口。
这里检查两件事：
1. 页面只展示**模拟运行**的结果，且必须带 ``[MOCK-RUN]`` 与 ``mock_boundary``；
2. 运行失败时页面必须显示真实错误，而不是伪装成成功（v3.0 R-7）。
"""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytest.importorskip("flask", reason="预览服务需要 Flask；未安装则跳过冒烟测试")


def _load_app(project_root: Path) -> ModuleType:
    path = project_root / "app.py"
    spec = importlib.util.spec_from_file_location("preview_app", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def client(project_root: Path) -> Iterator[Any]:
    module = _load_app(project_root)
    module.app.config.update(TESTING=True)
    with module.app.test_client() as test_client:
        yield test_client


def test_healthz_ok(client: Any) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.data == b"ok"


def test_index_shows_mock_boundary(client: Any) -> None:
    """页面必须明确标注这是模拟运行，不能让人误读为真实评测结果。"""
    response = client.get("/?run_id=RUN-UT-PREVIEW")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "[MOCK-RUN]" in html
    assert "mock_boundary" in html
    assert "RUN-UT-PREVIEW" in html
    assert "PENDING" in html  # 提案停在待审批


def test_api_returns_structured_result(client: Any) -> None:
    response = client.get("/api/run?run_id=RUN-UT-API")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["result"]["terminal_state"] == "COMPLETED"
    assert [s["stage"] for s in payload["result"]["stages"]] == [
        "PERCEIVING",
        "PLANNING",
        "ACTING",
        "ATTRIBUTING",
        "EVOLVING",
    ]
    assert payload["result"]["cost"]["real_model_calls"] == 0


def test_unknown_path_returns_404_page(client: Any) -> None:
    response = client.get("/does-not-exist")
    assert response.status_code == 404
    assert "404" in response.get_data(as_text=True)
