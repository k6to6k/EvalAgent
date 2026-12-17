"""QA-D3 批量入口与缺口材料回归（需求 91819-③④）：测试替身，零真实模型调用。

覆盖：解析器六分类；批量入口真实 run_batch（替身 provider）完整批次
（请求上限/逐次留痕/原始响应/分类/编号/去重/batch_id+run_id/交付指纹）；
缺口材料契约合规与待审草案标注。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig
from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader
from openkb_eval.datasets.builder.s2_generate.qad3 import (
    QAD3_GEN_TEMPLATE_VERSION,
    parse_generation_payload,
)
from openkb_eval.datasets.builder.s2_generate.qad3_batch import (
    run_batch,
    verify_delivery_digest,
)

REPO = Path(__file__).resolve().parents[2]
BR = REPO / "data/s2_integration/qad3_bridge_selfauthored_20261110"
GAP = REPO / "data/s2_integration/qad3_gap_materials_20261115"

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


def _budget() -> BudgetConfig:
    return BudgetConfig(
        context_window=10**6,
        max_output_tokens=128000,
        request_max_tokens=4096,
        chars_per_token=2.2,
        margin_ratio=0.1,
        output_limit_param="max_tokens",
    )


# ===== 解析器六分类（91819-①）=====


def _cls(raw: str) -> str:
    return parse_generation_payload(raw)[1]


def test_parser_classification_matrix() -> None:
    assert _cls('{"a":1}') == "ok_plain_json"
    assert _cls("```json\n" + json.dumps(GOOD_OBJ, ensure_ascii=False) + "\n```") == "ok_code_fence"
    assert _cls("```\n" + json.dumps(GOOD_OBJ, ensure_ascii=False) + "\n```") == "ok_code_fence"
    assert _cls("   \n ") == "empty_content"
    assert _cls('{"status":"refused","reason":"bridge unclear"}') == "refused"
    assert _cls('{"question": "abc') == "parse_failed_truncation_suspect"  # 错误位于末尾附近
    assert _cls("not-json{{{") == "parse_failed_syntax"
    assert _cls("[1,2]") == "parse_failed_syntax"  # 顶层非对象


def test_parser_no_guessing() -> None:
    obj, cls, _ = parse_generation_payload('{"status":"generated", "hops": [1')  # 截断疑似
    assert obj is None and cls == "parse_failed_truncation_suspect"  # 不补写、不修复
    obj2, cls2, det = parse_generation_payload('```json\n{"a": 1}\n```')
    assert obj2 == {"a": 1} and det["fence_stripped"] is True  # 围栏只剥外壳不改内容


# ===== 批量入口：替身走真实 run_batch（91819-④）=====


class ScriptedProvider:
    """按 seed 顺序返回预设响应（成功/围栏/拒绝/空/语法/截断），替身即测试材料。"""

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls = 0

    def complete(self, prompt, *, model, temperature, seed):
        raw = self.responses[self.calls]
        self.calls += 1
        return raw


def _make_batch(tmp_path: Path) -> Path:
    """拷贝现有 3 种子契约批次为独立输入目录（不动原目录）。"""
    batch = tmp_path / "batch"
    batch.mkdir()
    for fn in ("corpus.jsonl", "seed_queue.jsonl"):
        shutil_copy = (BR / fn).read_bytes()
        (batch / fn).write_bytes(shutil_copy)
    s1 = {
        "schema_version": "s1-report/v1",
        "batch_id": "B-STUB-BATCH",
        "generated_at": "2026-11-15T00:00:00Z",
        "status": "completed",
        "mode": "stub",
    }
    (batch / "s1_report.json").write_text(json.dumps(s1), encoding="utf-8")
    return batch


GOOD_STR = json.dumps(GOOD_OBJ, ensure_ascii=False)

#: 第二个成功响应：设备域题面（SEED-000002 的文档是 it-device-registry +
#: maintenance-cycle；题面不同避免命中批内精确去重）
GOOD_OBJ2 = {
    "status": "generated",
    "question": "打印机 PRN-07 需要每隔多久进行一次维护巡检？",
    "hops": [
        {
            "step": 1,
            "doc": "A",
            "sub_question": "PRN-07 属于哪一类别设备？",
            "evidence_span": "打印机 PRN-07 属于办公类设备",
            "step_result": "PRN-07 为办公类",
            "evidence_location": "paragraph order=1",
        },
        {
            "step": 2,
            "doc": "B",
            "sub_question": "办公类设备巡检周期是什么？",
            "evidence_span": "办公类设备每年巡检一次",
            "step_result": "办公类每年一次",
            "evidence_location": "paragraph order=2",
        },
    ],
    "bridge_explanation": "hop1 在 docA 解析 PRN-07 类别（办公类），hop2 以该类别查 docB 周期。",
    "final_answer": "打印机 PRN-07 每年巡检一次",
}
GOOD_STR2 = json.dumps(GOOD_OBJ2, ensure_ascii=False)


def test_batch_full_run_with_stub(tmp_path: Path) -> None:
    """完整批次：1 成功 + 1 围栏成功 + 1 语法失败，验证全部留痕与指纹。"""
    import shutil

    shutil.rmtree(tmp_path / "batch", ignore_errors=True)
    batch = _make_batch(tmp_path)
    (tmp_path / "scan").mkdir(exist_ok=True)  # 91843：扫描根须存在
    out = tmp_path / "out"
    provider = ScriptedProvider(
        [
            GOOD_STR,  # SEED-000001 → accepted（裸 JSON）
            f"```json\n{GOOD_STR2}\n```",  # SEED-000002 → accepted（围栏，分类 ok_code_fence）
            "not-json{{{",  # SEED-000003 → parse_failed_syntax
        ]
    )
    summary = run_batch(
        batch_dir=batch,
        output_dir=out,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        request_cap=3,
        dedup_scan_root=tmp_path / "scan",
    )
    # 请求上限：恰 3 次（每种子 1 次，失败不重试）
    assert provider.calls == 3 and summary["http_requests_used"] == 3
    assert summary["request_cap"] == 3
    # 成功 2 题；候选落盘一致
    assert summary["counts"]["accepted"] == 2
    recs = [
        json.loads(x)
        for x in (out / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    assert len(recs) == 2
    for r in recs:
        assert r["trace"]["run_id"] == summary["run_id"]  # 统一 run_id
        assert r["trace"]["batch_id"] == "B-STUB-BATCH"  # s1_report 权威 batch_id
        assert r["trace"]["template_version"] == QAD3_GEN_TEMPLATE_VERSION
        assert r["trace"]["is_test_output"] is True
    # 逐次留痕：分类 + 原始响应完整
    calls = [
        json.loads(x)
        for x in (out / "provider_calls_sanitized.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    assert len(calls) == 3
    by_seed = {c["seed_id"]: c for c in calls}
    assert by_seed["SEED-000001"]["classification"] == "ok_plain_json"
    assert by_seed["SEED-000002"]["classification"] == "ok_code_fence"
    failed = by_seed["SEED-000003"]
    assert failed["outcome"] == "parse_failed_syntax"
    assert failed["raw_response_full"] == "not-json{{{"  # 失败原始响应完整落盘
    assert "api_key" not in json.dumps(calls)  # 凭据不落盘
    # 交付指纹自检一致
    assert verify_delivery_digest(out)["match"] is True
    # outcome 分类与 summary 一致
    outcomes = {o["seed"]: o["outcome"] for o in summary["outcomes"]}
    assert outcomes == {
        "SEED-000001": "accepted",
        "SEED-000002": "accepted",
        "SEED-000003": "parse_failed_syntax",
    }


def test_batch_request_cap_and_skip(tmp_path: Path) -> None:
    """上限 2：第 3 种子 skipped_cap_reached（0 调用），不补发。"""
    import shutil

    shutil.rmtree(tmp_path / "batch", ignore_errors=True)
    batch = _make_batch(tmp_path)
    (tmp_path / "scan2").mkdir(exist_ok=True)  # 91843：扫描根须存在
    out = tmp_path / "out2"
    provider = ScriptedProvider([GOOD_STR, "   ", "ignored-never-called"])
    summary = run_batch(
        batch_dir=batch,
        output_dir=out,
        provider=provider,
        model_name="stub",
        budget_config=_budget(),
        request_cap=2,
        dedup_scan_root=tmp_path / "scan2",
    )
    assert provider.calls == 2 and summary["http_requests_used"] == 2
    outcomes = {o["seed"]: o["outcome"] for o in summary["outcomes"]}
    assert outcomes["SEED-000003"] == "skipped_cap_reached"
    assert outcomes["SEED-000002"] == "empty_content"  # 空内容单独分类
    assert summary["counts"]["accepted"] == 1


def test_batch_dedup_blocks_duplicate(tmp_path: Path) -> None:
    """去重：跨运行精确重复命中 → 额度消耗但零补题（替身返回重复题面）。"""
    import shutil

    shutil.rmtree(tmp_path / "batch", ignore_errors=True)
    _make_batch(tmp_path)
    hist = tmp_path / "hist"
    hist.mkdir()
    (hist / "candidates.jsonl").write_text(
        json.dumps(
            {"case": {"case_id": "QAD3-0999", "question": GOOD_OBJ["question"], "paraphrases": []}},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    from openkb_eval.datasets.builder.s2_generate.generate import build_dedup_registry

    registry = build_dedup_registry(hist)
    # 直接单条验证（run_batch 不支持注入 registry；单条路径覆盖去重逻辑）
    from openkb_eval.datasets.builder.s2_generate.qad3 import (
        run_qad3_generation,
    )

    case, outcome = run_qad3_generation(
        seed_id="SEED-000001",
        doc_a_id="docA",
        doc_a_text=DOC_A,
        doc_b_id="docB",
        doc_b_text=DOC_B,
        provider=ScriptedProvider([GOOD_STR]),
        model_name="stub",
        budget_config=_budget(),
        case_id="QAD3-1000",
        dedup_registry=registry,
    )
    assert case is None and outcome["outcome"] == "exact_duplicate"
    assert outcome["provider_call"] == 1


# ===== 缺口材料（91819-③）=====


def test_gap_materials_contract_valid() -> None:
    if not (GAP / "corpus.jsonl").exists():
        pytest.skip("缺口材料尚未生成")
    check = S1BatchReader(
        batch_dir=GAP, dataset_id="QA-D3", max_seeds=10, batch_id=GAP.name
    ).check()
    s = check.summary
    assert (s.applicable, s.valid, s.error) == (4, 4, 0)  # 4 组材料契约全过


def test_gap_materials_expected_drafts_pending() -> None:
    scenarios = json.loads((GAP / "scenarios.json").read_text(encoding="utf-8"))
    assert {s["group"] for s in scenarios} == {
        "gap-ambiguity",
        "gap-missing-rule",
        "gap-conflict",
        "gap-single-doc",
    }
    for s in scenarios:  # 预期判断一律待审草案，程序不宣称自动语义判定
        assert s["expected"]["status"] == "pending_review"
        assert "hope" in s["expected"] and "note" in s["expected"]
    # 冲突组的附加冲突副本存在且与原规则矛盾
    corpus = {
        json.loads(x)["doc_id"]: json.loads(x)
        for x in (GAP / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    }
    assert "gc-standards-alt" in corpus
    assert (
        "三百元" in corpus["gc-standards"]["text"]
        and "五百元" in corpus["gc-standards-alt"]["text"]
    )
    # 单文档可答组：docB 同时含映射与规则（结构事实可程序核对）
    assert "陈一" in corpus["gs-all"]["text"] and "五百元" in corpus["gs-all"]["text"]
