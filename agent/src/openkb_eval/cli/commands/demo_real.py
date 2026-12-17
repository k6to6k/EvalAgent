"""``openkb-eval demo-real`` 子命令：真实 LLM 调用 Planning。

只做参数转发，业务逻辑在 ``evolve.demo_real``。
退出码沿用 ``evolve.demo_real``：0 拿到计划 / 2 流程失败或配置错误 / 3 预算耗尽。
"""

from __future__ import annotations

import typer

from openkb_eval.evolve import demo_real as demo_real_module


def demo_real(
    llm_call_limit: int | None = typer.Option(
        None, "--llm-call-limit", help="本循环 LLM 调用上限；省略时按配置或触发级别默认"
    ),
    as_json: bool = typer.Option(False, "--json", help="追加输出 EvalRecipe JSON"),
    config: str = typer.Option(
        None, "--config", help="Agent 配置文件路径（默认 config/agent.yaml，缺失则用内置默认）"
    ),
    trigger_level: str = typer.Option(
        "T2", "--trigger-level", help="触发级别 T0/T1/T2/T3（决定默认预算；T0 不允许 LLM 调用）"
    ),
) -> None:
    """用真实模型跑一次 Planning，生成 EvalRecipe（需先配置 .env）。"""
    argv: list[str] = []
    if llm_call_limit is not None:
        argv += ["--llm-call-limit", str(llm_call_limit)]
    if config:
        argv += ["--config", config]
    argv += ["--trigger-level", trigger_level]
    if as_json:
        argv.append("--json")
    raise typer.Exit(code=demo_real_module.main(argv))
