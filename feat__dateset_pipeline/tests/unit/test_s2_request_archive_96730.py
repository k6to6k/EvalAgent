"""96730：请求留痕——发送前持久化最终请求体及 SHA，发送后关联 call/attempt/run。

- 离线 SDK 拦截（真 openai SDK + httpx.MockTransport，零联网零模型调用）：
  存档文件字节 == 真实发送体 messages 内容（逐字节一致）；
- 档案不含鉴权密钥或请求头凭据（密钥只出现在进程环境）；
- fail-closed：留痕写盘失败 → 不发送请求（Provider 计数 0）+ 逐条失败留痕；
- post_send 回填关联 run/seed/attempt 与结果指纹（usage/latency 权威仍在
  provider_calls.jsonl，两侧经 run_id/seed_id/prompt_fingerprint 对账）。"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch
from test_s2_model_binding_96230 import _budget_env

from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader
from openkb_eval.datasets.builder.s2_generate.pack_runner import TaskSpec, run_batch
from openkb_eval.datasets.builder.s2_generate.prompts import (
    REQUEST_ARCHIVE_DIRNAME,
    REQUEST_ARCHIVE_SCHEMA_VERSION,
)


def _seed_and_keep(tmp_path: Path, monkeypatch, model: str):
    _budget_env(monkeypatch, model=model)
    monkeypatch.setenv("OPENKB_S2_LLM_BASE_URL", "http://stub.invalid/v1")
    monkeypatch.setenv("OPENKB_S2_LLM_API_KEY", "stub-key-not-a-secret")
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    return ctx, [c.chunk_id for c in ctx.chunks], sandbox, batch


def test_archive_matches_real_sent_body_offline(tmp_path, monkeypatch) -> None:
    """①离线拦截：存档正文 == 真实发送体；SHA 一致；无密钥；post_send 关联回填。"""
    import httpx
    import openai

    captured: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(
            {"messages": body.get("messages", []), "auth": request.headers.get("authorization")}
        )
        return httpx.Response(
            200,
            json={
                "model": "stub-model-96730",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"status": "cannot_generate", "reason": "offline-96730"}
                            )
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    class _InterceptedOpenAI(openai.OpenAI):
        def __init__(self, **kwargs):
            kwargs["http_client"] = httpx.Client(
                base_url=kwargs.get("base_url"), transport=httpx.MockTransport(_handler)
            )
            super().__init__(**kwargs)

    monkeypatch.setattr(openai, "OpenAI", _InterceptedOpenAI)
    ctx, keep, sandbox, batch = _seed_and_keep(tmp_path, monkeypatch, "stub-model-96730")
    out = tmp_path / "out"
    run_batch(
        [
            TaskSpec(
                task_id="T1",
                batch_dir=batch,
                seed_id=ctx.seed.seed_id,
                run_id="run-arch-96730",
                keep_chunks=keep,
                est_input_tokens=15,
            )
        ],
        output_root=out,
        id_scan_root=sandbox,
        declare_new_registry="test fixture: fresh registry (97218-②)",
        pre_call_cap=99_999,
        est_verify=False,
    )
    assert captured, "应捕获一次 SDK 传输层请求"
    run_dir = out / "run-arch-96730"
    arc = run_dir / REQUEST_ARCHIVE_DIRNAME
    bodies = sorted(arc.glob("*_request_body.txt"))
    assert len(bodies) == 1, sorted(p.name for p in arc.iterdir())
    body_text = bodies[0].read_text(encoding="utf-8")
    # 存档正文 == 真实发送体 messages 内容（逐字节一致）
    sent_content = "\n".join(str(m.get("content", "")) for m in captured[0]["messages"])
    assert body_text == sent_content
    # .sha256 与正文一致
    sha_line = (arc / (bodies[0].stem + ".sha256")).read_text(encoding="utf-8").strip()
    declared, fname = sha_line.split("  ", 1)
    assert fname == bodies[0].name
    assert declared == hashlib.sha256(body_text.encode("utf-8")).hexdigest()
    # meta：schema/stage/attempt 关联/指纹/post_send 回填
    meta = json.loads(
        (arc / f"run-arch-96730_{ctx.seed.seed_id}_c01_request_meta.json").read_text(
            encoding="utf-8"
        )
    )
    assert meta["schema_version"] == REQUEST_ARCHIVE_SCHEMA_VERSION
    assert meta["stage"] == "pre_send"
    assert meta["run_id"] == "run-arch-96730" and meta["seed_id"] == ctx.seed.seed_id
    assert meta["attempt_id"] == "T1@run-arch-96730"
    assert meta["prompt_fingerprint"] == hashlib.sha256(body_text.encode("utf-8")).hexdigest()
    ps = meta["post_send"]
    assert ps and ps["call_status"] == "responded"
    assert ps["response_sha256"] is not None
    # 档案（正文+meta+sha 文件）不含鉴权密钥或凭据
    for p in arc.iterdir():
        assert "stub-key-not-a-secret" not in p.read_text(encoding="utf-8"), p.name
    # 既有 provider_calls 留痕仍存在，且两侧行数一致（1 次调用 1 份档案）
    calls = (run_dir / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1
    call = json.loads(calls[0])
    assert call["prompt_fingerprint"] == meta["prompt_fingerprint"]


def test_archive_fail_closed_no_send(tmp_path, monkeypatch) -> None:
    """②fail-closed：留痕写盘失败 → 不发送请求 + REQUEST_ARCHIVE_FAILED 留痕。"""
    from openkb_eval.datasets.builder.s2_generate import generate as gen_mod

    ctx, keep, sandbox, batch = _seed_and_keep(tmp_path, monkeypatch, "stub-model-96730")

    calls = {"n": 0}

    class _Stub:
        def complete(self, prompt: str, *, model: str, temperature: float, seed: int):  # noqa: ARG002
            calls["n"] += 1
            raise AssertionError("留痕失败后不得发送请求")

    monkeypatch.setattr(
        gen_mod, "archive_request_body", lambda **_kw: (_ for _ in ()).throw(OSError("disk full"))
    )
    out = tmp_path / "out2"
    led = run_batch(
        [
            TaskSpec(
                task_id="T1",
                batch_dir=batch,
                seed_id=ctx.seed.seed_id,
                run_id="run-arch-96730-fc",
                keep_chunks=keep,
                est_input_tokens=15,
            )
        ],
        output_root=out,
        id_scan_root=sandbox,
        declare_new_registry="test fixture: fresh registry (97218-②)",
        provider=_Stub(),  # type: ignore[arg-type]
        pre_call_cap=99_999,
        est_verify=False,
    )
    entry = led["tasks"]["T1"]
    assert calls["n"] == 0, "写盘失败必须在不发送的前提下中止"
    assert entry["status"] == "DONE"
    assert entry["failures_by_code"].get("REQUEST_ARCHIVE_FAILED") == 1, entry
    assert entry["usage"] == 0
    # run 目录内不得出现请求档案（未写盘成功）与 provider_calls 调用记录（未发送）
    run_dir = out / "run-arch-96730-fc"
    calls_file = run_dir / "provider_calls.jsonl"
    assert not calls_file.exists() or calls_file.read_text(encoding="utf-8").strip() == ""
    assert not (run_dir / REQUEST_ARCHIVE_DIRNAME).exists()
