"""99850：测试环境额度守卫配置——显式注入替身账本。

所有测试通过 OPENKB_S2_QUOTA_LEDGER 环境变量指向本 conftest 创建的
测试账本文件（authorized=999999, frozen=false）——这不是生产绕过，
而是离线测试用显式注入替身（99850 要求）。

生产环境不设此环境变量 → Provider 从默认固定路径加载真实账本。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _quota_test_ledger(tmp_path, monkeypatch):
    """为每个测试自动注入替身账本（autouse）。

    - 创建 authorized=999999 的测试账本文件
    - 设置 OPENKB_S2_QUOTA_LEDGER 指向该文件
    - 测试结束后自动清理
    """
    ledger_file = tmp_path / "_test_quota_ledger.json"
    ledger_file.write_text(
        json.dumps({
            "authorized": 999999,
            "used": 0,
            "reservations": {},
            "settled": {},
            "frozen": False,
        }) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(ledger_file))
    # 全局暂停文件（测试默认不存在——需测试暂停时自行创建）
    monkeypatch.setenv("OPENKB_S2_GLOBAL_PAUSE_FILE", str(tmp_path / "_test_pause"))
    # 跨进程锁（测试用独立锁文件）
    monkeypatch.setenv("OPENKB_S2_EXECUTOR_LOCK", str(tmp_path / "_test_executor.lock"))
    # 99856：测试用宽松授权校验器（接受一切合法请求）——
    # 生产环境必须由执行器提供严格校验器（authorization_id + frozen_task_id + attempt）
    import hashlib as _hash
    def _test_validator(*, prompt, seed, model, temperature):
        return _hash.sha256(f"{prompt}|{model}|{temperature}|{seed}".encode()).hexdigest()[:24]
    # Patch Provider 构造后自动绑定测试校验器
    import openkb_eval.datasets.builder.s2_generate.provider as _prov_mod
    _orig_init = _prov_mod.OpenAICompatProvider.__init__
    def _patched_init(self, *args, **kwargs):
        _orig_init(self, *args, **kwargs)
        self._auth_validator = _test_validator
    _prov_mod.OpenAICompatProvider.__init__ = _patched_init
    yield
    _prov_mod.OpenAICompatProvider.__init__ = _orig_init
    # 清理由 monkeypatch 和 tmp_path 自动完成
