"""预览服务冒烟测试。

预览服务（``app.py``）只是只读展示层，但它一旦坏掉，人工验收就失去可查看入口。
这里检查两件事：
1. 页面只展示**模拟运行**的结果，且必须带 ``[MOCK-RUN]`` 与 ``mock_boundary``；
2. 运行失败时页面必须显示真实错误，而不是伪装成成功（v3.0 R-7）。
"""

from __future__ import annotations

from contextlib import closing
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


def test_visualize_serves_html_page(client: Any) -> None:
    """``/visualize`` 直接托管工作台页：必须是 200 + ``text/html``。"""
    response = client.get("/visualize")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("Content-Type", "")
    html = response.get_data(as_text=True)
    response.close()
    assert "<!DOCTYPE html>" in html
    assert "[MOCK-RUN]" in html


def test_visualize_page_is_backend_driven(client: Any) -> None:
    """页面本身是空壳：取数只经 ``/api/run`` / ``/api/scenarios``，零写死。

    ``/visualize`` 忽略 ``scenario`` / ``run_id`` 查询参数（渲染全部交给前端），
    因此这里只验证「渲染数据来源」而不验证具体场景文案。
    """
    response = client.get("/visualize?scenario=plan_failed")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    response.close()
    assert "/api/run" in html
    assert "/api/scenarios" in html
    # 前端不得内联场景文件路径（零写死 + 不泄露服务器路径）。
    assert "fixtures/" not in html
    assert ".yaml" not in html


def test_unknown_path_returns_404_page(client: Any) -> None:
    response = client.get("/does-not-exist")
    assert response.status_code == 404
    body = response.get_data(as_text=True)
    assert "404" in body
    # 404 文案必须列出真实存在的入口，避免使用者去猜路由。
    for route in ("/api/scenarios", "/api/run", "/visualize", "/healthz"):
        assert route in body


# ---- 阶段二：共享库缺省锚点须跳过诊断批（DEV 根因「诊断批污染最新 run」） ----


def _seed_shared_db(path: Path, rows: list[tuple[int, str, str, str | None]]) -> None:
    """构造最小 v1.3 共享库：run + run_metric（caliber_json 承载诊断标识）。

    每行 = (run_id, run_code, started_at, diagnostic_id)；diagnostic_id 为 None 表示
    正式批次，非空表示诊断批（写入侧 metric_http 取证写回带 diagnostic_id 的记录）。
    """
    import json
    import sqlite3

    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE run(id INTEGER PRIMARY KEY, run_code TEXT, started_at TEXT);
            CREATE TABLE run_metric(run_id INTEGER, metric_code TEXT, caliber_json TEXT);
            """
        )
        for run_id, run_code, started_at, diagnostic_id in rows:
            conn.execute(
                "INSERT INTO run(id, run_code, started_at) VALUES(?,?,?)",
                (run_id, run_code, started_at),
            )
            scope = {"record_kind": "formal", "diagnostic_id": diagnostic_id}
            caliber = {"diagnostic_id": diagnostic_id, "scopes": [scope]}
            conn.execute(
                "INSERT INTO run_metric(run_id, metric_code, caliber_json) VALUES(?,?,?)",
                (run_id, "recall_multi_hop", json.dumps(caliber)),
            )


def test_run_has_diagnostic_marker_distinguishes_diagnostic_and_formal(
    project_root: Path, tmp_path: Path,
) -> None:
    module = _load_app(project_root)
    db = tmp_path / "shared.sqlite"
    # id=2 为诊断批（diagnostic_id 非空），id=1 为正式批次（无 diagnostic_id）。
    _seed_shared_db(
        db,
        [
            (1, "FORMAL-A", "2026-12-17T00:00:00Z", None),
            (2, "DIAG-B", "2026-12-17T01:00:00Z", "RUN-1-r1"),
        ],
    )
    import sqlite3

    with closing(sqlite3.connect(db)) as conn:
        assert module._run_has_diagnostic_marker(conn, 2) is True
        assert module._run_has_diagnostic_marker(conn, 1) is False


def test_latest_shared_run_code_skips_diagnostic_batch(
    project_root: Path, tmp_path: Path, monkeypatch: Any,
) -> None:
    module = _load_app(project_root)
    db = tmp_path / "shared.sqlite"
    # 最新两条都是诊断批，最新一条正式批次是 FORMAL-A。
    _seed_shared_db(
        db,
        [
            (1, "FORMAL-A", "2026-12-17T00:00:00Z", None),
            (2, "DIAG-B", "2026-12-17T01:00:00Z", "RUN-1-r1"),
            (3, "DIAG-C", "2026-12-17T02:00:00Z", "RUN-1-r2"),
        ],
    )
    monkeypatch.setattr(module, "_SHARED_DB", db)
    assert module._latest_shared_run_code() == "FORMAL-A"


def test_latest_shared_run_code_errors_when_only_diagnostic_batches(
    project_root: Path, tmp_path: Path, monkeypatch: Any,
) -> None:
    module = _load_app(project_root)
    db = tmp_path / "shared.sqlite"
    _seed_shared_db(
        db,
        [(2, "DIAG-B", "2026-12-17T01:00:00Z", "RUN-1-r1")],
    )
    monkeypatch.setattr(module, "_SHARED_DB", db)
    with pytest.raises(RuntimeError, match="只有诊断批"):
        module._latest_shared_run_code()
