"""99856：冻结任务授权绑定验证——四场景真实 Provider + 离线替身。"""
from __future__ import annotations

import hashlib, json, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("OPENKB_S2_LLM_BASE_URL", "https://stub.test/v1")
os.environ.setdefault("OPENKB_S2_LLM_API_KEY", "test-key")
os.environ.setdefault("OPENKB_S2_LLM_MODEL", "GLM-5.3")

import openkb_eval.datasets.builder.s2_generate.provider as prov_mod
from openkb_eval.datasets.builder.s2_generate.provider import OpenAICompatProvider, ProviderNotConfigured
from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger

SDK_CALLS = {"count": 0}


def _frozen_task_id(prompt, model="GLM-5.3", temp=0.0, seed=20261029):
    return hashlib.sha256(f"{prompt}|{model}|{temp}|{seed}".encode()).hexdigest()[:24]


def _make_validator(approved: dict):
    """创建授权校验器——approved: {frozen_task_id: {"prompt":..., "model":..., "temp":..., "seed":...}}"""
    def validator(*, prompt, seed, model, temperature):
        tid = _frozen_task_id(prompt, model, temperature, seed)
        if tid not in approved:
            return None  # 清单外/参数不符 → None → 拒绝
        return tid
    return validator


def _make_provider(tmp_path, approved=None, authorized=10):
    ledger_file = tmp_path / "quota.json"
    ledger_file.write_text(json.dumps({
        "authorized": authorized, "used": 0, "reservations": {}, "settled": {}, "frozen": False
    }) + "\n", encoding="utf-8")
    os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(ledger_file)
    os.environ["OPENKB_S2_GLOBAL_PAUSE_FILE"] = str(tmp_path / "pause")
    os.environ["OPENKB_S2_EXECUTOR_LOCK"] = str(tmp_path / "executor.lock")
    SDK_CALLS["count"] = 0
    prov = OpenAICompatProvider(max_retries=0)
    if approved is not None:
        prov._auth_validator = _make_validator(approved)
    return prov


def _try_send(prov, prompt, **kw):
    """模拟 complete() 的额度守卫段（不实际调 SDK——计数替身）。"""
    try:
        prov._quota_task_id = prov_mod._quota_enforce_authorization(
            prov, prompt, kw.get("seed", 20261029),
            kw.get("model", "GLM-5.3"), kw.get("temperature", 0.0))
        SDK_CALLS["count"] += 1  # 到达 SDK
        return "sent"
    except ProviderNotConfigured:
        return "blocked"


P1 = "任务一的完整提示内容" * 5
P2 = "任务二的完整提示内容" * 5


# ===== ① 同一冻结任务改 temp/seed/prompt → 拒绝零发送 =====

def test_frozen_task_param_change_rejected(tmp_path):
    approved = {_frozen_task_id(P1): {"prompt": P1}}
    prov = _make_provider(tmp_path, approved)
    # 正常参数 → 发送
    assert _try_send(prov, P1) == "sent"
    assert SDK_CALLS["count"] == 1
    # 改 temp → 校验器返回 None（新 task_id 不在清单内）→ 拒绝
    assert _try_send(prov, P1, temperature=0.5) == "blocked"
    # 改 seed → 拒绝
    assert _try_send(prov, P1, seed=999) == "blocked"
    # 改 prompt → 拒绝
    assert _try_send(prov, P1 + "改了") == "blocked"
    assert SDK_CALLS["count"] == 1  # 仅首次发送


# ===== ② 清单内两个不同任务 → 正常各占一次 =====

def test_two_approved_tasks_ok(tmp_path):
    approved = {
        _frozen_task_id(P1): {"prompt": P1},
        _frozen_task_id(P2): {"prompt": P2},
    }
    prov = _make_provider(tmp_path, approved, authorized=5)
    assert _try_send(prov, P1) == "sent"
    assert _try_send(prov, P2) == "sent"
    assert SDK_CALLS["count"] == 2
    led = QuotaLedger(Path(os.environ["OPENKB_S2_QUOTA_LEDGER"]))
    assert len(led._data["reservations"]) == 2  # 各占一个额度


# ===== ③ 清单外任务/无授权ID → 拒绝 =====

def test_unlisted_task_rejected(tmp_path):
    approved = {_frozen_task_id(P1): {"prompt": P1}}
    prov = _make_provider(tmp_path, approved)
    # P2 不在清单 → 拒绝
    assert _try_send(prov, P2) == "blocked"
    assert SDK_CALLS["count"] == 0

def test_no_validator_rejected(tmp_path):
    """无校验器 → 零发送（不允许漏接）。"""
    prov = _make_provider(tmp_path, approved=None)
    prov._auth_validator = None  # 显式清除 conftest 注入的测试校验器
    assert _try_send(prov, P1) == "blocked"
    assert SDK_CALLS["count"] == 0


# ===== ④ 新 attempt 未获明确许可 → 拒绝 =====

def test_new_attempt_rejected(tmp_path):
    approved = {_frozen_task_id(P1): {"prompt": P1}}
    prov = _make_provider(tmp_path, approved, authorized=5)
    # 首次 → 发送
    assert _try_send(prov, P1) == "sent"
    # settle 后重试同任务（新 attempt）→ 校验器通过但额度守卫阻断
    prov._quota_ledger.settle(prov._quota_task_id, 100)
    assert _try_send(prov, P1) == "blocked"  # 已完成——零 SDK 发送
    assert SDK_CALLS["count"] == 1
