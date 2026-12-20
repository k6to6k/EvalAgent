"""``openkb-eval check-config``：启动前校验配置与审批名单。

只读校验，不跑评测、不写库。用于部署前自查与 CI：
- 文件名、YAML 语法、数值/枚举/密钥变量名（由 ``load_agent_settings`` 负责）；
- 变更日志模式是否受支持（``alerting`` 未接入，直接拒绝）；
- 审批人是否满足双人会签；
- 若配置了指标注册表，求解各级清单并校验 T0 无 LLM 依赖。

退出码：0=全部通过；2=配置或校验失败。
"""

from __future__ import annotations

import sys

import typer

from openkb_eval.agent_core.agent_settings import load_agent_settings
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.approval_guard import validate_for_startup
from openkb_eval.evolve.changelog_policy import assert_supported as assert_changelog_mode_supported
from openkb_eval.evolve.t0_solver import resolve_for_settings

EXIT_OK = 0
EXIT_CONFIG_ERROR = 2


def check_config(
    config: str = typer.Option(
        None, "--config", help="Agent 配置文件路径（默认 config/agent.yaml，缺失则用内置默认）"
    ),
) -> None:
    """校验配置文件、审批名单与 T0 指标清单。"""
    raise typer.Exit(code=main(config))


def main(config: str | None = None) -> int:
    try:
        settings = load_agent_settings(config)
    except ConfigError as exc:
        print(f"[CONFIG-ERROR] {exc.message}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    print(f"[OK] 配置加载通过（version={settings.version}）")

    # 与 demo 入口同口径：alerting 的建单链路未接入，部署前自检就该报出来，
    # 而不是等到真正跑起来才在启动期失败。
    try:
        assert_changelog_mode_supported(settings.perception.changelog_mode)
    except ConfigError as exc:
        print(f"[CHANGELOG-ERROR] {exc.message}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    # 「已配置的必须合法」：名单非空就校验两人/异角色；「空名单」只有在会写提案库时
    # 才算错误。只做诊断、不启用进化闭环的环境不该被误报为配置失败。
    writes_proposals = bool((settings.paths.run_db or "").strip())
    if settings.evolution.approvers or writes_proposals:
        try:
            validate_for_startup(settings)
        except ConfigError as exc:
            print(f"[APPROVAL-ERROR] {exc.message}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        names = ", ".join(f"{a.name}({a.role})" for a in settings.evolution.approvers)
        print(f"[OK] 审批人校验通过: {names}")
    else:
        print(
            "[WARN] 未配置审批人且 paths.run_db 为空；跳过审批人校验。"
            "注意：运行时若显式传 --run-db/--proposal-db，仍会要求审批人满足双人会签"
        )

    try:
        resolution = resolve_for_settings(settings)
    except ConfigError as exc:
        print(f"[T0-ERROR] {exc.message}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    if resolution is None:
        print("[WARN] 未配置 perception.registry_path，跳过 T0 清单求解（此时无法运行 T0）")
    else:
        print(
            f"[OK] T0 清单求解通过: {len(resolution.t0_metrics)} 项，"
            f"注册表版本={resolution.registry_version}，指纹={resolution.registry_digest}"
        )
        print(f"     T0 = {list(resolution.t0_metrics)}")

    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - 手工自查入口
    raise SystemExit(main())
