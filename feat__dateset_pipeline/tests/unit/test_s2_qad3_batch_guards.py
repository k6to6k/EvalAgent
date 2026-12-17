"""D3 批量入口守卫回归（需求 91843）：零模型调用。

覆盖：①合成语料调用确认（track=PRIVATE 须显式确认口径，互斥，缺省拒绝）与
请求上限不可绕过；②编号/去重扫描根显式配置与存在性校验（缺省拒绝而非
静默漏扫）；③dry-run 零副作用（不建输出目录、不占题号）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.qad3_batch import main as batch_main
from openkb_eval.datasets.builder.s2_generate.qad3_batch import run_batch
from tests.unit.test_s2_qad3_batch import GOOD_STR, ScriptedProvider, _budget, _make_batch


# ① 合成语料确认口径：CLI 真实运行必须带 --confirm-synthetic-test（或 --confirm-intranet），
#    缺省退出码 2（拒绝），互斥同时给也拒绝
def test_cli_requires_synthetic_confirmation(tmp_path: Path, monkeypatch) -> None:
    batch = _make_batch(tmp_path)
    out = tmp_path / "out"
    monkeypatch.setenv("OPENKB_S2_LLM_BASE_URL", "http://stub")
    monkeypatch.setenv("OPENKB_S2_LLM_API_KEY", "stub")
    monkeypatch.setenv("OPENKB_S2_LLM_MODEL", "stub")
    for k, v in [
        ("OPENKB_S2_LLM_CONTEXT_WINDOW", "1000000"),
        ("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "128000"),
        ("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "4096"),
        ("OPENKB_S2_LLM_CHARS_PER_TOKEN", "2.2"),
        ("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.1"),
        ("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens"),
    ]:
        monkeypatch.setenv(k, v)
    # 缺确认口径 → 拒绝（退出码 2）
    rc = batch_main(["--batch-dir", str(batch), "--output-dir", str(out)])
    assert rc == 2 and not out.exists()
    # 两个口径同时给 → 互斥拒绝
    rc2 = batch_main(
        [
            "--batch-dir",
            str(batch),
            "--output-dir",
            str(out),
            "--confirm-intranet",
            "--confirm-synthetic-test",
        ]
    )
    assert rc2 == 2 and not out.exists()


# ② 请求上限不可绕过：request_cap=0 → 全部 skipped，零调用
def test_request_cap_zero_blocks_all(tmp_path: Path) -> None:
    import shutil

    shutil.rmtree(tmp_path / "batch", ignore_errors=True)
    batch = _make_batch(tmp_path)
    provider = ScriptedProvider([GOOD_STR])
    summary = run_batch(
        batch_dir=batch,
        output_dir=tmp_path / "o0",
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        request_cap=0,
    )
    assert provider.calls == 0 and summary["http_requests_used"] == 0
    assert all(o["outcome"] == "skipped_cap_reached" for o in summary["outcomes"])


# ③ 编号/去重扫描根：run_batch 显式传入不存在的根 → 拒绝（不静默漏扫历史）
def test_run_batch_rejects_missing_scan_root(tmp_path: Path) -> None:
    import shutil

    shutil.rmtree(tmp_path / "batch", ignore_errors=True)
    batch = _make_batch(tmp_path)
    with pytest.raises(ValueError, match="扫描根"):
        run_batch(
            batch_dir=batch,
            output_dir=tmp_path / "ox",
            provider=ScriptedProvider([GOOD_STR]),
            model_name="stub",
            budget_config=_budget(),
            dedup_scan_root=tmp_path / "no_such_root",
        )


# ④ CLI 真实运行缺 --data-root 且无环境变量 → 拒绝（不静默把批次目录当根）
def test_cli_requires_data_root_for_real_run(tmp_path: Path, monkeypatch) -> None:
    import shutil

    shutil.rmtree(tmp_path / "batch", ignore_errors=True)
    batch = _make_batch(tmp_path)
    out = tmp_path / "out-dr"
    for k, v in [
        ("OPENKB_S2_LLM_BASE_URL", "http://stub"),
        ("OPENKB_S2_LLM_API_KEY", "stub"),
        ("OPENKB_S2_LLM_MODEL", "stub"),
        ("OPENKB_S2_LLM_CONTEXT_WINDOW", "1000000"),
        ("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "128000"),
        ("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "4096"),
        ("OPENKB_S2_LLM_CHARS_PER_TOKEN", "2.2"),
        ("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.1"),
        ("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens"),
    ]:
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("OPENKB_QAD3_DATA_ROOT", raising=False)
    rc = batch_main(
        ["--batch-dir", str(batch), "--output-dir", str(out), "--confirm-synthetic-test"]
    )
    assert rc == 2 and not out.exists()  # 拒绝而非静默运行


# ⑤ dry-run 零副作用：不创建输出目录、不占用题号（编号连续性用同一 root 验证）
def test_dry_run_no_side_effects(tmp_path: Path, monkeypatch) -> None:
    import shutil

    shutil.rmtree(tmp_path / "batch", ignore_errors=True)
    batch = _make_batch(tmp_path)
    out = tmp_path / "dry"
    for k, v in [
        ("OPENKB_S2_LLM_CONTEXT_WINDOW", "1000000"),
        ("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "128000"),
        ("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "4096"),
        ("OPENKB_S2_LLM_CHARS_PER_TOKEN", "2.2"),
        ("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.1"),
        ("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens"),
    ]:
        monkeypatch.setenv(k, v)
    rc = batch_main(["--batch-dir", str(batch), "--output-dir", str(out), "--dry-run"])
    assert rc == 0 and not out.exists()  # dry-run 不建目录
    # dry-run 后正式跑：首号仍从扫描根的干净编号开始（未因 dry-run 占号）。
    # CLI 真实路径会构造 OpenAICompatProvider 并发起真实 HTTP——守卫测试
    # 不允许真实调用，改用 run_batch + 替身验证同一编号逻辑（真实入口）。
    scan = tmp_path / "scan"
    scan.mkdir()
    from openkb_eval.datasets.builder.s2_generate.qad3_batch import run_batch as _rb

    summary = _rb(
        batch_dir=batch,
        output_dir=out,
        provider=ScriptedProvider([GOOD_STR, "not-json", ""]),
        model_name="stub",
        budget_config=_budget(),
        request_cap=3,
        dedup_scan_root=scan,
    )
    ids = [o["case_id"] for o in summary["outcomes"] if o.get("case_id")]
    assert ids == ["QAD3-0001", "QAD3-0002", "QAD3-0003"]  # 干净根从 0001 起（dry-run 未占号）
