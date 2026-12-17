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
        None, "--rules", help="规则 YAML 路径（省略时读配置 perception.rules_path）"
    ),
    run_id: str = typer.Option("RUN-MOCK-0001", "--run-id", help="运行标识"),
    llm_call_limit: int | None = typer.Option(
        None, "--llm-call-limit", help="本循环 LLM 调用上限；省略时按配置或触发级别默认（0=不限）"
    ),
    max_rounds: int = typer.Option(1, "--max-rounds", help="诊断轮数上限"),
    as_json: bool = typer.Option(False, "--json", help="追加输出完整运行记录 JSON"),
    incident_db: str = typer.Option(None, "--incident-db", help="保存 Mock 感知事件的 SQLite 路径"),
    proposal_db: str = typer.Option(None, "--proposal-db", help="保存 Mock 提案及入队事件的 SQLite 路径"),
    run_db: str = typer.Option(None, "--run-db", help="保存 Mock RunLog 和提案的 SQLite 路径"),
    handoff_db: str = typer.Option(None, "--handoff-db", help="SQLite v1.2 五阶段 Mock 验收库"),
    payload_dir: str = typer.Option(None, "--payload-dir", help="v1.2 证据正文目录"),
    writer_wait_ms: int = typer.Option(None, "--writer-wait-ms", help="v1.2 SQLite 写锁等待毫秒数"),
    config: str = typer.Option(
        None, "--config", help="Agent 配置文件路径（默认 config/agent.yaml，缺失则用内置默认）"
    ),
    trigger_level: str = typer.Option(
        "T2", "--trigger-level", help="触发级别 T0/T1/T2/T3（决定默认预算；T0 不启动诊断闭环）"
    ),
    mock: bool = typer.Option(False, "--mock", help="显式使用 Mock 工具/规则/模型（默认真实联调）"),
    online_model: bool = typer.Option(False, "--online-model", help="用内置合成场景验证在线模型（Mock 工具）"),
    replay_run: str | None = typer.Option(None, "--replay-run", help="随包 RUN JSON"),
    replay_questions: str | None = typer.Option(None, "--replay-questions", help="原始题库文件"),
    replay_metric: str | None = typer.Option(None, "--replay-metric", help="回放指标编码"),
    shared: str | None = typer.Option(None, "--shared", help="只读 SQLite v1.3 共享库（真实联调感知输入）"),
    shared_run: str | None = typer.Option(None, "--shared-run", help="共享库 run_code"),
    result_json: str | None = typer.Option(None, "--result-json", help="新建脱敏验证记录"),
) -> None:
    """运行 EvalAgent（默认真实联调；--mock 使用 Mock 闭环，也支持回放/共享库只读感知）。"""
    argv: list[str] = ["--run-id", run_id, "--max-rounds", str(max_rounds)]
    if llm_call_limit is not None:
        argv += ["--llm-call-limit", str(llm_call_limit)]
    if scenario:
        argv += ["--scenario", scenario]
    if rules:
        argv += ["--rules", rules]
    if as_json:
        argv.append("--json")
    if incident_db:
        argv += ["--incident-db", incident_db]
    if proposal_db:
        argv += ["--proposal-db", proposal_db]
    if run_db:
        argv += ["--run-db", run_db]
    if handoff_db:
        argv += ["--handoff-db", handoff_db]
    if payload_dir:
        argv += ["--payload-dir", payload_dir]
    if writer_wait_ms is not None:
        argv += ["--writer-wait-ms", str(writer_wait_ms)]
    if config:
        argv += ["--config", config]
    argv += ["--trigger-level", trigger_level]

    if mock:
        argv.append("--mock")
    if online_model:
        argv.append("--online-model")
    for flag, value in (("--replay-run", replay_run), ("--replay-questions", replay_questions),
                        ("--replay-metric", replay_metric), ("--shared", shared),
                        ("--shared-run", shared_run), ("--result-json", result_json)):
        if value is not None:
            argv += [flag, value]
    raise typer.Exit(code=demo_module.main(argv))
