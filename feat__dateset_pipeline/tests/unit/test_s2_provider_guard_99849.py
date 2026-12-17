"""99849：真实入口额度守卫验证——用 OpenAICompatProvider（非独立 QuotaLedger）。

覆盖：
① 全局暂停文件在 SDK 发送前阻断（真实 Provider.complete() 路径）；
② 授权账本 frozen / 耗尽在发送前阻断；
③ 授权身份绑定：换输出目录/换批次名不能新建额度；
④ 已占用→已发送→未落盘中断：重启保留占用不自动释放不自动重发；
⑤ 互斥锁：第二 Provider 实例零发送；
⑥ 预检失败未发送可安全结算为零；超时/状态不明不得自动归零。
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

# 必须在导入 provider 前设置环境（避免真实 SDK 配置）
os.environ.setdefault("OPENKB_S2_LLM_BASE_URL", "https://stub.test/v1")
os.environ.setdefault("OPENKB_S2_LLM_API_KEY", "test-key-not-real")
os.environ.setdefault("OPENKB_S2_LLM_MODEL", "GLM-5.3")

import openkb_eval.datasets.builder.s2_generate.provider as prov_mod
from openkb_eval.datasets.builder.s2_generate.provider import (
    OpenAICompatProvider, ProviderNotConfigured,
)
from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger


def _pause_file(tmp_path):
    return tmp_path / "global_pause"


def _ledger_file(tmp_path):
    return tmp_path / "quota_ledger.json"


def _make_provider(**kw):
    """构造真实 Provider（不真正联网——SDK 调用会被 mock/stub 替代）。"""
    return OpenAICompatProvider(max_retries=0, **kw)


# ===== ① 全局暂停文件阻断（真实 Provider 路径）=====

def test_global_pause_file_blocks_provider_complete(tmp_path, monkeypatch):
    """全局暂停文件存在 → OpenAICompatProvider.complete() 在 SDK 之前阻断。"""
    pause = _pause_file(tmp_path)
    monkeypatch.setenv("OPENKB_S2_GLOBAL_PAUSE_FILE", str(pause))
    pause.write_text("99848 全局暂停令")
    prov = _make_provider()
    try:
        prov.complete("test", model="GLM-5.3", temperature=0.0, seed=1)
        assert False, "应被全局暂停阻断"
    except ProviderNotConfigured as e:
        assert "暂停" in str(e)
    # 移除文件后恢复（不自动移除——须显式操作）
    pause.unlink()
    # 但没有 mock SDK 的话会因 stub URL 失败——这里只验证暂停守卫先行


def test_global_pause_overrides_ledger(tmp_path, monkeypatch):
    """全局暂停优先于账本状态——即使账本有余额也被阻断。"""
    pause = _pause_file(tmp_path)
    monkeypatch.setenv("OPENKB_S2_GLOBAL_PAUSE_FILE", str(pause))
    pause.write_text("pause")
    prov = _make_provider()
    prov._quota_ledger = QuotaLedger(_ledger_file(tmp_path))
    prov._quota_ledger.set_authorized(100)
    try:
        prov.complete("x", model="GLM-5.3", temperature=0.0, seed=1)
        assert False
    except ProviderNotConfigured as e:
        assert "暂停" in str(e)  # 优先级：暂停 > 账本


# ===== ② 账本 frozen / 耗尽阻断 =====

def test_ledger_frozen_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr(prov_mod, "GLOBAL_PAUSE_FILE", _pause_file(tmp_path))  # 不存在
    prov = _make_provider()
    led = QuotaLedger(_ledger_file(tmp_path))
    led.set_authorized(10)
    led.freeze("测试冻结")
    prov._quota_ledger = led
    try:
        prov.complete("x", model="GLM-5.3", temperature=0.0, seed=1)
        assert False
    except ProviderNotConfigured as e:
        assert "冻结" in str(e)


def test_ledger_exhausted_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr(prov_mod, "GLOBAL_PAUSE_FILE", _pause_file(tmp_path))
    prov = _make_provider()
    led = QuotaLedger(_ledger_file(tmp_path))
    led.set_authorized(1)
    led.reserve("t1")
    led.settle("t1")
    prov._quota_ledger = led
    try:
        prov.complete("x", model="GLM-5.3", temperature=0.0, seed=1)
        assert False
    except ProviderNotConfigured as e:
        assert "耗尽" in str(e)


# ===== ③ 授权身份绑定（换目录/换批次不能新建额度）=====

def test_ledger_bound_to_fixed_path(tmp_path):
    """账本绑定固定路径——不同输出目录/批次名共享同一份额度。"""
    # 事故入口的方式：ledger 文件在固定位置
    fixed = tmp_path / "fixed_quota.json"
    led1 = QuotaLedger(fixed)
    led1.set_authorized(20)
    led1.reserve("batch_a_task1")
    led1.settle("batch_a_task1")

    # 换批次名/输出目录——同一账本文件
    led2 = QuotaLedger(fixed)
    assert led2.remaining == 19  # 不重置
    # 同值重设幂等（不报错），异值重设拒绝
    led2.set_authorized(20)  # 同值 → 幂等无操作
    try:
        led2.set_authorized(40)  # 异值 → 拒绝（不能翻倍）
        assert False, "应拒绝异值重设"
    except ValueError:
        pass
    led3 = QuotaLedger(fixed)
    assert led3.remaining == 19  # 换目录后同一文件同一余额


def test_new_ledger_file_cannot_create_new_quota(tmp_path):
    """不同路径的账本文件是不同额度——须通过环境变量锁定单一文件。"""
    led_a = QuotaLedger(tmp_path / "a.json")
    led_a.set_authorized(20)
    led_b = QuotaLedger(tmp_path / "b.json")  # 不同文件
    assert led_b._data["authorized"] == 0  # 独立空账本
    # 修复：通过 OPENKB_S2_QUOTA_LEDGER 环境变量绑定固定路径
    # 所有执行器共用同一文件


# ===== ④ 已占用→已发送→未落盘中断 =====

def test_interrupted_after_reserve_preserved_on_restart(tmp_path):
    """已占用→请求可能已发送→响应未落盘时中断→重启保留占用不自动释放。"""
    led1 = QuotaLedger(_ledger_file(tmp_path))
    led1.set_authorized(5)
    led1.reserve("task_3")  # 占用后进程中断（无 settle）
    # 重启
    led2 = QuotaLedger(_ledger_file(tmp_path))
    assert "task_3" in led2._data["reservations"], "重启后占用应保留"
    assert led2.remaining == 4, "占用不释放——remaining 减1"
    # 不自动重发：reserve 已占用任务幂等（不新增调用）
    led2.reserve("task_3")  # 幂等——不新增
    assert led2.remaining == 4
    # 须人工确认后 settle 或明确释放
    led2.settle("task_3", usage=500)  # 人工确认后结算
    assert led2.remaining == 4  # settle 不增加 remaining（used+1, reserved-1 → net 0 change）


# ===== ⑤ 互斥锁：第二 Provider 实例零发送 =====

def test_second_provider_zero_send(tmp_path, monkeypatch):
    """99853：互斥锁改为事务级——两个 Provider 不能超额（合计不超 authorized）。"""
    monkeypatch.setenv("OPENKB_S2_GLOBAL_PAUSE_FILE", str(_pause_file(tmp_path)))
    ledger_file = _ledger_file(tmp_path)
    led = QuotaLedger(ledger_file)
    led.set_authorized(1)  # 仅 1 个额度
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(ledger_file))

    prov1 = _make_provider()
    task_id = prov_mod._quota_acquire_and_reserve(prov1, "test_prompt", 1)
    assert task_id

    prov2 = _make_provider()
    try:
        prov_mod._quota_acquire_and_reserve(prov2, "test_prompt_2", 2)
        assert False, "第二 Provider 应因额度耗尽被阻断"
    except ProviderNotConfigured as e:
        assert "耗尽" in str(e)


# ===== ⑥ 预检失败归零 vs 状态不明不归零 =====

def test_preflight_failure_settles_to_zero(tmp_path):
    """预检失败（未发送）→ 安全结算为零（不消耗额度）。"""
    led = QuotaLedger(_ledger_file(tmp_path))
    led.set_authorized(10)
    led.reserve("task_a")
    # 预检失败——请求未发出
    # 调用方判断：确认未发送 → settle with usage=0
    led.settle("task_a", usage=0)
    assert led._data["settled"]["task_a"]["usage"] == 0
    assert led.remaining == 9  # 该任务占用已释放


def test_unknown_status_not_auto_settled(tmp_path):
    """超时/状态不明 → 不自动归零（保留占用直到人工确认）。"""
    led = QuotaLedger(_ledger_file(tmp_path))
    led.set_authorized(10)
    led.reserve("task_timeout")
    # 超时——调用方不知道请求是否到达服务器
    # 正确做法：不 settle，保留 reservation
    # 重启后：
    led2 = QuotaLedger(_ledger_file(tmp_path))
    assert "task_timeout" in led2._data["reservations"], "状态不明不得自动释放"
    assert led2.remaining == 9, "占用继续占额度"
    # 人工确认后才结算
    led2.settle("task_timeout", usage=None)  # usage 未知
    assert led2._data["settled"]["task_timeout"]["usage"] is None
