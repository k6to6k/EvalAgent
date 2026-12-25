"""typer 应用入口(pyproject [project.scripts] 指向此处)。TODO(M1): 骨架占位。

退出码契约(第三方 CI 集成只依赖这四个数字):
0=五项门禁全过 1=指标越阈 2=配置/适配器错误 3=探针不可达
"""

import typer

from openkb_eval.agent_cli.commands.check_config import check_config
from openkb_eval.agent_cli.commands.demo import demo
from openkb_eval.agent_cli.commands.demo_real import demo_real
from openkb_eval.agent_cli.commands.replay_history import replay_history

app = typer.Typer(help="OpenKB-Eval:知识库质量评测工具(骨架期,命令实现中)")
app.command("demo")(demo)
app.command("demo-real")(demo_real)
app.command("check-config")(check_config)
app.command("replay-history")(replay_history)


@app.callback()
def main() -> None:
    """OpenKB-Eval CLI。"""


if __name__ == "__main__":
    app()
