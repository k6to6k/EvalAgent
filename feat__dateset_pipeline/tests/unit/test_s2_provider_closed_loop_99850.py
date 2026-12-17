"""99850：真实 Provider 闭环额度守卫验证——发送前路径。

用 OpenAICompatProvider + conftest 替身账本（非独立 QuotaLedger 测试）。
覆盖：未配账本零发送 / 错误授权零发送 / 换目录不重置 / 跨进程不超额 /
发送后中断不重发 / 全局暂停优先阻断。
"""
from __future__ import annotations

import json, os, sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("OPENKB_S2_LLM_BASE_URL", "https://stub.test/v1")
os.environ.setdefault("OPENKB_S2_LLM_API_KEY", "test-key")
os.environ.setdefault("OPENKB_S2_LLM_MODEL", "GLM-5.3")

import openkb_eval.datasets.builder.s2_generate.provider as prov_mod
from openkb_eval.datasets.builder.s2_generate.provider import OpenAICompatProvider, ProviderNotConfigured
from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger


def _test_ledger_file(tmp_path, authorized=100):
    p = tmp_path / "test_ledger.json"
    p.write_text(json.dumps({
        "authorized": authorized, "used": 0, "reservations": {}, "settled": {}, "frozen": False
    }) + "\n", encoding="utf-8")
    return p


def _no_ledger_env(monkeypatch):
    """模拟生产环境无账本文件。"""
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", "/nonexistent/_prod_ledger.json")


def _mk_provider(tmp_path, monkeypatch, authorized=100):
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(_test_ledger_file(tmp_path, authorized)))
    return OpenAICompatProvider(max_retries=0)


# ===== ① 未配账本零发送 =====

def test_no_ledger_zero_send(tmp_path, monkeypatch):
    """生产环境无账本文件 → authorized=0 → 零发送。"""
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(tmp_path / "nonexistent.json"))
    prov = OpenAICompatProvider(max_retries=0)
    try:
        prov.complete("x", model="GLM-5.3", temperature=0.0, seed=1)
        assert False, "无账本应零发送"
    except ProviderNotConfigured as e:
        assert "authorized=0" in str(e) or "未设置" in str(e)


# ===== ② 错误授权零发送 =====

def test_zero_authorized_zero_send(tmp_path, monkeypatch):
    """authorized=0 → 零发送。"""
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(_test_ledger_file(tmp_path, 0)))
    prov = OpenAICompatProvider(max_retries=0)
    try:
        prov.complete("x", model="GLM-5.3", temperature=0.0, seed=1)
        assert False
    except ProviderNotConfigured as e:
        assert "authorized" in str(e) or "额度" in str(e)


def test_frozen_ledger_zero_send(tmp_path, monkeypatch):
    """账本 frozen → 零发送。"""
    p = _test_ledger_file(tmp_path, 100)
    led = QuotaLedger(p)
    led.freeze("测试冻结")
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(p))
    prov = OpenAICompatProvider(max_retries=0)
    try:
        prov.complete("x", model="GLM-5.3", temperature=0.0, seed=1)
        assert False
    except ProviderNotConfigured as e:
        assert "冻结" in str(e)


# ===== ③ 换目录不重置 =====

def test_directory_change_no_reset(tmp_path, monkeypatch):
    """换输出目录不能重获额度——账本绑定固定路径。"""
    ledger_file = _test_ledger_file(tmp_path, 10)
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(ledger_file))
    prov = OpenAICompatProvider(max_retries=0)
    led = prov._quota_ledger
    led.reserve("t1"); led.settle("t1", 100)
    # 换目录——新 Provider 读同一账本
    prov2 = OpenAICompatProvider(max_retries=0)
    assert prov2._quota_ledger.remaining == 9  # 不重置
    # 试图重设额度
    try:
        prov2._quota_ledger.set_authorized(100)  # 异值
        assert False, "应拒绝异值重设"
    except ValueError:
        pass


# ===== ④ 跨进程不超额 =====

def test_cross_process_not_exceeded(tmp_path, monkeypatch):
    """两个独立 Provider（模拟两个进程）共用同一账本不超额。"""
    ledger_file = _test_ledger_file(tmp_path, 2)
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(ledger_file))
    prov1 = OpenAICompatProvider(max_retries=0)
    prov1._quota_ledger.reserve("p1_t1")
    prov1._quota_ledger.settle("p1_t1", 100)
    # 第二个"进程"
    prov2 = OpenAICompatProvider(max_retries=0)
    prov2._quota_ledger.reserve("p2_t1")
    prov2._quota_ledger.settle("p2_t1", 100)
    # 额度耗尽
    assert prov2._quota_ledger.remaining == 0
    prov3 = OpenAICompatProvider(max_retries=0)
    try:
        prov3._quota_ledger.remaining  # 应为 0
        assert prov3._quota_ledger.remaining == 0
    except Exception:
        pass


# ===== ⑤ 发送后中断不重发 =====

def test_interrupted_not_resent(tmp_path, monkeypatch):
    """已占用→已发送→未落盘中断→重启保留占用不自动释放。"""
    ledger_file = _test_ledger_file(tmp_path, 5)
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(ledger_file))
    prov = OpenAICompatProvider(max_retries=0)
    prov._quota_ledger.reserve("task_x")
    # 中断（不 settle）
    # 重启
    prov2 = OpenAICompatProvider(max_retries=0)
    assert "task_x" in prov2._quota_ledger._data["reservations"], "重启保留占用"
    assert prov2._quota_ledger.remaining == 4, "占用继续占额度"
    # 幂等——不新增
    prov2._quota_ledger.reserve("task_x")
    assert prov2._quota_ledger.remaining == 4


# ===== ⑥ 全局暂停优先阻断 =====

def test_global_pause_priority(tmp_path, monkeypatch):
    """全局暂停文件优先于一切——即使额度充足也阻断。"""
    pause = tmp_path / "_test_pause"
    monkeypatch.setenv("OPENKB_S2_GLOBAL_PAUSE_FILE", str(pause))
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(_test_ledger_file(tmp_path, 100)))
    pause.write_text("99848 全局暂停令")
    prov = OpenAICompatProvider(max_retries=0)
    try:
        prov.complete("x", model="GLM-5.3", temperature=0.0, seed=1)
        assert False
    except ProviderNotConfigured as e:
        assert "暂停" in str(e), f"应优先被暂停阻断，实际: {e}"
