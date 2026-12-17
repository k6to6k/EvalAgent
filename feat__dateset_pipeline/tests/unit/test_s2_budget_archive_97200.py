"""97200：异常用量对账 / 请求存档交付 / 计数与状态 / UNKNOWN 处置入口回归。

- Q1：落盘异常（provider_calls.jsonl 已带完整响应与 usage、后续写产物失败）
  → 盘面结算入 usage_total（修复前漏计：entry["usage"] 恒 0 全记 unknown）；
  已知/未知混合：known 入账、unknown 保留 est_reserved（不因任一 known 释放）；
  settle_ledger_usage 幂等；重启不双计。
- Q2：交接包默认不含请求正文（仅 request_archive_index + 指纹元数据）；
  content_level='controlled' 的受控审计包含正文并在 MANIFEST 标注。
- Q3：counts 补 provider_error/archive_failed 分项（终态和==任务数）；
  账本状态合法枚举校验（含 RESUMED_FROM_RESPONSE/INFRA_HOLD/LOOKAHEAD）；
  预算上限下 est 缺失/0 调用前拒绝。
- Q4：resolve_unknown_task——不完整产物继续暂停（不许 PENDING 绕过）、
  complete_from_disk 需 candidates 在位、fail 结算入账；零新增调用。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402
from test_s2_pack_runner_94893 import _ok_stub, _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.generate import GenerationPipeline  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TASK_LEDGER_STATUSES,
    TaskSpec,
    _write_ledger,
    build_handover_package,
    resolve_unknown_task,
    run_batch,
    settle_ledger_usage,
    settle_task_usage_from_disk,
)


def _batch(tmp_path: Path) -> tuple[Path, list[str]]:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    keep = ["ins-prodA-terms-v1#c1"]
    return batch, keep


def _spec(batch: Path, tid: str, run_id: str, keep: list[str], est: int = 25) -> TaskSpec:
    return TaskSpec(
        task_id=tid,
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id=run_id,
        keep_chunks=keep,
        knowledge_point="kp",
        angle="a",
        est_input_tokens=est,
    )


# ---------------------------------------------------------------------------
# Q1：异常用量对账
# ---------------------------------------------------------------------------


def test_q1_landside_exception_settles_from_disk(tmp_path, monkeypatch) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    orig = GenerationPipeline._write_outputs

    def _write_then_raise(self, result):  # noqa: ANN001
        orig(self, result)  # 全部落盘成功（provider_calls 含 usage）
        raise OSError("disk died after writes (97200 test)")

    monkeypatch.setattr(GenerationPipeline, "_write_outputs", _write_then_raise)
    with _trial_env():
        led = run_batch(
            [_spec(batch, "T1", "run-q1a", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([_ok_stub(1)]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    entry = led["tasks"]["T1"]
    assert entry["status"] == "UNKNOWN", entry  # 调用后异常
    # 核心：盘面 known usage 已入账（修复前 entry["usage"] 恒 0 → 漏计）
    assert entry["usage"] == 15, entry
    assert led["usage_total"] == 15, led["usage_total"]
    assert entry["calls_usage_unknown"] == 0
    monkeypatch.undo()

    # 幂等重结算：重复两次同值；重启 run_batch（UNKNOWN 跳过）不双计
    s1 = settle_ledger_usage(root)
    s2 = settle_ledger_usage(root)
    assert s1["usage_total"] == s2["usage_total"] == 15
    with _trial_env():
        led2 = run_batch(
            [_spec(batch, "T1", "run-q1a", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led2["usage_total"] == 15, "重启后 UNKNOWN 跳过，不得双计"


def test_q1_mixed_known_unknown_holds_reservation(tmp_path, monkeypatch) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"

    class _TimeoutThenOk(_StubProvider):
        def __init__(self) -> None:
            super().__init__([])
            self._n = 0

        def complete(self, prompt: str, **kw):  # noqa: ANN003
            self._n += 1
            if self._n == 1:
                raise TimeoutError("gateway timeout (97200 test)")
            return super().complete(prompt, **kw)

    provider = _TimeoutThenOk()
    provider._responses = [_ok_stub(2)]  # 第二任务正常
    with _trial_env():
        led = run_batch(
            [_spec(batch, "A", "run-mix-a", keep), _spec(batch, "B", "run-mix-b", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=provider,
            pre_call_cap=99_999,
            est_verify=False,
        )
    ea, eb = led["tasks"]["A"], led["tasks"]["B"]
    # A：provider 异常 → provider_calls 落了 raw=None/usage=None 行 → unknown=1
    assert ea["calls_usage_unknown"] == 1 and ea["usage"] == 0, ea
    # A 的预留保留（est+4096+5%），不因 B 的 known 释放
    assert ea.get("est_reserved", 0) > 0 or ea.get("est_reserved_held_for_unknown", 0) > 0, ea
    assert "est_reserved_released" not in ea
    # B：known 15 正常入账；总量只含 known
    assert eb["usage"] == 15 and led["usage_total"] == 15, (eb, led["usage_total"])
    # 幂等：重结算两次不变；重复恢复 run_batch 不双计
    assert settle_ledger_usage(root)["usage_total"] == 15
    assert settle_ledger_usage(root)["usage_total"] == 15
    with _trial_env():
        led2 = run_batch(
            [_spec(batch, "A", "run-mix-a", keep), _spec(batch, "B", "run-mix-b", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led2["usage_total"] == 15, "重启 DONE 跳过/UNKNOWN 跳过——不双计"


# ---------------------------------------------------------------------------
# Q2：请求存档交付（公开索引 / 受控正文）
# ---------------------------------------------------------------------------


def test_q2_public_package_excludes_bodies_controlled_includes(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    with _trial_env():
        run_batch(
            [_spec(batch, "T1", "run-q2", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([_ok_stub(1)]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    arc = root / "run-q2" / "request_archive"
    assert (arc / "run-q2_SEED-000001_c01_request_body.txt").exists(), sorted(
        p.name for p in arc.iterdir()
    )

    # 公开交接包（默认）：不含正文，含索引
    import zipfile

    pub = build_handover_package(root, dest_dir=tmp_path / "pub", name="pub_pkg")
    with zipfile.ZipFile(pub["package"]) as zf:
        names = zf.namelist()
        bodies = [n for n in names if n.endswith("_request_body.txt")]
        assert not bodies, f"公开包含请求正文：{bodies}"
        assert "request_archive_index.json" in names, names
        idx = json.loads(zf.read("request_archive_index.json"))
        (run_entry,) = idx["runs"].values()
        body_item = next(i for i in run_entry if i["file"].endswith("_request_body.txt"))
        assert body_item["included_in_package"] is False
        assert body_item["sha256"] and body_item["controlled_archive_ref"]
        assert idx["policy"] == "public"
        manifest = json.loads(zf.read("MANIFEST.json"))
        assert manifest["content_level"] == "public"

    # 受控审计包（显式）：包含正文并在 MANIFEST 标注
    ctl = build_handover_package(
        root, dest_dir=tmp_path / "ctl", name="ctl_pkg", content_level="controlled"
    )
    with zipfile.ZipFile(ctl["package"]) as zf:
        assert any(n.endswith("_request_body.txt") for n in zf.namelist())
        idx = json.loads(zf.read("request_archive_index.json"))
        assert idx["policy"] == "controlled_audit_package"
        manifest = json.loads(zf.read("MANIFEST.json"))
        assert manifest["content_level"] == "controlled_audit_package"


# ---------------------------------------------------------------------------
# Q3：计数与状态
# ---------------------------------------------------------------------------


def test_q3_est_missing_rejected_pre_call(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    stub = _StubProvider([_ok_stub(1)])
    with _trial_env():
        led = run_batch(
            [_spec(batch, "T1", "run-q3e", keep, est=0)],
            output_root=tmp_path / "root",
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub,
            pre_call_cap=99_999,
            est_verify=False,
        )
    e = led["tasks"]["T1"]
    assert e["status"] == "FAILED" and e["fail_reason"] == "EST_INPUT_TOKENS_MISSING", e
    assert stub.calls == 0, "est 缺失必须在调用前拒绝（零调用）"


def test_q3_ledger_status_enum_guard(tmp_path) -> None:
    bad = tmp_path / "task_ledger.json"
    with Path(bad).open("w", encoding="utf-8") as f:
        json.dump({"usage_total": 0, "tasks": {"X": {"status": "DONE-ish"}}}, f)
    import pytest

    with pytest.raises(ValueError, match="账本状态非法"):
        _write_ledger(bad, {"usage_total": 0, "tasks": {"X": {"status": "DONE-ish"}}})
    for st in ("RESUMED_FROM_RESPONSE", "INFRA_HOLD", "BUDGET_STOPPED_LOOKAHEAD"):
        assert st in TASK_LEDGER_STATUSES


# ---------------------------------------------------------------------------
# Q4：UNKNOWN 处置入口（不自动恢复 / 不重发）
# ---------------------------------------------------------------------------


def test_q4_resolve_unknown_task_gates(tmp_path, monkeypatch) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    orig = GenerationPipeline._write_outputs

    def _write_then_raise(self, result):  # noqa: ANN001
        orig(self, result)
        raise OSError("post-write crash (97200 test)")

    monkeypatch.setattr(GenerationPipeline, "_write_outputs", _write_then_raise)
    with _trial_env():
        run_batch(
            [_spec(batch, "U", "run-q4", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([_ok_stub(9)]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    monkeypatch.undo()
    led_path = root / "task_ledger.json"
    led = json.loads(led_path.read_text(encoding="utf-8"))
    assert led["tasks"]["U"]["status"] == "UNKNOWN"

    # ① 不允许从 PENDING 直改绕过
    r = resolve_unknown_task(root, "U", "keep_paused")
    assert r["resolved"] and r["status"] == "UNKNOWN"
    led = json.loads(led_path.read_text(encoding="utf-8"))
    led["tasks"]["U"]["status"] = "PENDING"
    led_path.write_text(json.dumps(led), encoding="utf-8")
    r2 = resolve_unknown_task(root, "U", "fail")
    assert not r2["resolved"] and "PENDING" in r2["reason"], r2
    led = json.loads(led_path.read_text(encoding="utf-8"))
    led["tasks"]["U"]["status"] = "UNKNOWN"
    led_path.write_text(json.dumps(led), encoding="utf-8")

    # ② complete_from_disk：产物在位（_write_outputs 已成功）→ DONE + 用量结算
    r3 = resolve_unknown_task(root, "U", "complete_from_disk")
    assert r3["resolved"] and r3["status"] == "DONE", r3
    led = json.loads(led_path.read_text(encoding="utf-8"))
    assert led["tasks"]["U"]["usage"] == 15
    assert led["usage_total"] == 15

    # ③ settle_from_disk 单元语义（纯读幂等）
    s = settle_task_usage_from_disk(root / "run-q4")
    assert s["known_usage"] == 15 and s["calls_unknown"] == 0


def test_q4_resolve_incomplete_product_stays_paused(tmp_path, monkeypatch) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    run_dir = root / "run-q4b"
    run_dir.mkdir(parents=True)
    (run_dir / "provider_calls.jsonl").write_text(
        json.dumps({"raw_response": "partial", "usage": None}, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    led_path = root / "task_ledger.json"
    led_path.write_text(
        json.dumps(
            {"usage_total": 0, "tasks": {"U": {"status": "UNKNOWN", "run_id": "run-q4b"}}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    r = resolve_unknown_task(root, "U", "complete_from_disk")
    assert not r["resolved"] and "candidates.jsonl 不在位" in r["reason"], r
    led = json.loads(led_path.read_text(encoding="utf-8"))
    assert led["tasks"]["U"]["status"] == "UNKNOWN", "产物不完整继续暂停"
    r2 = resolve_unknown_task(root, "U", "keep_paused")
    assert r2["resolved"] and r2["status"] == "UNKNOWN"
