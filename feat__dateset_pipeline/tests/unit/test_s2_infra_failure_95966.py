"""95966-④：离线夹具验证——404 首任务失败 + 第二任务零调用。
调用记录（含失败请求）/账本/预算/自动包统计一致；UNKNOWN usage 不被恢复
或预算逻辑默认为免费。另验 /1 可复算（⑤）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    batch_intake_index,
    build_handover_package,
    run_batch,
)
from openkb_eval.datasets.builder.s2_generate.revision_pack import (  # noqa: E402
    digest_spec_sha256,
    digest_spec_sha256_v1,
)


class _NotFound404Provider:
    """替身：所有调用抛 openai 风格 404 NotFoundError（基础设施故障）。"""

    calls = 0
    last_call_report = None

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        import openai

        self.calls += 1
        raise openai.NotFoundError(
            message="Error code: 404 - model route not found",
            response=_FakeResponse(404),
            body=None,
        )


class _FakeResponse:
    def __init__(self, status: int) -> None:
        self.status_code = status
        self.headers = {"x-request-id": "req-404-test"}
        self.request = None


def _specs(batch: Path, keep: list[str]) -> list[TaskSpec]:
    return [
        TaskSpec(
            task_id="T1",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-if-t1",
            keep_chunks=keep,
            est_input_tokens=15,
        ),
        TaskSpec(
            task_id="T2",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-if-t2",
            keep_chunks=keep,
            est_input_tokens=15,
        ),
    ]


def test_404_first_fail_second_zero_call_consistency(tmp_path) -> None:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader

    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    provider = _NotFound404Provider()
    root = tmp_path / "batch"
    with _trial_env():
        led = run_batch(
            _specs(batch, keep),
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=provider,
            pre_call_cap=10_000,
            est_verify=False,
        )
    # ③ 基础设施暂停：T1 任务完成但生成失败（管线内逐条留痕→DONE accepted=0，
    # 与 95959 真实形态一致）；T2 保持 PENDING 未调用
    assert led["tasks"]["T1"]["status"] == "DONE" and led["tasks"]["T1"]["accepted"] == 0
    assert led["tasks"]["T2"]["status"] == "PENDING", "基础设施故障应暂停剩余任务"
    assert provider.calls == 1, "仅第一任务实际调用一次（第二任务零调用）"
    assert led.get("infra_paused") is True and "404" in str(led.get("infra_pause_reason"))
    # ② 失败请求留痕：T1 run 的 provider_calls 有 1 条失败记录（usage unknown）
    pc = root / "run-if-t1" / "provider_calls.jsonl"
    records = [json.loads(x) for x in pc.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(records) == 1
    rec = records[0]
    assert rec["call_status"] == "provider_error"
    assert rec["http_status"] == 404
    assert rec["usage"] is None and rec["usage_available"] is False
    assert rec["target_model"] and rec["attempted_at"]
    assert rec["raw_response"] is None  # 不伪造返回值
    assert rec["server_request_id"] == "req-404-test"
    # ② unknown usage 另列：T1 有 1 个 usage 未知请求，不宣称 0 计费
    assert led["tasks"]["T1"]["requests_made"] == 1
    assert led["tasks"]["T1"]["requests_usage_unknown"] == 1
    assert led["usage_total"] == 0  # 仅已知 usage 累计
    # ④ 批级索引一致：T1 1 请求 usage_unknown=1；T2 无 run 目录或 0 请求
    idx = batch_intake_index(root)
    t1_run = next(r for r in idx["runs"] if r["run_id"] == "run-if-t1")
    assert t1_run["requests_usage_unknown"] == 1
    assert t1_run["usage_known_sum"] == 0
    assert t1_run["usage_note"] and "不宣称" in t1_run["usage_note"]
    assert idx["usage_total_batch"] == 0
    assert any(e["status"] == "PENDING" for e in idx["tasks"].values())
    # 自动包：统计一致可打包
    pkg = build_handover_package(root, dest_dir=tmp_path, name="infra_test")
    assert Path(pkg["package"]).exists() and len(pkg["sha256"]) == 64
    # 95971-②：infra_paused 跨重启保持——未显式解除时再启动零调用（不隐式
    # 探测），T2 → INFRA_HOLD；显式解除（依据留痕）后 T2 才被尝试且失败留痕，
    # usage 仍 unknown、usage_total 仍只累计已知（0）——unknown 不默认免费。
    provider2 = _NotFound404Provider()
    with _trial_env():
        led2 = run_batch(
            _specs(batch, keep),
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=provider2,
            pre_call_cap=10_000,
            est_verify=False,
        )
    assert provider2.calls == 0  # 未解除：重启零调用
    assert led2["tasks"]["T2"]["status"] == "INFRA_HOLD"
    assert led2["usage_total"] == 0
    provider3 = _NotFound404Provider()
    with _trial_env():
        led3 = run_batch(
            _specs(batch, keep),
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=provider3,
            pre_call_cap=10_000,
            est_verify=False,
            resume_infra_paused="网关修复确认后解除（测试依据）",
        )
    assert provider3.calls == 1  # 显式解除后 T2 被尝试（T1 DONE 跳过）
    assert led3["tasks"]["T2"]["status"] == "DONE" and led3["tasks"]["T2"]["accepted"] == 0
    assert led3["tasks"]["T2"]["requests_usage_unknown"] == 1
    assert led3["usage_total"] == 0  # unknown 未被计入/默认免费
    recs2 = [
        json.loads(x)
        for x in (root / "run-if-t2" / "provider_calls.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if x.strip()
    ]
    assert len(recs2) == 1 and recs2[0]["usage"] is None and recs2[0]["http_status"] == 404


def test_digest_v1_reproducible_and_differs_from_v2() -> None:
    """⑤ /1 可复算：同输入可重算、与 /2（含 paraphrases）摘要可区分。"""
    kw = dict(
        unit_id="T",
        unit_revision="r2",
        question="Q",
        gold_doc_ids=["d"],
        answer_points=["a"],
        gold_spans=["s"],
    )
    h1a = digest_spec_sha256_v1(**kw)
    assert h1a == digest_spec_sha256_v1(**kw)  # 可复算
    assert h1a != digest_spec_sha256(**{**kw, "paraphrases": []})  # 与 /2 可区分
    # /2 对象含 paraphrases：空表也参与（字段存在）→ 与 /1 不同是预期
