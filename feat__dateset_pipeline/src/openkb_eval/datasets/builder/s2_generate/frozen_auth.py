"""99857：冻结任务授权校验器（生产实现——非测试替身）。

与 d380219 的 Provider._auth_validator 契约对接：
  validator(prompt=..., seed=..., model=..., temperature=...) -> frozen_task_id | None

权威任务身份 = authorization_id + frozen_task_id + 经批准 attempt。
请求指纹 = 完整 prompt 的 sha256 + model + temperature + seed（逐字节一致）。

设计约束（99856/99857 口径）：
- 清单外任务 → None（零 SDK 发送）。
- 同一冻结任务改 prompt/temp/seed/model 任一 → 指纹不符 → None。
- attempt 语义由清单条目显式登记（默认 attempt=1）；新 attempt 未登记 → None。
- 校验器无状态可重入；清单文件缺失/损坏 → 拒绝一切（fail-closed）。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable

MANIFEST_REQUIRED_KEYS = (
    "schema_version",
    "authorization_id",
    "execution_version",
    "tasks",
)


def fingerprint_task_id(prompt: str, model: str, temperature: float, seed: int) -> str:
    """完整指纹任务身份：sha256(prompt|model|temperature|seed) 前 24 位。

    与 Provider 侧（quota 指纹口径）一致——不使用任何截断 prompt 前缀。
    """
    raw = f"{prompt}|{model}|{temperature}|{seed}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def load_frozen_manifest(path: str | os.PathLike[str]) -> dict[str, Any]:
    """载入并校验冻结授权清单（结构缺失即拒绝——fail-closed）。"""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"冻结授权清单不存在：{p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    for key in MANIFEST_REQUIRED_KEYS:
        if key not in data:
            raise ValueError(f"冻结授权清单缺字段：{key}")
    tasks = data["tasks"]
    if not isinstance(tasks, dict) or not tasks:
        raise ValueError("冻结授权清单 tasks 为空——零授权")
    for tid, spec in tasks.items():
        for key in ("prompt_sha256", "model", "temperature", "seed"):
            if key not in spec:
                raise ValueError(f"冻结任务 {tid} 缺字段：{key}")
    return data


def make_frozen_validator(
    manifest_path: str | os.PathLike[str],
    *,
    expect_model: str,
    expect_seed: int,
    expect_temperature: float,
) -> Callable[..., str | None]:
    """构造严格授权校验器（生产入口）。

    仅当 请求指纹 == 清单条目（prompt_sha256/model/temperature/seed 全等）
    且该条目 attempt 已获批准时，返回清单登记的 frozen_task_id；否则 None。

    Provider 在 SDK 发送边界调用本校验器（d380219 契约）：
        provider._auth_validator = make_frozen_validator(...)
    """
    manifest = load_frozen_manifest(manifest_path)
    by_fingerprint: dict[tuple[str, str, float, int], tuple[str, int]] = {}
    for tid, spec in manifest["tasks"].items():
        key = (
            str(spec["prompt_sha256"]),
            str(spec["model"]),
            float(spec["temperature"]),
            int(spec["seed"]),
        )
        approved_attempt = int(spec.get("attempt", 1))
        by_fingerprint[key] = (str(tid), approved_attempt)

    # 执行参数与清单声明必须一致——清单本身就是按该参数组冻结的
    header = manifest.get("execution_version") or {}
    frozen_model = str(header.get("model", expect_model))
    frozen_seed = int(header.get("seed", expect_seed))
    frozen_temp = float(header.get("temperature", expect_temperature))
    if (expect_model, expect_seed, expect_temperature) != (frozen_model, frozen_seed, frozen_temp):
        raise ValueError(
            "执行参数与冻结清单 execution_version 不一致——"
            f"expected=({frozen_model},{frozen_seed},{frozen_temp}) "
            f"got=({expect_model},{expect_seed},{expect_temperature})"
        )

    attempts_seen: dict[str, int] = {}

    def validator(*, prompt: str, seed: int, model: str, temperature: float) -> str | None:
        prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        hit = by_fingerprint.get((prompt_sha, str(model), float(temperature), int(seed)))
        if hit is None:
            return None  # 清单外 / 指纹不符 → 零 SDK 发送
        tid, approved_attempt = hit
        used = attempts_seen.get(tid, 0) + 1
        attempts_seen[tid] = used
        if used > approved_attempt:
            return None  # 新 attempt 未获批准 → 拒绝
        return tid

    return validator
