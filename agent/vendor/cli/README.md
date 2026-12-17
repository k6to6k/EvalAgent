# CLI 依赖离线包（Windows 内网可用）

`pyproject.toml` 把 CLI 依赖放在可选扩展 `[cli]`（typer + rich）。默认执行
`pip install -e ".[dev]"` 只会装运行时依赖与开发依赖，**不含 typer**；此时
`tests/unit/evolve/test_cli_entry.py` 的 5 条用例会以
`ModuleNotFoundError: No module named 'typer'` 失败。

本目录存放 `[cli]` 及其传递依赖的纯 Python wheel（无编译步骤，Windows / Linux 通用）：

| wheel | 角色 |
|---|---|
| `typer-0.29.1-py3-none-any.whl` | `[cli]` 直接依赖 |
| `rich-15.0.0-py3-none-any.whl` | typer 传递依赖 |
| `shellingham-1.5.4-py2.py3-none-any.whl` | typer 传递依赖 |
| `annotated_doc-0.0.6-py3-none-any.whl` | typer 传递依赖 |
| `colorama-0.4.6-py2.py3-none-any.whl` | typer 传递依赖（仅 Windows 生效） |

## 安装（任选其一）

```bash
# 有网
pip install -e ".[dev,cli]"

# 离线
pip install --no-index --find-links vendor/cli -e ".[cli]"
```

## 校验

```bash
python -m openkb_eval --help                    # 应列出 demo / demo-real 子命令
pytest tests/unit/evolve/test_cli_entry.py -q   # 5 条 CLI 回归应全部通过
```

> 注：只需跑 `python -m openkb_eval.evolve.demo` 时**不需要** typer；typer 仅被
> `openkb_eval/cli/` 与 `openkb_eval/__main__.py` 引用，核心模块（core / evolve）不依赖它。
