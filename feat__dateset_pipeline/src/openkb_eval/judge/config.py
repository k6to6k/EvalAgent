"""裁判客户端环境配置；不交互索取密钥，不在异常中输出配置值。"""
from __future__ import annotations
import os
from openkb_eval.judge.client import ChatCompletionsClient, JudgeError


def client_from_environment() -> ChatCompletionsClient:
    key = os.environ.get('OPENKB_EVAL_JUDGE_API_KEY', '')
    if not key:
        raise JudgeError('缺OPENKB_EVAL_JUDGE_API_KEY；真实模式不会回退成模拟模式')
    return ChatCompletionsClient(
        api_key=key,
        base_url=os.environ.get('OPENKB_EVAL_JUDGE_BASE_URL', 'https://model-api-v3.myaifast.com/maiya/v1'),
        model=os.environ.get('OPENKB_EVAL_JUDGE_MODEL', 'deepseek-v4.1-flash'))


def text_mia_options_from_environment() -> dict:
    """供实际适配器的服务端options_factory合并；不接管隔离检查和材料装载。"""
    from openkb_eval.judge.text_mia import TextMiaJudge
    from openkb_eval.metrics.text_mia import TextMiaConfig
    return {'text_mia_config': TextMiaConfig(scoring_method='semantic'),
            'judge_mia': TextMiaJudge(client_from_environment())}
