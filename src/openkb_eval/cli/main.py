"""命令行入口：`openkb-eval <命令>` / `python -m openkb_eval <命令>`。

子命令按领域拆在 `cli/commands/`，这里只负责注册与分发。
"""
from __future__ import annotations

import argparse
import sys

from .commands import (
    adapter,
    audit,
    capability,
    conformance,
    dataset,
    eval_content,
    extended,
    metrics,
    query,
    report,
    retrieve,
    run,
    snapshot,
)

_AGENT_COMMANDS = ("demo", "demo-real", "check-config", "replay-history")


def _dispatch_agent_command(argv: list[str]) -> None:
    """Route EvalAgent commands through the merged Typer sub-application."""
    from openkb_eval.agent_cli.main import app as agent_app

    agent_app(args=argv, prog_name="openkb-eval")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="openkb-eval", description="OpenKB-Eval 探针侧工具")
    sub = parser.add_subparsers(dest="command", required=True)
    capability.add_parser(sub)
    conformance.add_parser(sub)
    adapter.add_parser(sub)
    query.add_parser(sub)
    retrieve.add_parser(sub)
    # bench 已移除（2026-12-07）：公共基线集数据移出仓库，子命令一并删除。
    # 需要恢复时从 _trash/cleanup-agents-20261207/ 取回 bench.py 并在此注册。
    audit.add_parser(sub)
    metrics.add_parser(sub)
    # 扩展指标内核（移植自本地版的确定性指标）
    extended.add_parser(sub)
    # 智能体组接口（2026-11-21）：快照、子集补测、提案审批、归因、契约
    snapshot.add_parser(sub)
    dataset.add_parser(sub)
    eval_content.add_parser(sub)
    run.add_parser(sub)
    # evolve 子命令已移除（2026-12-07）：进化闭环代码整体移出，当前人工评测用不上
    report.add_parser(sub)
    # EvalAgent commands are dispatched to agent_cli in main(); these entries
    # keep them visible in the unified `openkb-eval --help` output.
    sub.add_parser("demo", help="运行 EvalAgent 五阶段闭环（真实 / Mock）")
    sub.add_parser("demo-real", help="在线模型规划验证")
    sub.add_parser("check-config", help="校验智能体配置与审批名单")
    sub.add_parser("replay-history", help="回放历史 RUN 的感知阶段")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in _AGENT_COMMANDS:
        _dispatch_agent_command(arguments)
        return 0
    args = build_parser().parse_args(arguments)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
