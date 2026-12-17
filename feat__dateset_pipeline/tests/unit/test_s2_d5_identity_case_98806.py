"""98806：D5 身份守卫统一大小写规范化（与 98704 pack_runner 已确认规则同口径）。

背景：run_d5_gen 原以精确串比较 model_reported != model——配置 GLM-5.3 / 回显
glm-5.3（仅大小写差异，同一模型）被误判 MISMATCH 并隔离（98804 诊断 B 即此例），
属确定性客户端缺陷。修复：仅大小写归一比较——不扩大为别名/不同型号等价：
deepseek-flash 仍 MISMATCH，回显缺失仍 UNCONFIRMED。夹具复用 97945 测试形态，
零网络零真实凭据。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_qad5_gen_97945 import (  # noqa: E402
    CPT,
    _data_root,
    _ok_payload,
    _spec,
    _StubProvider,
)

from openkb_eval.datasets.builder.s2_generate.qad5_gen import plan_d5_gen, run_d5_gen  # noqa: E402


def _prepared(task_id: str):
    spec = _spec(task_id)
    plan = plan_d5_gen([spec], chars_per_token=CPT)
    spec.est_input_tokens = plan["tasks"][0]["est_input_tokens"]
    return spec


class _CaseEchoProvider(_StubProvider):
    """回显仅大小写与配置不同（glm-5.3 vs GLM-5.3）——同一模型的既有网关形态。"""

    def __init__(self, payload: str, reported: str) -> None:
        super().__init__(payload)
        self._reported = reported

    def complete(self, prompt, *, model, temperature, seed):  # noqa: ANN001, ANN003
        out = super().complete(prompt, model=model, temperature=temperature, seed=seed)
        self.last_call_report["model_reported"] = self._reported
        return out


def test_case_only_echo_not_misblocked(tmp_path) -> None:
    """回显 glm-5.3 vs 配置 GLM-5.3 → 同一模型：不隔离、不暂停、正常产候选。"""
    spec = _prepared("TCASE1")
    prov = _CaseEchoProvider(_ok_payload(), "glm-5.3")
    out_root = tmp_path / "out"
    summary = run_d5_gen(
        [spec],
        provider=prov,
        model="GLM-5.3",
        output_root=out_root,
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    e = summary["task_ledger"]["TCASE1"]
    assert e["status"] == "DONE", "仅大小写差异不得误隔离"
    assert summary["identity_pause"] is False and summary["counts"]["candidates"] == 1
    assert not (out_root / "pause_state.json").exists()
    assert not (out_root / spec.run_id / "quarantine").is_dir()
    rec = json.loads((out_root / spec.run_id / "candidates.jsonl").read_text(encoding="utf-8"))
    assert rec["case"]["case_id"].startswith("QAD5-")


def test_different_model_still_mismatched(tmp_path) -> None:
    """deepseek-flash（非大小写差异）→ 仍 MISMATCH：隔离+持久化暂停不放松。"""
    spec = _prepared("TCASE2")
    prov = _CaseEchoProvider(_ok_payload(), "deepseek-flash")
    out_root = tmp_path / "out"
    summary = run_d5_gen(
        [spec],
        provider=prov,
        model="GLM-5.3",
        output_root=out_root,
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    e = summary["task_ledger"]["TCASE2"]
    assert e["status"] == "PAUSED_MODEL_IDENTITY_MISMATCH"
    assert summary["counts"]["candidates"] == 0
    assert (out_root / "pause_state.json").exists()
    assert (out_root / spec.run_id / "quarantine" / "TCASE2.json").exists()


def test_missing_echo_still_unconfirmed(tmp_path) -> None:
    """回显缺失 → 仍 UNCONFIRMED（大小写归一不改变缺失判定）。"""
    spec = _prepared("TCASE3")
    prov = _CaseEchoProvider(_ok_payload(), "")
    prov.last_call_report = None  # 由基类 complete 重建后置空回显
    orig = prov.complete

    def _no_echo(prompt, *, model, temperature, seed):  # noqa: ANN001, ANN003
        out = orig(prompt, model=model, temperature=temperature, seed=seed)
        prov.last_call_report.pop("model_reported")
        return out

    prov.complete = _no_echo
    out_root = tmp_path / "out"
    summary = run_d5_gen(
        [spec],
        provider=prov,
        model="GLM-5.3",
        output_root=out_root,
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    e = summary["task_ledger"]["TCASE3"]
    assert e["status"] == "PAUSED_MODEL_IDENTITY_UNCONFIRMED"
    assert summary["counts"]["candidates"] == 0


def test_exact_and_uppercase_echo_pass(tmp_path) -> None:
    """精确一致与全大写回显（GLM-5.3 / gLm-5.3 形态）均不误伤。"""
    for tag, reported in (("TCE1", "GLM-5.3"), ("TCE2", "gLm-5.3")):
        spec = _prepared(tag)
        prov = _CaseEchoProvider(_ok_payload(), reported)
        summary = run_d5_gen(
            [spec],
            provider=prov,
            model="GLM-5.3",
            output_root=tmp_path / f"out-{tag}",
            data_root=_data_root(tmp_path),
            chars_per_token=CPT,
            pre_call_cap=999_999,
        )
        assert summary["task_ledger"][tag]["status"] == "DONE"
        assert summary["counts"]["candidates"] == 1
