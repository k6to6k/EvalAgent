"""S2 生成 Provider 接口：LLMProvider Protocol + FakeProvider + 真实模型入口。

- LLMProvider：最小 Protocol（complete(prompt, model, temperature, seed) -> str），
  与选型方案 §3.2「S2 的模型调用封装成 LLMProvider 接口」对齐；
  pipeline_version 由生成编排统一记录模型名/版本/温度/种子。
- FakeProvider：确定性测试替身，不联网、不调用真实模型；其输出一律是
  测试产出，禁止标记为真实模型结果。
- OpenAICompatProvider：兼容工程既有 judge extra（openai SDK）的真实模型入口，
  凭据全部来自环境变量，代码与仓库不落任何凭据；本轮未调用。
  调用防护（需求 83952【3】）：显式超时、SDK 重试可配置（默认 MAX_RETRIES=1
  仅适用于直接构造本类的场景）、不静默降级（未配置/超时/异常一律抛错，由编排层
  记 PROVIDER_ERROR）；每次调用后经 last_call_report 暴露用量与服务端返回的
  model 标识（区分配置声明与实际返回）。
  97190-④口径修正：**授权执行路径均已强制 max_retries=0**——run_batch 编排
  （pack_runner）构造 Provider 时固定传 max_retries=0（96230 起），trial 入口
  使用 TRIAL_SDK_MAX_RETRIES=0；两者实际 HTTP 请求上限 = max_calls（不开发
  HTTP 计数框架，以构造期强制替代）。本类默认值 MAX_RETRIES=1 保留给直接构造
  场景，编排路径不受影响。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import weakref
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, cast

from openkb_eval.datasets.builder.s2_generate.config import (
    current_profile,
    profile_var,
)
from openkb_eval.datasets.builder.s2_generate.config import (
    getenv as profile_getenv,
)
from openkb_eval.datasets.builder.s2_generate.prompts import extract_evidence_docs

#: 输出上限参数白名单（与 budget.py 一致；网关接受性未验证，不试探）
OUTPUT_LIMIT_PARAMS = frozenset({"max_tokens", "max_completion_tokens"})

FAKE_PROVIDER_MODEL_NAME = "fake-provider"
FAKE_PROVIDER_MODEL_VERSION = "0.1.0-test-only"

#: 真实 Provider 的环境变量约定（不写入任何默认凭据）
ENV_BASE_URL = "OPENKB_S2_LLM_BASE_URL"
ENV_API_KEY = "OPENKB_S2_LLM_API_KEY"
ENV_MODEL_NAME = "OPENKB_S2_LLM_MODEL"
ENV_MODEL_VERSION = "OPENKB_S2_LLM_MODEL_VERSION"
#: 超时（秒）与重试次数（有限重试，不静默降级）
ENV_TIMEOUT_SECONDS = "OPENKB_S2_LLM_TIMEOUT_SECONDS"
#: 97780-①：可选推理强度参数——显式配置时随请求发送并全程留痕（请求/档案/报告）；
#: 未配置时请求与既有完全一致（不发送该键，不试探网关）。取值白名单与 reasoning_effort
#: 通用约定对齐；服务端是否真正生效须由响应侧证据（reasoning_tokens 变化）确认，
#: SDK 能发送 ≠ 服务端已生效——该口径由调用方在批准件中绑定，provider 只负责传递与留痕。
ENV_REASONING_EFFORT = "OPENKB_S2_LLM_REASONING_EFFORT"
REASONING_EFFORT_ALLOWED = frozenset({"low", "medium", "high"})
DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_RETRIES = 1


class ProviderNotConfigured(RuntimeError):
    """真实 Provider 缺少必要配置（环境变量或 SDK）时抛出。"""


class ProviderAuthError(RuntimeError):
    """认证/权限失败（HTTP 401/403 等价错误）：编排层须停止后续调用，不换端点。"""


#: 96230：模型名占位值/配置字段名黑名单——不得作为最终 model 通过执行前检查。
#: 历史缺陷（95959 B22）：pack_runner 以 getattr 缺省字面量 "provider" 作为模型名
#: 发出（OpenAICompatProvider 无 model_name 属性），网关无法解析该模型 → 404。
MODEL_NAME_PLACEHOLDER_DENYLIST = frozenset(
    {"provider", "model", "model_name", "base_url", "api_key"}
)


def assert_model_value(model: str) -> None:
    """模型值守卫（96230）：空值、配置字段名/占位值不得作为最终 model 发出。

    检查以执行配置为准——不限定具体模型名（不硬编码只允许某一模型）；
    任何调用方把 provider/model 等字段名当模型值传入，在此即被拒绝。
    """
    value = (model or "").strip()
    if not value:
        raise ProviderNotConfigured("模型名为空：最终 model 必须来自已绑定的执行配置")
    if value.startswith("<") and value.endswith(">"):
        # 占位符形态（如 "<未配置 OPENKB_S2_LLM_MODEL>"）：构造/dry-run 允许登记，
        # 但不得作为最终 model 发出
        raise ProviderNotConfigured(f"模型名 {value!r} 为占位符，不得作为最终 model 发出")
    if value.lower() in MODEL_NAME_PLACEHOLDER_DENYLIST:
        raise ProviderNotConfigured(
            f"模型名 {value!r} 为配置字段名/占位值，不得作为最终 model 发出"
            "（须使用执行配置中的模型名，如 OPENKB_S2_LLM_MODEL）"
        )


def resolve_model_name() -> str:
    """从执行配置解析最终模型名（唯一来源：profile 感知的环境变量）。

    96230：缺失即抛 ProviderNotConfigured——不返回占位值、不使用 getattr
    缺省字面量；解析值经 assert_model_value 守卫（执行前检查）。
    """
    model = profile_getenv(ENV_MODEL_NAME)
    if not model:
        raise ProviderNotConfigured(
            f"缺少环境变量：{profile_var(ENV_MODEL_NAME)}（最终 model 必须来自已绑定的执行配置）"
        )
    assert_model_value(model)
    return model


class LLMProvider(Protocol):
    """S2 候选生成模型的最小接口（可插拔）。"""

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
        """给定 Prompt 与采样参数，返回模型的原始文本输出。"""
        ...  # pragma: no cover


# ===== 99849：真实入口额度守卫（provider 层发送前防线）=====

#: 全局暂停文件（存在即冻结一切发送——由用户/事故响应创建/清除）
GLOBAL_PAUSE_FILE = Path(os.environ.get("OPENKB_S2_GLOBAL_PAUSE_FILE", "/tmp/openkb_s2_model_pause"))

#: 授权账本路径（绑定固定授权身份——不随批次名/输出目录变化）
QUOTA_LEDGER_PATH = Path(
    os.environ.get("OPENKB_S2_QUOTA_LEDGER", str(Path.home() / ".openkb_s2_quota_ledger.json"))
)

#: 进程级互斥锁（同一进程内仅允许一个 Provider 实例发送）
_SEND_MUTEX: threading.Lock | None = None
_SEND_MUTEX_OWNER: weakref.ref | None = None


def _quota_enforce_authorization(
    provider_instance: object, prompt: str, seed: int,
    model: str, temperature: float,
) -> str:
    """99856：发送边界授权校验——权威任务身份 + 请求指纹 + 额度事务。

    权威任务身份 = authorization_id + frozen_task_id + 经批准 attempt。
    请求指纹 = 完整 prompt sha256 + model + temperature + seed。
    Provider 调用执行器提供的授权校验器（provider._auth_validator）——
    校验器返回批准的 task_id（权威身份），或 raise/None 表示拒绝。

    缺校验器/缺授权/指纹不符/参数变化/新 attempt 未批准 → 零 SDK 发送。
    不能因参数变化自动成为获准新任务（99856 明确要求）。
    """
    # ① 全局暂停
    _pause = Path(os.environ.get("OPENKB_S2_GLOBAL_PAUSE_FILE", str(GLOBAL_PAUSE_FILE)))
    if _pause.exists():
        raise ProviderNotConfigured(f"全局模型请求暂停令生效中（{_pause}）")

    # ② 授权校验器必须存在——缺校验器=零发送（不允许漏接）
    validator = getattr(provider_instance, "_auth_validator", None)
    if validator is None:
        raise ProviderNotConfigured(
            "授权校验器缺失（Provider._auth_validator=None）——"
            "执行器必须提供授权校验器（authorization_id + frozen_task_id + attempt）；"
            "缺校验器零 SDK 发送"
        )

    # ③ 调用校验器——返回批准的权威 task_id 或 None
    try:
        result = validator(prompt=prompt, seed=seed, model=model, temperature=temperature)
    except Exception as exc:
        raise ProviderNotConfigured(f"授权校验器拒绝：{exc}") from exc
    if not result or not isinstance(result, str) or not result.strip():
        raise ProviderNotConfigured(
            "授权校验器未返回批准的任务身份——零 SDK 发送"
        )
    task_id = result.strip()

    # ④ 额度事务（锁内读取→校验→占用→写回）
    return _quota_reserve_by_task_id(provider_instance, task_id)


def _quota_reserve_by_task_id(provider_instance: object, task_id: str) -> str:
    """99856：按权威 task_id 执行额度事务（锁内读取→校验→占用→写回）。"""
    import fcntl
    ledger = getattr(provider_instance, "_quota_ledger", None)
    if ledger is None:
        raise ProviderNotConfigured("授权账本缺失")

    lock_path = Path(os.environ.get("OPENKB_S2_EXECUTOR_LOCK", "/tmp/openkb_s2_executor.lock"))
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    _lock_fh = None
    try:
        _lock_fh = open(lock_path, "w")
        _lock_fh.write(f"pid={os.getpid()}|task={task_id}\n")
        _lock_fh.flush()
        fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError, ImportError):
        if _lock_fh:
            _lock_fh.close()
        raise ProviderNotConfigured(f"跨进程互斥锁被持有或 fcntl 不可用")

    try:
        ledger.reload()
        if ledger.frozen:
            raise ProviderNotConfigured("授权账本已冻结")
        if ledger._data.get("authorized", 0) <= 0:
            raise ProviderNotConfigured("授权额度未设置")
        # 重复命中 → 零 SDK 发送
        if task_id in ledger._data.get("settled", {}):
            raise ProviderNotConfigured(f"任务 {task_id} 已完成——重复调用零 SDK 发送")
        if task_id in ledger._data.get("reservations", {}):
            raise ProviderNotConfigured(f"任务 {task_id} 发送中/未知——拒绝并保持暂停")
        if ledger.remaining <= 0:
            raise ProviderNotConfigured("授权额度已耗尽")
        from datetime import datetime as _dt, timezone as _tz
        ledger._data.setdefault("reservations", {})[task_id] = _dt.now(_tz.utc).isoformat()
        ledger._save()
        return task_id
    finally:
        if _lock_fh:
            try:
                fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            _lock_fh.close()


# 99854 旧入口保留（兼容既有测试——生产应使用 _quota_enforce_authorization）
def _quota_acquire_and_reserve(
    provider_instance: object, prompt: str, seed: int,
    model: str = "", temperature: float = 0.0,
) -> str:
    """99854：SDK 发送前完整额度事务——锁内读取→校验→占用→写回。

    task_id = sha256(完整 prompt + model + temperature + seed)——不用截断。
    相同前 64 字符但后文不同的两个合法任务 → 不同 task_id（正确区分）。
    同一任务参数变化 → 不同 task_id → 消耗新额度（非同一任务——拒绝需外层冻结任务清单）。

    重复命中处理（99854-①）：
    - 已 settled（上次调用完成）→ 零 SDK 发送（直接阻断，不只"不新增占用"）。
    - 已 reserved（上次发送中/未知）→ 零 SDK 发送（拒绝并保持暂停，禁止自动重发）。
    """
    import fcntl
    _pause = Path(os.environ.get("OPENKB_S2_GLOBAL_PAUSE_FILE", str(GLOBAL_PAUSE_FILE)))
    if _pause.exists():
        raise ProviderNotConfigured(f"全局模型请求暂停令生效中（{_pause}）")

    ledger = getattr(provider_instance, "_quota_ledger", None)
    if ledger is None:
        raise ProviderNotConfigured("授权账本缺失")

    # 99854-②：完整 prompt 指纹 + 模型参数（非截断）
    task_id = hashlib.sha256(
        f"{prompt}|{model}|{temperature}|{seed}".encode("utf-8")
    ).hexdigest()[:24]

    lock_path = Path(os.environ.get("OPENKB_S2_EXECUTOR_LOCK", "/tmp/openkb_s2_executor.lock"))
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    _lock_fh = None
    try:
        _lock_fh = open(lock_path, "w")
        _lock_fh.write(f"pid={os.getpid()}|task={task_id}\n")
        _lock_fh.flush()
        fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError, ImportError):
        if _lock_fh:
            _lock_fh.close()
        raise ProviderNotConfigured(f"跨进程互斥锁被持有或 fcntl 不可用（{lock_path}）")

    try:
        ledger.reload()
        if ledger.frozen:
            raise ProviderNotConfigured(f"授权账本已冻结——不发送")
        if ledger._data.get("authorized", 0) <= 0:
            raise ProviderNotConfigured("授权额度未设置（authorized=0）")

        # 99854-①：重复命中 → 零 SDK 发送（不只幂等——直接阻断）
        if task_id in ledger._data.get("settled", {}):
            raise ProviderNotConfigured(
                f"任务 {task_id} 已完成（settled）——重复调用零 SDK 发送；"
                "须通过独立 attempt 获得新授权，不能自动重发"
            )
        if task_id in ledger._data.get("reservations", {}):
            raise ProviderNotConfigured(
                f"任务 {task_id} 发送中/状态未知（reserved）——拒绝并保持暂停；"
                "禁止自动重发；须人工确认后 settle 或明确释放"
            )

        if ledger.remaining <= 0:
            raise ProviderNotConfigured(
                f"授权额度已耗尽（authorized={ledger._data['authorized']}, used={ledger._data['used']}）"
            )
        from datetime import datetime as _dt, timezone as _tz
        ledger._data.setdefault("reservations", {})[task_id] = _dt.now(_tz.utc).isoformat()
        ledger._save()
        return task_id
    finally:
        if _lock_fh:
            try:
                fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            _lock_fh.close()


def _acquire_cross_process_lock(provider_instance: object) -> None:
    """99850：跨进程文件锁——同授权身份的第二进程零发送。

    实现：fcntl.flock 独占锁文件。进程崩溃→OS 自动释放锁（与额度占用分别
    处理——锁释放不自动释放额度占用）。
    同一 Provider 实例重复调用幂等（已持有锁→跳过重获取）。
    """
    # 同一实例已持有锁 → 幂等跳过（不重复 flock）
    if "_executor_lock_fh" in provider_instance.__dict__:
        return
    import fcntl
    lock_path = Path(os.environ.get("OPENKB_S2_EXECUTOR_LOCK", "/tmp/openkb_s2_executor.lock"))
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        _lock_fh = open(lock_path, "w")
        _lock_fh.write(f"pid={os.getpid()}\n")
        _lock_fh.flush()
        fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # 成功获取——本进程为当前唯一执行器
        provider_instance.__dict__["_executor_lock_fh"] = _lock_fh
    except (OSError, BlockingIOError):
        raise ProviderNotConfigured(
            f"跨进程互斥锁被持有（{lock_path}）——另一执行器进程已在运行，"
            "第二进程零发送（单执行器策略；进程崩溃后 OS 自动释放锁）"
        )


class FakeMode(str, Enum):
    """FakeProvider 的行为模式（覆盖联调所需全部失败路径）。"""

    OK = "ok"  # 正常出题（确定性）
    CANNOT_GENERATE = "cannot_generate"  # 材料不足，明确拒绝出题
    INVALID_JSON = "invalid_json"  # 返回非法 JSON
    REFERENCE_BROKEN = "reference_broken"  # 引用不存在的 doc_id
    DUPLICATE = "duplicate"  # 多次调用返回同一题面（测试批内精确去重）
    FACTS_BROKEN = "facts_broken"  # 答案要点证据依据非法（测试 FACTS_VALIDATION_FAILED）


def _first_complete_sentence(text: str) -> str:
    """取证据原文的首个完整句子（避免机械截断前 N 字符）。"""
    for sep in ("。", ". ", "\n"):
        index = text.find(sep)
        if index > 0:
            return text[: index + len(sep)].strip()
    return text.strip()


class FakeProvider:
    """确定性假模型：解析 Prompt 中的证据行，生成结构合法的响应。

    ⚠️ 测试替身：输出仅为驱动闭环联调，不代表任何真实模型能力；
    由其产出的候选一律标记 run_mode=fake_provider。
    题面基于证据内容本身出题（不含内部 doc_id，独立可理解）；span 取证据
    原文首个完整句子，不做机械前 N 字符截断。
    """

    def __init__(self, mode: FakeMode = FakeMode.OK) -> None:
        self.mode = mode
        self.call_count = 0
        self.last_call_report: dict[str, object] | None = None

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
        self.call_count += 1
        started = time.monotonic()
        docs = extract_evidence_docs(prompt)
        if not docs:
            self.last_call_report = {
                "model_configured": model,
                "model_reported": FAKE_PROVIDER_MODEL_NAME,
                "usage": None,
                "latency_ms": int((time.monotonic() - started) * 1000),
            }
            return json.dumps(
                {"status": "cannot_generate", "reason": "Prompt 中未找到证据文档"},
                ensure_ascii=False,
            )
        doc_id, text = docs[0]
        span = _first_complete_sentence(text) or text
        topic = (span[:40] or text[:40]).strip()
        raw = self._respond(doc_id, span, topic)
        self.last_call_report = {
            "model_configured": model,
            "model_reported": FAKE_PROVIDER_MODEL_NAME,
            "usage": {
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
            },
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
        return raw

    def _respond(self, doc_id: str, span: str, topic: str) -> str:
        if self.mode is FakeMode.CANNOT_GENERATE:
            return json.dumps(
                {"status": "cannot_generate", "reason": "证据材料不足，无法构造高质量单跳题"},
                ensure_ascii=False,
            )
        if self.mode is FakeMode.INVALID_JSON:
            return "<<这不是合法 JSON>>"
        if self.mode is FakeMode.REFERENCE_BROKEN:
            payload = _generation_payload(
                question=f"关于「{topic}」的规定适用于哪个范围？（假模型测试产出）",
                doc_id="doc-not-exist",
                span=span,
                grade=3,
            )
            return json.dumps(payload, ensure_ascii=False)
        if self.mode is FakeMode.DUPLICATE:
            # 忽略 prompt 差异，固定题面 → 触发批内精确去重
            payload = _generation_payload(
                question="两篇文档共同描述的核心规则是什么？（假模型重复题测试）",
                doc_id=doc_id,
                span=span,
                grade=3,
            )
            return json.dumps(payload, ensure_ascii=False)
        if self.mode is FakeMode.FACTS_BROKEN:
            # 要点依据非法：引用不存在的 doc（触发 FACTS_VALIDATION_FAILED）
            payload = _generation_payload(
                question=f"「{topic}」所涉事项的具体规定是什么？（假模型测试产出）",
                doc_id=doc_id,
                span=span,
                grade=3,
                facts_doc_id="doc-not-exist",
                facts_span=span,
            )
            return json.dumps(payload, ensure_ascii=False)
        # OK：基于证据内容出题（题面含证据首句关键词保证批内可区分，
        # 不含内部 doc_id——独立可理解）；要点依据取自证据原文
        payload = _generation_payload(
            question=f"「{topic}」所涉事项的具体规定是什么？（假模型测试产出，非真实模型结果）",
            doc_id=doc_id,
            span=span,
            grade=3,
        )
        return json.dumps(payload, ensure_ascii=False)


def _generation_payload(
    question: str,
    doc_id: str,
    span: str,
    grade: int,
    *,
    facts_doc_id: str | None = None,
    facts_span: str | None = None,
    extra_evidence: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """构造生成响应；facts_* 注入非法要点依据；extra_evidence 演示分级回归样例。"""
    basis_doc = facts_doc_id or doc_id
    basis_span = facts_span or span
    evidence: list[dict[str, object]] = [{"doc_id": doc_id, "span": span, "grade": grade}]
    if extra_evidence:
        evidence.extend(extra_evidence)
    return {
        "status": "generated",
        "question": question,
        "paraphrases": [
            f"{question[:10]}……换句话说是什么？",
            f"换个说法：{question[:14]}",
        ],
        "evidence": evidence,
        "difficulty": "easy",
        "answer_points": [
            {
                "point": f"要点：证据片段「{basis_span[:24]}」所述事项的规定内容（假模型草案要点）",
                "doc_id": basis_doc,
                "span": basis_span,
            },
            {
                "point": f"补充要点：上述规定的适用范围以 {basis_doc} 的原文为准（假模型草案要点）",
                "doc_id": basis_doc,
                "span": basis_span,
            },
        ],
    }


class OpenAICompatProvider:
    """OpenAI 兼容接口的真实模型入口（本轮未调用，不含任何凭据）。

    需要提供的环境变量（缺失时抛 ProviderNotConfigured，不静默降级）：
    - OPENKB_S2_LLM_BASE_URL：兼容端点地址（如内网 vLLM/网关）；
    - OPENKB_S2_LLM_API_KEY：访问密钥（仅放环境变量，禁止入库入码、禁止打印）；
    - OPENKB_S2_LLM_MODEL：模型名（配置声明，进入 pipeline_version）；
    - OPENKB_S2_LLM_MODEL_VERSION：模型版本（配置声明）；
    - OPENKB_S2_LLM_TIMEOUT_SECONDS：单次调用超时（可选，默认 120 秒）。

    输出上限（需求 84736）：仅当环境显式提供 OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM
    （白名单 max_tokens / max_completion_tokens）与 OPENKB_S2_LLM_REQUEST_MAX_TOKENS
    时才随请求发送同名参数；**不自动向网关试探**。请求发送值与预算预留值来自
    同一 REQUEST_MAX_TOKENS 配置（同源）。

    调用防护：超时显式生效；SDK 重试次数 max_retries（默认 MAX_RETRIES=1，
    **授权执行路径不取默认**——run_batch 编排与 trial 入口均强制传 0，
    97190-④：实际 HTTP 请求上限 = max_calls）；任何异常原样上抛
    （由编排层逐条记 PROVIDER_ERROR，不降级、不吞错）。每次调用后可读
    last_call_report：{model_configured（配置声明）, model_reported（服务端
    response.model 实际返回）, usage（tokens 用量）, latency_ms}；
    98802 起 complete() 开始即清空该属性——调用失败后保持 None，不残留
    上一次成功调用的旧报告（异常路径读取方据此不参与身份核对）。

    数据使用规范（选型方案 §3.2 硬约束）：track=PRIVATE 语料——包括合成联调
    语料，轨归属以 S1 声明为准不擅自改变——只能喂给本地/内网部署端点；
    仅 PUBLIC 基线语料允许云 API。
    """

    def __init__(
        self,
        max_retries: int = MAX_RETRIES,
        output_limit_param: str | None = None,
        request_max_tokens: int | None = None,
    ) -> None:
        """output_limit_param 仅接受白名单值；两参数须同时提供或同时缺省。"""
        if (output_limit_param is None) != (request_max_tokens is None):
            raise ProviderNotConfigured(
                "output_limit_param 与 request_max_tokens 必须同时提供或同时缺省"
            )
        if output_limit_param is not None and output_limit_param not in OUTPUT_LIMIT_PARAMS:
            raise ProviderNotConfigured(f"output_limit_param 仅支持 {sorted(OUTPUT_LIMIT_PARAMS)}")
        self.output_limit_param = output_limit_param
        self.request_max_tokens = request_max_tokens
        """max_retries：SDK 自动重试次数（默认 MAX_RETRIES=1，仅直接构造场景）。

        注意：编排层 max_calls 限制的是 complete() 调用次数，不含 SDK 自动重试
        产生的实际 HTTP 请求——重试开启时实际请求数上限 = max_calls × (1+max_retries)。
        97190-④核验结论：授权执行路径无需调用方显式传 0——run_batch 编排
        （pack_runner 构造 Provider 固定 max_retries=0）与 trial 入口
        （TRIAL_SDK_MAX_RETRIES=0）均已强制关闭自动重试，实际请求数 = max_calls。
        """
        self.max_retries = max_retries
        self.last_call_report: dict[str, object] | None = None
        self.call_count = 0
        # 99850：构造时自动加载授权账本（统一路径，不依赖外层脚本手写绑定）。
        # 测试环境通过 OPENKB_S2_QUOTA_LEDGER 指向测试账本文件（显式注入替身）。
        self._quota_ledger = self._load_quota_ledger()

    @staticmethod
    def _load_quota_ledger():
        """99850：从固定路径加载授权账本。文件不存在→空账本（authorized=0，
        一切发送被拒绝）——不允许'无账本直接通过'。
        路径每次从环境变量读取（不缓存模块级常量）——测试可通过 env 切换替身。"""
        from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger
        path = Path(os.environ.get("OPENKB_S2_QUOTA_LEDGER", str(Path.home() / ".openkb_s2_quota_ledger.json")))
        return QuotaLedger(path)

    @staticmethod
    def _required_env() -> tuple[str, str, str]:
        base_url = profile_getenv(ENV_BASE_URL)
        api_key = profile_getenv(ENV_API_KEY)
        model = profile_getenv(ENV_MODEL_NAME)
        return base_url, api_key, model

    @classmethod
    def check_configured(cls) -> None:
        """预检配置；缺失即抛 ProviderNotConfigured（消息只列变量名，不含值）。

        Profile 模式（OPENKB_S2_LLM_PROFILE 已设置）下仅认 profile 变量，
        不继承任何扁平变量——换模型不得静默沿用其它模型的端点/密钥/限制。
        """
        base_url, api_key, model = cls._required_env()
        missing = [
            profile_var(name)
            for name, value in (
                (ENV_BASE_URL, base_url),
                (ENV_API_KEY, api_key),
                (ENV_MODEL_NAME, model),
            )
            if not value
        ]
        if missing:
            hint = ""
            if current_profile():
                hint = (
                    f"（当前 OPENKB_S2_LLM_PROFILE={current_profile()}，"
                    "仅读取 OPENKB_S2_LLM__<profile>__* 变量，不继承扁平配置）"
                )
            raise ProviderNotConfigured(
                f"缺少环境变量：{' / '.join(missing)}（密钥只放环境变量，勿在聊天中粘贴）{hint}"
            )

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
        # 98802：调用开始即清空上次报告——任何抛错路径（前置校验/超时配置/SDK
        # 导入/SDK 调用上抛）离开后 last_call_report 均为 None，不残留同一实例上
        # 一次成功调用的旧报告；读取方据此区分「本次无已完成响应」（如 pack_runner
        # 身份守卫对 None 走 __skip__，异常路径不参与身份核对）。成功返回后为本次
        # 响应的新报告（覆盖语义不变）。
        self.last_call_report = None
        # 96230：最后一道守卫——占位值/字段名不得到达 SDK 请求
        assert_model_value(model)
        self.check_configured()
        base_url, api_key, _ = self._required_env()
        try:
            timeout_s = float(profile_getenv(ENV_TIMEOUT_SECONDS) or DEFAULT_TIMEOUT_SECONDS)
        except ValueError as exc:
            raise ProviderNotConfigured(f"{profile_var(ENV_TIMEOUT_SECONDS)} 不是合法数字") from exc
        if timeout_s <= 0:
            raise ProviderNotConfigured(f"{profile_var(ENV_TIMEOUT_SECONDS)} 必须为正数")
        try:
            from openai import OpenAI  # judge extra（pyproject 可选依赖）
        except ImportError as exc:  # pragma: no cover - 环境相关
            raise ProviderNotConfigured("未安装 openai SDK（pip install '.[judge]'）") from exc

        client = OpenAI(
            base_url=base_url, api_key=api_key, timeout=timeout_s, max_retries=self.max_retries
        )
        started = time.monotonic()
        self.call_count += 1
        # 输出上限随请求发送（与预算预留同源；未配置两参数时不发送，不试探网关）
        # 动态输出上限参数（键名白名单受 budget.OUTPUT_LIMIT_PARAMS 约束）
        output_limit: dict[str, Any] = {}
        if self.output_limit_param is not None and self.request_max_tokens is not None:
            output_limit[self.output_limit_param] = self.request_max_tokens
        # 97780-①：可选 reasoning_effort——显式配置（env 非空且在白名单）时随请求发送；
        # 显式配置但取值非法 → ProviderNotConfigured（fail-fast，不偷偷丢参数回退旧请求）；
        # 未配置 → 请求体与既有完全一致（不新增键）。
        reasoning_effort_raw = profile_getenv(ENV_REASONING_EFFORT) or ""
        reasoning_effort = reasoning_effort_raw.strip()
        if reasoning_effort and reasoning_effort not in REASONING_EFFORT_ALLOWED:
            raise ProviderNotConfigured(
                f"{profile_var(ENV_REASONING_EFFORT)}={reasoning_effort!r} 非法——"
                f"仅接受 {sorted(REASONING_EFFORT_ALLOWED)}（显式配置失败不回退不带参数的旧请求）"
            )
        extra_params: dict[str, Any] = {}
        if reasoning_effort:
            extra_params["reasoning_effort"] = reasoning_effort
        # 99856：发送边界授权校验——authorization_id + frozen_task_id + attempt +
        # 完整 prompt 指纹 + 模型参数摘要。缺校验器/缺授权/指纹不符 → 零 SDK 发送。
        # task_id 来自校验器返回的权威身份（非自动派生 hash）。
        self._quota_task_id = _quota_enforce_authorization(self, prompt, seed, model, temperature)
        response = client.chat.completions.create(
            model=model,
            temperature=temperature,
            seed=seed,
            messages=[{"role": "user", "content": prompt}],
            **output_limit,
            **extra_params,
        )
        content = response.choices[0].message.content
        message = response.choices[0].message
        usage = getattr(response, "usage", None)
        # 97217-②：响应形态证据面——SDK 消息对象除 content 外的附加字段
        # （reasoning_content/等效字段、tool_calls 等）与 usage 细分
        # （completion_tokens_details）此前未保存：finish=length 而 content 极短时
        # 无法区分「completion 计数含哪些部分」。现全部留痕（存在性+长度+sha+
        # 截断预览；reasoning 全文不入 provider_calls，受控审计按需从网关侧取）。
        extra: dict[str, object] = {}
        try:
            for k, v in (getattr(message, "model_extra", None) or {}).items():
                # 97218-④：附加字段可能含私有内容——公开面仅允许存在性/长度/
                # 摘要（sha256）；不落预览或原文（受控取证按需走网关侧）
                if isinstance(v, str) and v:
                    extra[k] = {
                        "present": True,
                        "len": len(v),
                        "sha256": hashlib.sha256(v.encode()).hexdigest(),
                    }
                else:
                    extra[k] = {"present": bool(v)}
        except Exception:  # noqa: BLE001（形态留痕尽力而为，不影响主路径）
            extra = {"_note": "message.model_extra 不可读"}
        tool_calls = getattr(message, "tool_calls", None)
        details = getattr(usage, "completion_tokens_details", None) if usage is not None else None
        self.last_call_report = {
            # 配置声明 vs 服务实际返回：两者分开记录，不混用
            "model_configured": model,
            "model_reported": getattr(response, "model", None),
            "request_params": {
                "temperature": temperature,
                "seed": seed,
                **output_limit,
                # 97780-①：参数留痕——配置即随最终 SDK 请求发送（未配置不出现该键）
                **extra_params,
            },
            "finish_reason": (
                getattr(response.choices[0], "finish_reason", None) if response.choices else None
            ),
            "usage": (
                {
                    "prompt_tokens": getattr(usage, "prompt_tokens", None),
                    "completion_tokens": getattr(usage, "completion_tokens", None),
                    "total_tokens": getattr(usage, "total_tokens", None),
                    "completion_tokens_details": (
                        dict(details)
                        if isinstance(details, dict)
                        else (repr(details) if details else None)
                    ),
                }
                if usage is not None
                else None
            ),
            # 97217-②：响应身份与形态（request_id / 附加字段 / tool_calls）
            "response_id": getattr(response, "id", None),
            "message_extra_fields": extra or None,
            "tool_calls_present": bool(tool_calls),
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
        if content is None:
            raise ProviderNotConfigured("模型返回空内容（不静默降级）")
        # SDK 返回标注为 Any；此处运行时必为 str，显式收窄不改变行为
        return cast("str", content)


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "MODEL_NAME_PLACEHOLDER_DENYLIST",
    "OUTPUT_LIMIT_PARAMS",
    "ENV_API_KEY",
    "ENV_BASE_URL",
    "ENV_MODEL_NAME",
    "ENV_MODEL_VERSION",
    "ENV_TIMEOUT_SECONDS",
    "ENV_REASONING_EFFORT",
    "REASONING_EFFORT_ALLOWED",
    "FAKE_PROVIDER_MODEL_NAME",
    "FAKE_PROVIDER_MODEL_VERSION",
    "FakeMode",
    "FakeProvider",
    "LLMProvider",
    "MAX_RETRIES",
    "OpenAICompatProvider",
    "ProviderNotConfigured",
    "assert_model_value",
    "resolve_model_name",
]
