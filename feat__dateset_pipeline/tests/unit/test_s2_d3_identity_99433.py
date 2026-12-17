"""99433：D3 真实入口身份守卫与暂停最小补齐——测试替身，零真实模型调用。

覆盖：
- 大小写规范化匹配（glm-5.3 回显 vs 配置 GLM-5.3 为同一模型 → 正常接受）；
- deepseek-flash 回显 → identity_mismatch（不组装候选、调用已计费、原始响应留痕）；
- 回显缺失 → identity_unconfirmed；
- 替身无 last_call_report → 不参与核对（既有行为不变）；
- prompt_sha256 指纹冻结（与渲染入口重算一致）；
- 批量层身份暂停：剩余种子 skipped_identity_pause + pause_state.json 持久化。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig
from openkb_eval.datasets.builder.s2_generate.qad3 import (
    build_qad3_gen_prompt,
    run_qad3_generation,
)
from openkb_eval.datasets.builder.s2_generate.qad3_batch import run_batch

REPO = Path(__file__).resolve().parents[2]
BR = REPO / "data/s2_integration/qad3_bridge_selfauthored_20261110"

DOC_A = "员工岗位等级对照表。张伟的岗位等级为 M5 级。李娜的岗位等级为 M3 级。"
DOC_B = "差旅交通标准按岗位等级执行。M3 级员工可乘坐高铁二等座。M5 级员工可乘坐高铁一等座。"

GOOD_OBJ = {
    "status": "generated",
    "question": "李娜出差乘坐高铁时按公司标准可乘坐什么座位等级？",
    "hops": [
        {
            "step": 1,
            "doc": "A",
            "sub_question": "李娜的岗位等级是什么？",
            "evidence_span": "李娜的岗位等级为 M3 级",
            "step_result": "李娜为 M3 级",
            "evidence_location": "paragraph order=1",
        },
        {
            "step": 2,
            "doc": "B",
            "sub_question": "M3 级员工乘高铁可坐什么座位？",
            "evidence_span": "M3 级员工可乘坐高铁二等座",
            "step_result": "M3 级可乘坐高铁二等座",
            "evidence_location": "paragraph order=2",
        },
    ],
    "bridge_explanation": "hop1 在 docA 解析李娜的岗位等级（M3），hop2 以 M3 为键查 docB。",
    "final_answer": "李娜出差乘坐高铁时可乘坐高铁二等座",
}
GOOD_STR = json.dumps(GOOD_OBJ, ensure_ascii=False)


def _budget() -> BudgetConfig:
    return BudgetConfig(
        context_window=10**6,
        max_output_tokens=128000,
        request_max_tokens=4096,
        chars_per_token=2.2,
        margin_ratio=0.1,
        output_limit_param="max_tokens",
    )


class ReportingStub:
    """带 last_call_report 的替身（模拟真实 Provider 通道的已完成响应报告）。"""

    def __init__(self, payload: str, report: dict) -> None:
        self._payload = payload
        self._report = dict(report)
        self.calls = 0

    def complete(self, prompt, *, model, temperature, seed):
        self.calls += 1
        return self._payload

    @property
    def last_call_report(self):
        return self._report


class PlainStub:
    """无 last_call_report 的替身（既有测试形态；身份核对不参与）。"""

    def __init__(self, payload: str) -> None:
        self._payload = payload
        self.calls = 0

    def complete(self, prompt, *, model, temperature, seed):
        self.calls += 1
        return self._payload


def _run(provider, model: str = "GLM-5.3"):
    return run_qad3_generation(
        seed_id="SEED-99433",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=provider,
        model_name=model,
        budget_config=_budget(),
        case_id="QAD3-9943",
        temperature=0.0,
        seed=20261110,
    )


def test_case_normalized_match_accepts() -> None:
    """大小写规范化：回显 glm-5.3 vs 配置 GLM-5.3 → 同一模型，正常组装候选。"""
    prov = ReportingStub(
        GOOD_STR,
        {"model_configured": "GLM-5.3", "model_reported": "glm-5.3", "finish_reason": "stop",
         "usage": {"total_tokens": 64}},
    )
    case, outcome = _run(prov)
    assert outcome["outcome"] == "accepted", outcome.get("detail")
    assert case is not None
    assert prov.calls == 1  # 单次调用设计


def test_deepseek_flash_mismatch_blocks_candidate() -> None:
    """deepseek-flash 回显 → identity_mismatch：候选不组装、留痕含完整原始响应。"""
    prov = ReportingStub(
        GOOD_STR,
        {"model_configured": "GLM-5.3", "model_reported": "deepseek-flash", "finish_reason": "stop",
         "usage": {"total_tokens": 64}},
    )
    case, outcome = _run(prov)
    assert case is None
    assert outcome["outcome"] == "identity_mismatch"
    assert outcome["fail_reason"] == "MODEL_IDENTITY_MISMATCH"
    assert outcome["provider_call"] == 1  # 调用已发生（计费照记）
    assert outcome["raw_response_full"] == GOOD_STR  # 原始响应留痕
    assert "deepseek-flash" in outcome["detail"]


def test_missing_reported_unconfirmed() -> None:
    """回显缺失（model_reported 不存在）→ identity_unconfirmed。"""
    prov = ReportingStub(
        GOOD_STR,
        {"model_configured": "GLM-5.3", "finish_reason": "stop", "usage": {"total_tokens": 64}},
    )
    case, outcome = _run(prov)
    assert case is None
    assert outcome["outcome"] == "identity_unconfirmed"
    assert outcome["fail_reason"] == "MODEL_IDENTITY_UNCONFIRMED"


def test_stub_without_report_unchanged() -> None:
    """无 last_call_report 的替身不参与身份核对——既有行为不变（正常接受）。"""
    prov = PlainStub(GOOD_STR)
    case, outcome = _run(prov)
    assert outcome["outcome"] == "accepted", outcome.get("detail")
    assert case is not None


def test_prompt_sha256_frozen() -> None:
    """prompt_sha256 与渲染入口重算一致（指纹冻结可离线复验）。"""
    prov = PlainStub(GOOD_STR)
    _, outcome = _run(prov)
    expected = hashlib.sha256(
        build_qad3_gen_prompt("SEED-99433", "docA", DOC_A, "docB", DOC_B).encode("utf-8")
    ).hexdigest()
    assert outcome["prompt_sha256"] == expected


def _make_batch(tmp_path: Path) -> Path:
    batch = tmp_path / "batch"
    batch.mkdir()
    for fn in ("corpus.jsonl", "seed_queue.jsonl"):
        (batch / fn).write_bytes((BR / fn).read_bytes())
    s1 = {
        "schema_version": "s1-report/v1",
        "batch_id": "B-ID-99433",
        "generated_at": "2026-11-27T00:00:00Z",
        "status": "completed",
        "mode": "stub",
    }
    (batch / "s1_report.json").write_text(json.dumps(s1), encoding="utf-8")
    return batch


def test_batch_identity_pause(tmp_path: Path) -> None:
    """批量层：首个种子身份异常 → 暂停；剩余种子 skipped_identity_pause；
    pause_state.json 持久化；不重试（call 仅 1 次）。"""
    batch = _make_batch(tmp_path)
    (tmp_path / "scan").mkdir(exist_ok=True)
    out = tmp_path / "out"

    class MismatchProvider(PlainStub):
        """首个响应正常，但 last_call_report 回显异模型。"""

        @property
        def last_call_report(self):
            return {"model_configured": "GLM-5.3", "model_reported": "deepseek-flash"}

    prov = MismatchProvider(GOOD_STR)
    summary = run_batch(
        batch_dir=batch,
        output_dir=out,
        provider=prov,
        model_name="GLM-5.3",
        budget_config=_budget(),
        request_cap=10,
        dedup_scan_root=tmp_path / "scan",
        max_seeds=10,
    )
    by_seed = {o["seed"]: o["outcome"] for o in summary["outcomes"]}
    seeds = [o["seed"] for o in summary["outcomes"]]
    assert seeds, "应有种子结果"
    assert by_seed[seeds[0]] == "identity_mismatch"
    for s in seeds[1:]:
        assert by_seed[s] == "skipped_identity_pause"
    assert summary["counts"]["accepted"] == 0
    assert prov.calls == 1  # 不重试、不继续后续任务
    pause = json.loads((out / "pause_state.json").read_text(encoding="utf-8"))
    assert pause["paused"] is True
    assert pause["reason"] == "MODEL_IDENTITY_MISMATCH"
    assert pause["model_reported"] == "deepseek-flash"
    # 调用留痕含指纹（64 位十六进制；逐字一致性由单条用例 test_prompt_sha256_frozen 覆盖）
    calls = [
        json.loads(x)
        for x in (out / "provider_calls_sanitized.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    assert calls and all(c.get("prompt_sha256") for c in calls)
    assert all(len(c["prompt_sha256"]) == 64 for c in calls)
