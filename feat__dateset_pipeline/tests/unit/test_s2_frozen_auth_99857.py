"""99857：生产冻结授权校验器（frozen_auth）验证——非测试替身路径。

覆盖：清单内指纹全等 → 批准返回 frozen_task_id；改 prompt/temp/seed/model
任一 → None；清单外 → None；attempt 超出批准次数 → None；清单缺失/损坏
→ fail-closed；执行参数与清单 execution_version 不一致 → 构造即拒绝。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.frozen_auth import (  # noqa: E402
    fingerprint_task_id,
    load_frozen_manifest,
    make_frozen_validator,
)

P1 = "下一批任务一的完整提示内容" * 8
P2 = "下一批任务二的完整提示内容" * 8
MODEL, SEED, TEMP = "GLM-5.3", 20261029, 0.0


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _manifest(tmp_path, tasks, model=MODEL, seed=SEED, temp=TEMP):
    m = {
        "schema_version": "s2-frozen-auth/1",
        "authorization_id": "AUTH-99857-TEST",
        "execution_version": {"commit": "d380219", "model": model,
                               "temperature": temp, "seed": seed},
        "tasks": tasks,
    }
    p = tmp_path / "frozen_manifest.json"
    p.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def _task(prompt, attempt=1):
    tid = fingerprint_task_id(prompt, MODEL, TEMP, SEED)
    return tid, {
        "prompt_sha256": _sha(prompt), "model": MODEL,
        "temperature": TEMP, "seed": SEED, "attempt": attempt,
        "prompt_chars": len(prompt),
    }


def test_listed_task_approved(tmp_path):
    tid1, spec1 = _task(P1)
    tid2, spec2 = _task(P2)
    v = make_frozen_validator(_manifest(tmp_path, {tid1: spec1, tid2: spec2}),
                              expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)
    assert v(prompt=P1, seed=SEED, model=MODEL, temperature=TEMP) == tid1
    assert v(prompt=P2, seed=SEED, model=MODEL, temperature=TEMP) == tid2


def test_param_change_rejected(tmp_path):
    tid, spec = _task(P1)
    v = make_frozen_validator(_manifest(tmp_path, {tid: spec}),
                              expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)
    assert v(prompt=P1, seed=SEED, model=MODEL, temperature=0.5) is None  # temp 变
    assert v(prompt=P1, seed=999, model=MODEL, temperature=TEMP) is None  # seed 变
    assert v(prompt=P1, seed=SEED, model="GLM-4", temperature=TEMP) is None  # model 变
    assert v(prompt=P1 + "改动", seed=SEED, model=MODEL, temperature=TEMP) is None  # prompt 变


def test_unlisted_rejected(tmp_path):
    tid, spec = _task(P1)
    v = make_frozen_validator(_manifest(tmp_path, {tid: spec}),
                              expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)
    assert v(prompt=P2, seed=SEED, model=MODEL, temperature=TEMP) is None


def test_attempt_over_approved_rejected(tmp_path):
    tid, spec = _task(P1, attempt=1)
    v = make_frozen_validator(_manifest(tmp_path, {tid: spec}),
                              expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)
    assert v(prompt=P1, seed=SEED, model=MODEL, temperature=TEMP) == tid  # attempt 1
    assert v(prompt=P1, seed=SEED, model=MODEL, temperature=TEMP) is None  # attempt 2 未批准


def test_missing_or_broken_manifest_fail_closed(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_frozen_manifest(tmp_path / "nonexistent.json")
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema_version": "s2-frozen-auth/1"}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_frozen_manifest(bad)
    empty = _manifest(tmp_path, {})
    with pytest.raises(ValueError):
        load_frozen_manifest(empty)


def test_execution_version_mismatch_rejected_at_construction(tmp_path):
    tid, spec = _task(P1)
    with pytest.raises(ValueError):
        make_frozen_validator(_manifest(tmp_path, {tid: spec}),
                              expect_model="GLM-5.3", expect_seed=SEED, expect_temperature=0.7)
