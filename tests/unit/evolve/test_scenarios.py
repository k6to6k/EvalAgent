"""场景白名单（``app.SCENARIOS``）与 ``/api/scenarios``、``/api/run?scenario=`` 契约测试。

这些用例锁死三件事，防止「前端零写死」改造回退：

1. 白名单里的每个场景都必须真的能跑通，且**真实终态**与 ``expected_terminal_state``
   一致 —— 期望值是人工核对后写进注册表的，若 fixture 漂移必须让测试失败。
2. ``/api/scenarios`` 只对外暴露 ``id / label / expected_terminal_state / is_default``，
   **绝不泄露服务器文件路径**。
3. 非法场景一律 400 + ``SCENARIO_NOT_ALLOWED``，不允许把用户输入拼进文件路径。
"""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytest.importorskip("flask", reason="预览服务需要 Flask；未安装则跳过场景契约测试")

#: 场景 id -> 期望终态。与 ``app.SCENARIOS`` 对照，两侧任一漂移测试即失败。
EXPECTED_TERMINAL_STATES: dict[str, str] = {
    "normal": "COMPLETED",
    "insufficient": "INSUFFICIENT_EVIDENCE",
    "plan_failed": "INSUFFICIENT_EVIDENCE",
    "same_domain": "COMPLETED",
}


def _load_app(project_root: Path) -> ModuleType:
    path = project_root / "app.py"
    spec = importlib.util.spec_from_file_location("preview_app_scenarios", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def preview(project_root: Path) -> ModuleType:
    module = _load_app(project_root)
    module.app.config.update(TESTING=True)
    return module


@pytest.fixture(scope="module")
def client(preview: ModuleType) -> Iterator[Any]:
    with preview.app.test_client() as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# 注册表本身
# ---------------------------------------------------------------------------


def test_registry_covers_all_expected_scenarios(preview: ModuleType) -> None:
    assert set(preview.SCENARIOS) == set(EXPECTED_TERMINAL_STATES)


def test_registry_expected_states_match_contract(preview: ModuleType) -> None:
    for scenario_id, expected in EXPECTED_TERMINAL_STATES.items():
        assert preview.SCENARIOS[scenario_id]["expected_terminal_state"] == expected


def test_registry_has_exactly_one_default(preview: ModuleType) -> None:
    defaults = [sid for sid, entry in preview.SCENARIOS.items() if entry["is_default"]]
    assert defaults == [preview.DEFAULT_SCENARIO_ID]
    assert preview.DEFAULT_SCENARIO_ID in preview.SCENARIOS


def test_registry_paths_exist_and_are_under_project_root(
    preview: ModuleType, project_root: Path
) -> None:
    root = project_root.resolve()
    for scenario_id, entry in preview.SCENARIOS.items():
        path = Path(entry["path"])
        assert path.is_absolute(), f"{scenario_id} 的 scenario_path 必须是绝对路径"
        assert path.is_file(), f"{scenario_id} 的 scenario_path 不存在：{path}"
        assert root in path.resolve().parents, f"{scenario_id} 的场景文件跑到项目外了：{path}"
        rules_path = entry["rules_path"]
        if rules_path is not None:
            assert Path(rules_path).is_file(), f"{scenario_id} 的 rules_path 不存在：{rules_path}"


def test_live_alias_resolves_to_default_scenario(preview: ModuleType) -> None:
    resolved = preview._resolve_scenario("live")
    assert resolved is not None
    assert resolved[0] == preview.DEFAULT_SCENARIO_ID


def test_unknown_scenario_id_is_not_resolvable(preview: ModuleType) -> None:
    assert preview._resolve_scenario("does-not-exist") is None
    # 目录穿越 / 绝对路径一类的输入同样必须被拒绝
    assert preview._resolve_scenario("../app") is None
    assert preview._resolve_scenario("C:/Windows/win.ini") is None


# ---------------------------------------------------------------------------
# /api/scenarios
# ---------------------------------------------------------------------------


def test_api_scenarios_exposes_registry_without_paths(client: Any) -> None:
    response = client.get("/api/scenarios")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ok"] is True

    items = payload["scenarios"]
    assert [item["id"] for item in items] == list(EXPECTED_TERMINAL_STATES)

    allowed_keys = {"id", "label", "expected_terminal_state", "is_default"}
    for item in items:
        assert set(item) == allowed_keys
        assert item["expected_terminal_state"] == EXPECTED_TERMINAL_STATES[item["id"]]

    assert sum(1 for item in items if item["is_default"]) == 1

    # 不泄露服务器路径：任何形如 ../ 或盘符的字符串都不应出现
    raw = response.get_data(as_text=True)
    for leaked in ("fixtures/", "fixtures\\", "scenario_", ".yaml", ":/"):
        assert leaked not in raw


# ---------------------------------------------------------------------------
# /api/run?scenario=
# ---------------------------------------------------------------------------


def test_api_run_default_scenario_is_normal(client: Any) -> None:
    payload = client.get("/api/run").get_json()
    assert payload["ok"] is True
    assert payload["result"]["scenario_id"] == "normal"
    assert payload["result"]["expected_terminal_state"] == "COMPLETED"


@pytest.mark.parametrize(("scenario_id", "expected"), sorted(EXPECTED_TERMINAL_STATES.items()))
def test_api_run_terminal_state_matches_expected(
    client: Any, scenario_id: str, expected: str
) -> None:
    response = client.get("/api/run", query_string={"scenario": scenario_id})
    assert response.status_code == 200
    result = response.get_json()["result"]
    assert result["scenario_id"] == scenario_id
    assert result["expected_terminal_state"] == expected
    assert result["terminal_state"] == expected, (
        f"{scenario_id} 的真实终态 {result['terminal_state']} 与注册表期望 {expected} 不一致"
    )


def test_api_run_rejects_unknown_scenario(client: Any) -> None:
    response = client.get("/api/run", query_string={"scenario": "does-not-exist"})
    assert response.status_code == 400
    payload = response.get_json()
    assert payload["ok"] is False
    assert payload["error_code"] == "SCENARIO_NOT_ALLOWED"
    assert payload["message"]


def test_api_run_rejects_path_traversal(client: Any) -> None:
    response = client.get("/api/run", query_string={"scenario": "../../etc/passwd"})
    assert response.status_code == 400
    assert response.get_json()["error_code"] == "SCENARIO_NOT_ALLOWED"


def test_api_run_live_alias_uses_default_scenario(client: Any) -> None:
    payload = client.get("/api/run", query_string={"scenario": "live"}).get_json()
    assert payload["ok"] is True
    assert payload["result"]["scenario_id"] == "normal"


def test_payload_discloses_mock_boundary_and_new_fields(client: Any) -> None:
    """新增字段必须真实存在，页面据此渲染；缺一个就等于页面又得写死。"""
    result = client.get("/api/run", query_string={"scenario": "normal"}).get_json()["result"]

    assert result["is_mock"] is True
    boundary = result["mock_boundary"]
    for key in ("probe", "metric", "llm", "dataset", "persistence"):
        assert boundary[key] is True
    assert boundary["note"]

    for key in ("tokens_in", "tokens_out", "llm_calls", "probe_calls"):
        assert key in result["cost"]
    assert result["cost"]["real_model_calls"] == 0

    # 单轮 Mock 不记录逐次调用：必须是空数组，而不是编造的数据
    assert result["llm_calls"] == []
    assert result["rounds"] == []

    stage = result["stages"][0]
    for key in (
        "phase_status",
        "round",
        "input_ref",
        "output_ref",
        "llm_calls",
        "probe_calls",
        "started_at",
        "ended_at",
    ):
        assert key in stage

    step = result["steps"][0]
    for key in ("duration_ms", "retry_count", "is_mock"):
        assert key in step

    assert result["incident_outcome"]
    assert "attribution_status" in result


# ---------------------------------------------------------------------------
# 代码/规则来源披露（「停在感知」故障的回归防线）
# ---------------------------------------------------------------------------


def test_preview_runs_this_project_package(preview: ModuleType, project_root: Path) -> None:
    """预览服务必须跑**本工程**代码。

    回归背景：机器上装了另一份 ``openkb_eval``（editable 指向别的 checkout）时，
    裸 ``import openkb_eval`` 会静默用那份包 —— 场景来自本工程、规则来自另一份，
    感知阶段因「指标没有适用的已启用规则」直接 ``RULE_CONFIG_ERROR``，页面看起来
    就是「五阶段只停在感知」。
    """
    package_file = Path(preview.PACKAGE_FILE).resolve()
    src = (project_root / "src").resolve()
    assert src in package_file.parents, f"预览服务跑的不是本工程代码：{package_file}"
    assert preview.PACKAGE_FILE.is_absolute()


def test_payload_discloses_package_and_rules_source(client: Any) -> None:
    """``/api/run`` 必须说明本次用的是哪份代码、哪份规则，否则故障只能靠猜。"""
    result = client.get("/api/run", query_string={"scenario": "normal"}).get_json()["result"]

    assert result["package_file"] == "src/openkb_eval/__init__.py"
    assert result["rules_file"] == "config/rules/example_rules.yaml"
    # 感知说明必须存在（成功时是「命中 N 条建单规则…」，未立案时是失败原因）：
    # 前端据此把「为什么没立案」写进运行日志，而不是只显示一个错误码。
    assert "perception_note" in result
    assert isinstance(result["perception_note"], str) and result["perception_note"]


def test_perception_abort_explains_note(
    preview: ModuleType, client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """感知未立案时必须给出**原因**，而不是只留一个 ``RULE_CONFIG_ERROR`` 错误码。

    构造方式与线上故障同形：让「跨域召回」场景配一份只认 ``recall_in_domain`` 的规则
    文件（``same_domain`` 用的那份），指标自然「没有适用的已启用规则」→ 感知终止。
    """
    entry = dict(preview.SCENARIOS["normal"])
    entry["rules_path"] = preview.SCENARIOS["same_domain"]["rules_path"]
    monkeypatch.setitem(preview.SCENARIOS, "normal", entry)

    result = client.get("/api/run", query_string={"scenario": "normal"}).get_json()["result"]

    assert result["terminal_state"] == "ABORTED"
    assert result["incident_outcome"] == "RULE_CONFIG_ERROR"
    assert [s["stage"] for s in result["stages"]] == ["PERCEIVING"]
    reason = result["perception_note"]
    assert isinstance(reason, str) and "没有适用的已启用规则" in reason
    # 出问题时也要说清用的是哪份规则，否则同样无从排查。
    assert result["rules_file"].endswith("rules_same_domain.yaml")
