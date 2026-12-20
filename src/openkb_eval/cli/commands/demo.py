"""``openkb-eval demo`` 子命令。

只做参数转发：把 CLI 参数原样交给 ``evolve.demo.main(argv)``，不在本文件实现任何业务逻辑。
退出码沿用 ``evolve.demo`` 的契约：0 正常收敛 / 2 流程失败或配置错误 / 3 预算耗尽。
"""

from __future__ import annotations

import typer

from openkb_eval.evolve import demo as demo_module


def demo(
    scenario: str = typer.Option(
        None, "--scenario", help="场景 YAML 路径（默认 fixtures/scenario_cross_domain_recall.yaml）"
    ),
    rules: str = typer.Option(
        None, "--rules", help="规则 YAML 路径（默认 config/rules/example_rules.yaml）"
    ),
    run_id: str = typer.Option("RUN-MOCK-0001", "--run-id", help="运行标识"),
    llm_call_limit: int = typer.Option(0, "--llm-call-limit", help="本循环 LLM 调用上限（0=不限）"),
    as_json: bool = typer.Option(False, "--json", help="追加输出完整运行记录 JSON"),
) -> None:
    """运行一次 EvalAgent 五阶段 Mock 闭环（不调用真实模型与探针）。"""
    argv: list[str] = ["--run-id", run_id, "--llm-call-limit", str(llm_call_limit)]
    if scenario:
        argv += ["--scenario", scenario]
    if rules:
        argv += ["--rules", rules]
    if as_json:
        argv.append("--json")

    raise typer.Exit(code=demo_module.main(argv))
