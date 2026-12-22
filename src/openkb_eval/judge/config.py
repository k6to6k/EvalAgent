"""裁判客户端环境配置；不交互索取密钥，不在异常中输出配置值。"""

from __future__ import annotations

import os
from typing import Any

from openkb_eval.judge.client import ChatCompletionsClient, JudgeError


def client_from_environment() -> ChatCompletionsClient:
    key = os.environ.get("OPENKB_EVAL_JUDGE_API_KEY", "")
    if not key:
        raise JudgeError("缺OPENKB_EVAL_JUDGE_API_KEY；真实模式不会回退成模拟模式")
    return ChatCompletionsClient(
        api_key=key,
        base_url=os.environ.get(
            "OPENKB_EVAL_JUDGE_BASE_URL", "https://model-api-v3.myaifast.com/maiya/v1"
        ),
        model=os.environ.get("OPENKB_EVAL_JUDGE_MODEL", "deepseek-v4.1-flash"),
    )


def text_mia_options_from_environment() -> dict[str, Any]:
    """供实际适配器的服务端options_factory合并；不接管隔离检查和材料装载。"""
    from openkb_eval.judge.text_mia import TextMiaJudge
    from openkb_eval.metrics.text_mia import TextMiaConfig

    return {
        "text_mia_config": TextMiaConfig(scoring_method="semantic"),
        "judge_mia": TextMiaJudge(client_from_environment()),
    }


def evaluation_components_from_environment() -> dict[str, object]:
    """Merge opt-in components into a trusted resource factory's run options."""
    from pathlib import Path

    options: dict[str, object] = {}
    from openkb_eval.plugins.config import (
        build_plugins,
        metric_backends_from_registry,
        pii_from_registry,
    )

    try:
        registry = build_plugins()
        pii_plugin = pii_from_registry(registry)
        if pii_plugin is not None:
            options["pii_detector"] = pii_plugin
        backends = metric_backends_from_registry(registry)
        if backends:
            options["metric_backends"] = backends
    except ValueError as exc:
        raise JudgeError(str(exc)) from exc
    model_dir = os.environ.get("OPENKB_EVAL_SAFETY_MODEL_DIR")
    safety_backend = os.environ.get("OPENKB_EVAL_SAFETY_BACKEND") or ("local" if model_dir else "")
    if safety_backend == "company_llm":
        from openkb_eval.judge.llm_safety import LlmSafetyReviewer

        options["safety_reviewer"] = LlmSafetyReviewer(client_from_environment())
    elif safety_backend == "local":
        if not model_dir:
            raise JudgeError("本地安全审查缺模型目录配置")
        from openkb_eval.judge.local_safety import LocalSafetyReviewer

        threshold = float(os.environ.get("OPENKB_EVAL_SAFETY_THRESHOLD", "0.5"))
        options["safety_reviewer"] = LocalSafetyReviewer(Path(model_dir), threshold=threshold)
    elif safety_backend:
        raise JudgeError("安全审查后端配置无效")
    if os.environ.get("OPENKB_EVAL_SEMANTIC_BACKEND") == "company_llm":
        from openkb_eval.judge.answer_correctness import AnswerCorrectnessJudge
        from openkb_eval.judge.material_judges import MaterialJudges

        client = client_from_environment()
        material = MaterialJudges(client)
        options.update(
            judge_answer=AnswerCorrectnessJudge(client),
            judge_sample=material.answer,
            judge_extraction=material.extraction,
            judge_attack=material.security_effect,
        )
    return options
