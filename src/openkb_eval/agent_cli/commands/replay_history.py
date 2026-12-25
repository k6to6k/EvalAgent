"""离线回放 RUN 归档的感知阶段。"""

import json
from pathlib import Path

import typer

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.history_run import read_history_run, replay_run_history
from openkb_eval.evolve.rules import load_ruleset


def replay_history(
    archives: list[Path] = typer.Argument(..., help="历史 RUN 或指标批次 JSON"),
    rules: Path = typer.Option(..., "--rules", help="感知规则 YAML"),
    metric_ids: list[str] = typer.Option([], "--metric-id", help="只回放指定指标，可重复"),
) -> None:
    """读取归档，输出指标转换证据与 PerceptionResult。"""
    try:
        runs = [read_history_run(path) for path in archives]
        result = replay_run_history(runs, load_ruleset(rules), metric_ids=metric_ids)
    except ConfigError as exc:
        typer.echo(f"{exc.error_code} {exc.message}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
