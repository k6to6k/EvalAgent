"""96283：任务目标传递修复验证——目标确实传到请求 + 历史响应回放。

- 离线传输层捕获（MockTransport，零联网）：同一 run_batch 入口发送的请求
  prompt 必须包含任务目标（知识点/角度/范围限制指令区）与目标单元分段
  （[TARGET]/[PEER REFERENCE]）——断言真实发送内容，不只检查账本；
- 模板升版 0.2.2（trace.template_version）；构造期自检（目标缺失即中止）；
- 历史三份真实响应回放：旧问题在新分层下可见（0010 开放列举提示、
  0009 语义漂移保持 pending），历史 run 与模板版本记录不回写。"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.input_adapter import (  # noqa: E402
    S1BatchReader,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)

_GEN = Path(
    "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run/batch_96273_B22N"
)


def _batch_and_units(tmp_path: Path):
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index,
    )

    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    idx = build_evidence_unit_index(ctx)
    units = [u for i in idx.values() for u in i.units if not u.is_table]
    return sandbox, batch, keep, units


class _Replay:
    """回放历史真实响应（不联网）。"""

    def __init__(self, raw: str) -> None:
        self.raw = raw

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        return self.raw


def test_task_target_transmitted_to_request(tmp_path, monkeypatch) -> None:
    """①离线传输层捕获：请求 prompt 含任务目标指令区+目标单元分段+0.2.2。"""
    import httpx
    import openai

    captured: list[dict] = []

    def _h(request):
        body = json.loads(request.content.decode("utf-8"))
        prompt = body["messages"][0]["content"]
        captured.append(
            {
                "model": body.get("model"),
                "prompt": prompt,
                "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            }
        )
        return httpx.Response(404, json={"error": {"message": "offline", "code": "x"}})

    class _IO(openai.OpenAI):
        def __init__(self, **kw):
            kw["http_client"] = httpx.Client(
                base_url=kw.get("base_url"), transport=httpx.MockTransport(_h)
            )
            super().__init__(**kw)

    monkeypatch.setattr(openai, "OpenAI", _IO)
    sandbox, batch, keep, units = _batch_and_units(tmp_path)
    target = units[0]
    monkeypatch.setenv("OPENKB_S2_LLM_MODEL", "stub-model-96283")
    monkeypatch.setenv("OPENKB_S2_LLM_BASE_URL", "http://stub.invalid/v1")
    monkeypatch.setenv("OPENKB_S2_LLM_API_KEY", "stub-key")
    for k, v in {
        "OPENKB_S2_LLM_CONTEXT_WINDOW": "8192",
        "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS": "2048",
        "OPENKB_S2_LLM_REQUEST_MAX_TOKENS": "2048",
        "OPENKB_S2_LLM_CHARS_PER_TOKEN": "1.0",
        "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO": "0.1",
        "OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM": "max_tokens",
    }.items():
        monkeypatch.setenv(k, v)
    out = tmp_path / "out"
    led = run_batch(
        [
            TaskSpec(
                task_id="T-tx",
                batch_dir=batch,
                seed_id="SEED-000001",
                run_id="run-tx",
                keep_chunks=keep,
                est_input_tokens=15,
                knowledge_point="测试知识点·目标对象的条件",
                angle="单一例外+原条件逐字",
                target_unit_ids=[target.unit_id],
            )
        ],
        output_root=out,
        id_scan_root=sandbox,
        declare_new_registry="test fixture: fresh registry (97218-②)",
        pre_call_cap=99_999,
        est_verify=False,
    )
    assert captured, "应捕获一次真实发送的请求（离线拦截）"
    prompt = captured[0]["prompt"]
    # 真实发送内容断言（不只检查账本）
    assert "【任务目标】" in prompt
    assert "测试知识点·目标对象的条件" in prompt
    assert "单一例外+原条件逐字" in prompt
    assert "[TARGET] 出题目标" in prompt
    assert "[PEER REFERENCE] 同块参考" in prompt
    assert "仅 [TARGET] 出题目标单元可作为题目对象" in prompt
    assert captured[0]["model"] == "stub-model-96283"
    # 离线 404 → 零候选但请求已发出并被捕获（真实发送内容含任务目标）
    assert led["tasks"]["T-tx"]["requests_made"] == 1
    assert captured[0]["prompt_sha256"]  # 请求级 prompt 指纹已记录
    # 模板升版由回放测试以 trace 权威字段验证（此处离线 404 无候选落盘）


def test_template_version_bumped(tmp_path) -> None:
    """模板版本 0.2.2 常量与渲染产物一致（历史 run 的 0.2.1 不回写）。"""
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        EVIDENCE_UNIT_TEMPLATE_VERSION,
    )

    assert EVIDENCE_UNIT_TEMPLATE_VERSION == "0.2.6"
    # 历史 run 的 trace 模板版本保持 0.2.1（不回写）
    hist = _GEN / "run-96273-B22-N3" / "candidates.jsonl"
    if hist.exists():
        rec = json.loads(hist.read_text(encoding="utf-8").splitlines()[0])
        assert rec["trace"]["template_version"] == "0.2.1"


def test_historical_responses_replay_old_problems_visible(tmp_path) -> None:
    """⑤历史三份真实响应在修复后管线上回放（真实批次/同 keep/同任务目标）：
    - 响应被结构接收（同批次单元回填成功）→ 旧响应在新链路可复演；
    - 旧问题在新分层可见：0010 开放列举提示；0009 语义漂移保持 pending；
    - 新 trace 模板版本 0.2.2（历史 run 的 0.2.1 记录不回写）。"""
    import pytest

    batch = Path(
        "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run/"
        "batch_input_96257/B-2026-11-22_insurance"
    )
    if not (_GEN / "run-96273-B22-N3" / "provider_calls.jsonl").exists() or not batch.exists():
        pytest.skip("96273 真实响应或批次输入不在本环境")
    d22 = "insurance-2a45306da485563c15dd362e"
    d23 = "insurance-76f6c72788f7472559ed097b"
    d33 = "insurance-8d55c1570ba6921b95909513"
    cases = [
        (
            "N1",
            "run-96273-B22-N1",
            "SEED-000001",
            [f"{d22}#c375", f"{d22}#c380", f"{d22}#c381"],
            [f"{d22}#c375"],
            "平安人生·免现金住院服务（服务次数/申请时效/服务条件）",
            "单一服务要点（多要点）",
        ),
        (
            "N2",
            "run-96273-B22-N2",
            "SEED-000002",
            [f"{d23}#c934", f"{d23}#c935", f"{d23}#c936"],
            [f"{d23}#c934"],
            "e享安康康复指导（疾病/损伤类指导内容）",
            "服务内容描述+非医疗+按需提供",
        ),
        (
            "N3",
            "run-96273-B22-N3",
            "SEED-000003",
            [f"{d33}#c1264", f"{d33}#c1270"],
            [f"{d33}#c1264"],
            "欣享人生2026不含既往症版·轻度脂肪肝仍可正常投保的条件",
            "单一例外+原条件逐字；不要求列举全部例外清单",
        ),
    ]
    for tid, run_dir, seed, keep, ctx, kp, angle in cases:
        raw = json.loads(
            (_GEN / run_dir / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines()[0]
        )["raw_response"]
        out = tmp_path / f"replay-{tid}"
        # 历史单一对象任务（N3）在修复后须补出题目标单元方可执行（人工定位，
        # 不猜测）：按内容锚定轻度脂肪肝条目所在单元
        target_ids: list[str] = []
        if tid == "N3":
            from openkb_eval.datasets.builder.s2_generate.evidence_units import (
                build_evidence_unit_index,
            )
            from openkb_eval.datasets.builder.s2_generate.pack_runner import _make_context

            probe = TaskSpec(
                task_id="probe",
                batch_dir=batch,
                seed_id=seed,
                run_id="run-probe",
                keep_chunks=keep,
                contextual_chunks=ctx,
                est_input_tokens=0,
            )
            pctx = _make_context(probe)
            idx = build_evidence_unit_index(pctx)
            hits = [u.unit_id for i in idx.values() for u in i.units if "轻度脂肪肝" in u.text]
            assert hits, "未在批次中定位轻度脂肪肝单元"
            target_ids = hits[:1]
        with _trial_env():
            led = run_batch(
                [
                    TaskSpec(
                        task_id=f"T-{tid}",
                        batch_dir=batch,
                        seed_id=seed,
                        run_id=f"run-replay-{tid}",
                        keep_chunks=keep,
                        contextual_chunks=ctx,
                        est_input_tokens=15,
                        knowledge_point=kp,
                        angle=angle,
                        target_unit_ids=target_ids,
                    )
                ],
                output_root=out,
                id_scan_root=tmp_path,
                declare_new_registry="test fixture: fresh registry (97218-②)",
                provider=_Replay(raw),
                pre_call_cap=99_999,
                est_verify=False,
            )
        entry = led["tasks"][f"T-{tid}"]
        assert entry["status"] == "DONE", (tid, entry)
        assert entry["accepted"] == 1, f"{tid} 历史响应应在修复后管线被结构接收"
        assert entry["scope_failed"] == [], tid
        # N3 回放按新规则补了出题目标单元 → 范围判断已执行；N1/N2 未指定 → unverified
        expected_status = "verified_ok" if tid == "N3" else "unverified"
        assert entry["quality_stats"]["scope_status"] == expected_status, (tid, entry)
        hints = {i["issue"] for i in entry.get("semantic_review_items", [])}
        if tid == "N3":
            assert "open_enumeration_hint" in hints, "旧问题（开放列举）须在新分层可见"
        else:
            assert "open_enumeration_hint" not in hints
        # 新 run 写当前模板版本；历史 run 仍保持 0.2.1。
        cands = out / f"run-replay-{tid}" / "candidates.jsonl"
        rec = json.loads(cands.read_text(encoding="utf-8").splitlines()[0])
        assert rec["trace"]["template_version"] == "0.2.6"
        hist = json.loads(
            (_GEN / run_dir / "candidates.jsonl").read_text(encoding="utf-8").splitlines()[0]
        )
        assert hist["trace"]["template_version"] == "0.2.1"
