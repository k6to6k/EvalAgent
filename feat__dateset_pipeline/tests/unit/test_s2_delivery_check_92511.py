"""统一交付检查器回归（需求 92511）：零模型调用；通过/报错路径与 D3 替身端到端守卫。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.delivery_check import (
    check_delivery,
)
from openkb_eval.datasets.builder.s2_generate.delivery_check import (
    main as check_main,
)

REPO = Path(__file__).resolve().parents[2]


def _make_run(tmp: Path, dataset: str, *, tamper: str | None = None) -> Path:
    """构造最小合法运行目录（D4 形态，跨题型共用 summary/candidates 结构）。"""
    d = tmp / "run"
    d.mkdir()
    cid = f"QA{dataset[-2:]}-0001"
    recs = [
        {
            "case": {
                "case_id": cid,
                "metadata": {"pair_id": "P1", "authored_by": "human"},
                **({"expected_refusal": True} if dataset == "QA-D4" else {}),
            },
            "trace": {
                "case_id": cid,
                "batch_id": "B1",
                "run_id": "r1",
                "is_test_output": True,
                **(
                    {"model_name": "m", "model_calls": 1}
                    if dataset == "QA-D3"
                    else {"model_calls": 0}
                ),
            },
        }
    ]
    blob = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs)
    (d / "candidates.jsonl").write_text(blob, encoding="utf-8")
    import hashlib

    summary = {
        "batch_id": "B1",
        "run_id": "r1",
        "delivery_digests": {"candidates.jsonl": hashlib.sha256(blob.encode()).hexdigest()},
        "outcomes": [{"outcome": "accepted"}],
        "counts": {"accepted": 1, "candidates": 1},
    }
    if dataset == "QA-D4":
        summary["outcomes"] = [{"outcome": "constructed"}]
        summary["counts"] = {"candidates": 1}
    (d / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    if tamper == "digest":
        (d / "candidates.jsonl").write_text(blob + "\n", encoding="utf-8")  # 改文件致指纹不符
    if tamper == "cred":
        (d / "note.txt").write_text("api_key=xxx", encoding="utf-8")
    if tamper == "caseid":
        bad = json.loads(blob.splitlines()[0])
        bad["case"]["case_id"] = "QAD9-9999"
        (d / "candidates.jsonl").write_text(
            json.dumps(bad, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    return d


@pytest.mark.parametrize("dataset", ["QA-D3", "QA-D4", "QA-D5"])
def test_valid_run_passes(tmp_path, dataset) -> None:
    errors, stats = check_delivery(_make_run(tmp_path, dataset), dataset)
    assert errors == [] and stats["engineering_check"] == "passed"
    assert stats["candidates"] == 1 and stats["success"] >= 1


@pytest.mark.parametrize(
    "tamper,frag", [("digest", "指纹不一致"), ("cred", "凭据令牌"), ("caseid", "题号格式错误")]
)
def test_tampered_run_fails_before_delivery(tmp_path, tamper, frag) -> None:
    errors, _ = check_delivery(_make_run(tmp_path, "QA-D4", tamper=tamper), "QA-D4")
    assert any(frag in e for e in errors)


def test_cli_exit_code_2_on_failure(tmp_path, monkeypatch) -> None:
    d = _make_run(tmp_path, "QA-D4", tamper="digest")
    assert check_main(["--dataset", "QA-D4", "--run-dir", str(d)]) == 2


def test_missing_summary_reports(tmp_path) -> None:
    errors, _ = check_delivery(tmp_path / "nope", "QA-D3")
    assert any("不存在" in e for e in errors)


# D3 替身端到端（92541 自足化：测试自己的临时目录生成产物，固定输入+替身响应，
# 结束由 pytest tmp_path 自动清理；不依赖 scratch，缺产物即测试缺陷直接失败）
STUB_GOOD = json.dumps(
    {
        "status": "generated",
        "question": "李娜出差乘坐高铁时按公司标准可乘坐什么座位等级？",
        "hops": [
            {
                "step": 1,
                "doc": "A",
                "sub_question": "李娜的岗位等级是什么？",
                "evidence_span": "李娜的岗位等级为 M3 级",
                "evidence_location": "order=1",
                "step_result": "M3",
            },
            {
                "step": 2,
                "doc": "B",
                "sub_question": "M3 级员工乘高铁可坐什么座位？",
                "evidence_span": "M3 级员工可乘坐高铁二等座",
                "evidence_location": "order=2",
                "step_result": "高铁二等座",
            },
        ],
        "bridge_explanation": "hop1 在 docA 取李娜等级 M3，hop2 以 M3 查 docB 座位标准。",
        "final_answer": "李娜出差乘坐高铁时可乘坐高铁二等座",
    },
    ensure_ascii=False,
)
STUB_GOOD2 = json.dumps(
    {
        "status": "generated",
        "question": "打印机 PRN-07 需要每隔多久进行一次维护巡检？",
        "hops": [
            {
                "step": 1,
                "doc": "A",
                "sub_question": "打印机 PRN-07 属于哪一类设备？",
                "evidence_span": "打印机 PRN-07 属于办公类设备",
                "evidence_location": "order=1",
                "step_result": "办公类",
            },
            {
                "step": 2,
                "doc": "B",
                "sub_question": "办公类设备巡检周期是多久？",
                "evidence_span": "办公类设备每年巡检一次",
                "evidence_location": "order=2",
                "step_result": "每年一次",
            },
        ],
        "bridge_explanation": "hop1 在 docA 取 PRN-07 类别（办公类），hop2 查 docB 周期。",
        "final_answer": "打印机 PRN-07 每年巡检一次",
    },
    ensure_ascii=False,
)


def _run_d3_stub_e2e(tmp_path: Path) -> Path:
    import shutil

    from openkb_eval.datasets.builder.s2_generate.qad3_batch import main as batch_main

    # 固定输入：仓库批次复制进测试临时目录（含 corpus/seed/s1_report）
    batch = tmp_path / "batch"
    shutil.copytree(REPO / "data/s2_integration/qad3_selected4_20261115", batch)
    stub = tmp_path / "stub.txt"
    stub.write_text(
        STUB_GOOD + "\n" + STUB_GOOD2 + "\n" + '{"status": "refused", "reason": "no rule"}\n',
        encoding="utf-8",
    )
    scan = tmp_path / "scan"
    scan.mkdir()
    out = tmp_path / "d3_run"
    env = {
        "OPENKB_S2_LLM_BASE_URL": "stub",
        "OPENKB_S2_LLM_API_KEY": "stub",
        "OPENKB_S2_LLM_MODEL": "stub-model",
        "OPENKB_S2_LLM_CONTEXT_WINDOW": "1000000",
        "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS": "128000",
        "OPENKB_S2_LLM_REQUEST_MAX_TOKENS": "4096",
        "OPENKB_S2_LLM_CHARS_PER_TOKEN": "2.2",
        "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO": "0.1",
        "OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM": "max_tokens",
    }
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        rc = batch_main(
            [
                "--batch-dir",
                str(batch),
                "--output-dir",
                str(out),
                "--request-cap",
                "3",
                "--data-root",
                str(scan),
                "--confirm-synthetic-test",
                "--stub-responses",
                str(stub),
            ]
        )
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert rc == 0, "D3 替身端到端运行失败（产物缺失=测试缺陷，不得跳过）"
    return out


def test_d3_stub_e2e_selfcontained(tmp_path) -> None:
    d3 = _run_d3_stub_e2e(tmp_path)
    s = json.loads((d3 / "summary.json").read_text(encoding="utf-8"))
    assert s["stub_mode"] is True and "零真实 HTTP" in s["stub_note"]
    assert (d3 / "candidates.jsonl").exists() and (d3 / "provider_calls_sanitized.jsonl").exists()
    errors, stats = check_delivery(d3, "QA-D3", reference_dir=d3.parent / "batch")
    assert errors == [] and stats["candidates"] == 2 and stats["success"] == 2


def test_d3_stub_e2e_refusal_and_cap_recorded(tmp_path) -> None:
    d3 = _run_d3_stub_e2e(tmp_path)
    s = json.loads((d3 / "summary.json").read_text(encoding="utf-8"))
    outcomes = {o["seed"]: o["outcome"] for o in s["outcomes"]}
    assert outcomes["SEED-000003"] == "model_refused"  # 替身拒绝被留痕
    assert outcomes["SEED-GAP-RULE"] == "skipped_cap_reached"  # 上限不补发


# 历史数据零改动（验收仅在 scratch 运行）
def test_historic_runs_untouched() -> None:
    status = subprocess.run(
        [
            "git",
            "status",
            "--porcelain",
            "--",
            "data/s2_integration/qad3_selected4_real_run",
            "data/s2_integration/qad4_offline_run_20261115",
            "data/s2_integration/qad5_offline_run_20261115",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert status == "", status
