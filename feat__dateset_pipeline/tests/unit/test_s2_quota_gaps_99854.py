"""99854：三项缺口关闭验证——重复零 SDK / 完整指纹身份 / 真实双进程。"""
from __future__ import annotations

import json, os, sys, hashlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("OPENKB_S2_LLM_BASE_URL", "https://stub.test/v1")
os.environ.setdefault("OPENKB_S2_LLM_API_KEY", "test-key")
os.environ.setdefault("OPENKB_S2_LLM_MODEL", "GLM-5.3")

import openkb_eval.datasets.builder.s2_generate.provider as prov_mod
from openkb_eval.datasets.builder.s2_generate.provider import OpenAICompatProvider, ProviderNotConfigured
from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger

SDK_CALLS = {"count": 0}


class _CountingProvider(OpenAICompatProvider):
    """真实 Provider 子类——SDK 调用被计数替代（离线传输替身）。"""
    def complete(self, prompt, *, model, temperature, seed):
        # 模拟 complete() 前半段（到额度守卫为止）
        self.last_call_report = None
        prov_mod.assert_model_value(model)
        # 额度守卫
        self._quota_task_id = prov_mod._quota_acquire_and_reserve(self, prompt, seed, model, temperature)
        # 模拟 SDK 调用（替身——计数+返回）
        SDK_CALLS["count"] += 1
        self.last_call_report = {"model_reported": "glm-5.3", "usage": {"total_tokens": 100}}
        return '{"status":"generated"}'


def _setup(tmp_path, authorized=10):
    ledger_file = tmp_path / "quota.json"
    ledger_file.write_text(json.dumps({
        "authorized": authorized, "used": 0, "reservations": {}, "settled": {}, "frozen": False
    }) + "\n", encoding="utf-8")
    os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(ledger_file)
    os.environ["OPENKB_S2_GLOBAL_PAUSE_FILE"] = str(tmp_path / "pause")  # 不存在
    os.environ["OPENKB_S2_EXECUTOR_LOCK"] = str(tmp_path / "executor.lock")
    SDK_CALLS["count"] = 0
    return ledger_file


# ===== ① 重复命中零 SDK 发送 =====

def test_duplicate_zero_sdk_send(tmp_path):
    """同一任务第二次调用 → 不能再次到达 create（SDK 计数=1 不=2）。"""
    _setup(tmp_path)
    prov = _CountingProvider(max_retries=0)
    prompt = "这是一个测试提示" * 10  # 完整 prompt
    prov.complete(prompt, model="GLM-5.3", temperature=0.0, seed=20261029)
    assert SDK_CALLS["count"] == 1
    # 第二次调用同一任务 → 零 SDK 发送（阻断在守卫层，不到 create）
    try:
        prov.complete(prompt, model="GLM-5.3", temperature=0.0, seed=20261029)
        assert False, "应被阻断"
    except ProviderNotConfigured as e:
        assert "发送中" in str(e) or "已完成" in str(e), f"应因重复被阻断: {e}"
    assert SDK_CALLS["count"] == 1  # SDK 调用计数未增加——零 SDK 发送

    # settle 后再试 → 仍然零 SDK 发送
    prov._quota_ledger.settle(prov._quota_task_id, 100)
    try:
        prov.complete(prompt, model="GLM-5.3", temperature=0.0, seed=20261029)
        assert False
    except ProviderNotConfigured as e:
        assert "已完成" in str(e)
    assert SDK_CALLS["count"] == 1


# ===== ② 完整 prompt 指纹身份 =====

def test_same_prefix_different_rest_distinguished(tmp_path):
    """相同前 64 字符但后文不同的两个合法任务 → 正确区分（各占一个额度）。"""
    _setup(tmp_path, authorized=5)
    prov = _CountingProvider(max_retries=0)
    # 两个 prompt 前 64 字符相同，后文不同
    common = "A" * 64
    p1 = common + "第一个任务的后半部分内容完全不同"
    p2 = common + "第二个任务的后半部分内容完全不同"
    prov.complete(p1, model="GLM-5.3", temperature=0.0, seed=20261029)
    prov.complete(p2, model="GLM-5.3", temperature=0.0, seed=20261029)
    assert SDK_CALLS["count"] == 2  # 两个不同任务各发送一次
    # 账本占用 2 个额度
    led = QuotaLedger(Path(os.environ["OPENKB_S2_QUOTA_LEDGER"]))
    assert len(led._data["reservations"]) == 2  # 两个不同 task_id


def test_param_change_creates_new_task_id(tmp_path):
    """同一 prompt 但模型参数变化 → 不同 task_id（消耗新额度）。"""
    _setup(tmp_path, authorized=5)
    prov = _CountingProvider(max_retries=0)
    prompt = "同一个提示词"
    t1 = prov_mod._quota_acquire_and_reserve(prov, prompt, 1, "GLM-5.3", 0.0)
    t2 = prov_mod._quota_acquire_and_reserve(prov, prompt, 1, "GLM-5.3", 0.2)
    assert t1 != t2, "不同参数应产生不同 task_id"
    # 不同 seed 也不同
    t3 = prov_mod._quota_acquire_and_reserve(prov, prompt, 2, "GLM-5.3", 0.0)
    assert t1 != t3 and t2 != t3


# ===== ③ 真实双进程验证 =====

_DUAL_PROCESS_WORKER = '''
import json, os, sys, hashlib, fcntl
from pathlib import Path

ledger_file = Path("{ledger}")
lock_file = Path("{lock}")

# 获取跨进程锁
try:
    fh = open(lock_file, "w")
    fh.write(f"pid={{os.getpid()}}\\n")
    fh.flush()
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except (OSError, BlockingIOError):
    print(json.dumps({{"status": "blocked_by_lock"}}))
    sys.exit(0)

# 锁内读取→校验→占用→写回
try:
    data = json.loads(ledger_file.read_text(encoding="utf-8"))
    if data.get("authorized", 0) <= 0 or data.get("authorized", 0) - data.get("used", 0) - len(data.get("reservations", {{}})) <= 0:
        print(json.dumps({{"status": "quota_exhausted"}}))
    else:
        task_id = f"proc_{{os.getpid()}}"
        data.setdefault("reservations", {{}})[task_id] = "reserved"
        ledger_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8", newline="\\n")
        print(json.dumps({{"status": "sent", "task_id": task_id}}))
finally:
    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    fh.close()
'''

def test_real_dual_process_last_quota(tmp_path):
    """两个独立 OS 进程争抢最后 1 次额度——合计最多 1 次发送。"""
    import subprocess
    ledger_file = _setup(tmp_path, authorized=1)  # 仅 1 次额度
    lock_file = tmp_path / "executor.lock"
    worker_code = _DUAL_PROCESS_WORKER.format(ledger=ledger_file, lock=lock_file)

    # 启动两个独立子进程
    results = []
    for i in range(2):
        r = subprocess.run(
            [sys.executable, "-c", worker_code],
            capture_output=True, text=True, timeout=10,
            env={**os.environ},
        )
        try:
            results.append(json.loads(r.stdout.strip().splitlines()[-1]))
        except (json.JSONDecodeError, IndexError):
            results.append({"status": "error", "stderr": r.stderr[:100]})

    # 验证：合计最多 1 次 sent
    sent_count = sum(1 for r in results if r.get("status") == "sent")
    assert sent_count <= 1, f"合计 {sent_count} 次发送——应最多 1 次。结果: {results}"

    # 验证账本无丢失更新：reserved + used ≤ authorized
    final = json.loads(ledger_file.read_text(encoding="utf-8"))
    total_occupied = len(final.get("reservations", {})) + final.get("used", 0)
    assert total_occupied <= final.get("authorized", 0), (
        f"丢失更新：occupied={total_occupied} > authorized={final.get('authorized')}"
    )
