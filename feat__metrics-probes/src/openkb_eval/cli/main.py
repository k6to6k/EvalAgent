"""评测核心的命令行入口。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated, Any, Literal, NoReturn
from uuid import uuid4

import typer
from rich.console import Console
from rich.table import Table

from openkb_eval.core.registry import default_registry
from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.policy import JUDGE_CALLBACKS
from openkb_eval.engine.resources import ResourceCatalog
from openkb_eval.engine.runner import RunResult, run_batch
from openkb_eval.engine.scheduler import ci_gate, plan_for_level
from openkb_eval.metrics.result_policy import MetricTarget
from openkb_eval.probes.errors import (
    AUTH_FAILED,
    INTERNAL_ERROR,
    INVALID_ARGUMENT,
    PROBE_TIMEOUT,
    RETRIEVAL_FAILED,
    VERSION_MISMATCH,
    ProbeError,
)
from openkb_eval.report.summary import render_markdown
from openkb_eval.version import __version__

app = typer.Typer(no_args_is_help=True, add_completion=False, pretty_exceptions_enable=False)


adapter_app = typer.Typer(no_args_is_help=True)
app.add_typer(adapter_app, name="adapter", help="管理本地资源清单中的适配器。")


def _show_version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool, typer.Option("--version", callback=_show_version, is_eager=True)
    ] = False,
) -> None:
    """通过命令行运行知识库评测并读取结果。

    \f
    Args: version
    Returns: 无返回值，结果写入指定输出或终端。
    Raises: 参数或执行失败通过命令行退出码反馈。
    Example: openkb-eval --version
    """


def _fail(message: str, code: int = 2) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(code)


def _ids(value: str) -> list[str]:
    values = [item.strip() for item in value.split(",")]
    if any(not item for item in values) or len(values) != len(set(values)):
        raise ValueError("列表必须为互不重复的逗号分隔 ID")
    return values


def _output(payload: dict[str, Any], fmt: str, output: Path | None) -> None:
    if fmt == "table":
        table = Table(title=f"评测批次 {payload['batch_id']} · {payload['status']}")
        for title in ("指标分项", "状态", "值", "有效样本", "原因"):
            table.add_column(title)
        for row in payload["results"]:
            table.add_row(
                row["metric_run_id"],
                row["status"],
                str(row["value"]),
                str(row["sample"]["valid_count"]),
                row["reason"] or "",
            )
        Console().print(table)
        if payload.get("ci_gate"):
            typer.echo(f"指标门禁 {payload['ci_gate']['status']}")
        return
    if fmt == "pdf":
        if output is None:
            _fail("PDF 导出需要 --output。")
        from openkb_eval.report.pdf import render_pdf

        try:
            data = render_pdf(payload)
            with output.open("xb") as file:
                file.write(data)
        except ImportError:
            _fail("请安装 openkb-eval[pdf] 以导出 PDF。")
        except OSError:
            _fail("无法写入 PDF，请使用尚不存在的输出路径。")
        return
    content = (
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        if fmt == "json"
        else render_markdown(payload)
    )
    if output is None:
        typer.echo(content, nl=False)
    else:
        try:
            with output.open("x", encoding="utf-8") as file:
                file.write(content)
        except OSError:
            _fail("无法写入输出，请检查目录和权限，并使用尚不存在的文件路径。")


def _load_catalog(adapter: str, resources: Path | None) -> ResourceCatalog:
    if resources is not None:
        return ResourceCatalog.from_manifest(resources)
    if adapter == "mock":
        from openkb_eval.testing.pipeline_fixture import fixture_catalog

        return fixture_catalog()
    raise ValueError("真实适配器需要 --resources")


def _exit_code(result: RunResult, gate: dict[str, Any] | None) -> int:
    network_errors = {PROBE_TIMEOUT, RETRIEVAL_FAILED, INTERNAL_ERROR}
    failed_calls = [
        item for item in result.evidence if item.error_codes and item.payload_digest is None
    ]
    if result.capability_error in network_errors or (
        result.status in {"failed", "no_results"}
        and failed_calls
        and all(item.error_codes[-1] in network_errors for item in failed_calls)
        and not any(row["coverage"]["successful_probe_count"] for row in result.results)
    ):
        return 3
    if result.capability_error is not None:
        return 2
    if result.status in {"failed", "no_results"} and any(
        item.error_codes[-1] in {AUTH_FAILED, INVALID_ARGUMENT, VERSION_MISMATCH}
        for item in failed_calls
    ):
        return 2
    if gate is not None:
        return int(gate["exit_code"])
    return 0 if result.status == "completed" else 1


@app.command()
def run(
    adapter: Annotated[str, typer.Option(help="资源清单中的适配器 ID，或 mock")] = "mock",
    datasets: Annotated[
        str, typer.Option("--datasets", "--dataset", help="逗号分隔的题库 ID")
    ] = "QA-D1",
    recipes: Annotated[
        str | None, typer.Option(help="full 按单数据集运行全部适用指标，固定裁判采样")
    ] = None,
    metrics: Annotated[str | None, typer.Option(help="逗号分隔的指标 ID")] = None,
    resources: Annotated[Path | None, typer.Option(help="受信任的本地资源清单 JSON")] = None,
    level: Annotated[str, typer.Option(help="T0、T1、T2 或 T3")] = "T0",
    shared: Annotated[str | None, typer.Option(help="独立 v1.3 共用库，须使用登记资源")] = None,
    report: Annotated[str | None, typer.Option(help="markdown 或 r1，r1启用指标门禁")] = None,
    fmt: Annotated[str | None, typer.Option("--format", help="table、json 或 markdown")] = None,
    output: Annotated[Path | None, typer.Option(help="新建 JSON 或 Markdown 输出文件")] = None,
    store: Annotated[Path, typer.Option(help="批次归档 SQLite 路径")] = Path("runs/cli.sqlite3"),
    diagnostic_id: Annotated[str | None, typer.Option(help="关联的诊断任务 ID")] = None,
    benchmark: Annotated[str | None, typer.Option(hidden=True)] = None,
    gate_targets: Annotated[Path | None, typer.Option(help="正式 R1 门禁目标配置 JSON")] = None,
    gate_baseline: Annotated[Path | None, typer.Option(help="正式历史基线的评测结果 JSON")] = None,
    max_regression: Annotated[float | None, typer.Option(min=0, max=1)] = None,
) -> None:
    """装载题库和适配器，调用主仓的评测执行器。

    \f
    Args: adapter, datasets, recipes, metrics, resources, level, shared, report, fmt, output, store, diagnostic_id, benchmark, gate_targets, gate_baseline, max_regression
    Returns: 无返回值，结果写入指定输出或终端。
    Raises: 参数或执行失败通过命令行退出码反馈。
    Example: openkb-eval run --adapter mock --datasets QA-D1
    """
    level = level.upper()
    if recipes is not None and (
        recipes != "full" or metrics is not None or "," in datasets or report == "r1"
    ):
        _fail("--recipes=full 要求单数据集、无指标过滤且不使用 R1。")
    if report not in {None, "markdown", "r1"} or (report == "r1" and level != "T0"):
        _fail("--report 接受 markdown 或 r1，r1 仅用于 T0。")
    if report != "r1" and (gate_targets is not None or gate_baseline is not None):
        _fail("门禁目标与基线只用于 R1。")
    if (gate_baseline is None) != (max_regression is None):
        _fail("--gate-baseline 与 --max-regression 须同时提供。")
    fmt = fmt or (
        "markdown" if report == "markdown" else "json" if output or report == "r1" else "table"
    )
    if fmt not in {"table", "json", "markdown"} or (fmt == "table" and output):
        _fail("--format 接受 table、json 或 markdown，文件输出请选择 json 或 markdown。")
    if output is not None and (
        output.exists() or output.resolve() == store.resolve() or not output.parent.is_dir()
    ):
        _fail("--output 需要现有目录下的新文件，且路径须与 --store 不同。")
    if resources is not None and resources.resolve() == store.resolve():
        _fail("--store 须与 --resources 使用不同文件。")

    try:
        registry = default_registry()
        registry.select(level)
        catalog = _load_catalog(adapter, resources)
        plan, client, options = catalog.setup_request(
            "cli-" + uuid4().hex,
            {
                "adapter_id": "full-fixture" if resources is None else adapter,
                "dataset_ids": _ids(datasets),
                "metric_ids": _ids(metrics) if metrics is not None else None,
                "diagnostic_id": diagnostic_id,
            },
        )
        scoped_plan = plan_for_level(
            plan, registry, level, formal=report == "r1" or (metrics is None and recipes is None)
        )
        if recipes and scoped_plan.metrics != plan.metrics:
            raise ValueError("所选级别不能运行完整数据集的所有指标")
        if metrics is not None and scoped_plan.metrics != plan.metrics:
            raise ValueError("显式指定的指标须全部允许在所选触发级别运行")
        if level == "T0":
            for callback in JUDGE_CALLBACKS:
                options.pop(callback, None)
        required_codes = (
            {entry.code for entry in registry.contract_entries(level)} if report == "r1" else None
        )
        gate_config: dict[str, MetricTarget] = {}
        if gate_targets is not None:
            config = json.loads(gate_targets.read_text(encoding="utf-8"))
            expected = required_codes or set()
            if not isinstance(config, dict) or set(k.partition(":")[0] for k in config) - expected:
                raise ValueError("门禁目标含未知指标")
            gate_config = {key: MetricTarget(**value) for key, value in config.items()}
        baseline_rows = None
        if gate_baseline is not None:
            saved = json.loads(gate_baseline.read_text(encoding="utf-8"))["results"]
            if (
                not isinstance(saved, list)
                or not saved
                or any(
                    not isinstance(row, dict)
                    or not isinstance(row.get("metric_run_id"), str)
                    or not row["metric_run_id"]
                    for row in saved
                )
            ):
                raise ValueError("正式基线须包含有分项 ID 的结果")
            baseline_rows = {row["metric_run_id"]: row for row in saved}
            if len(baseline_rows) != len(saved):
                raise ValueError("正式基线包含重复分项")
    except (ValueError, TypeError, LookupError, ImportError, AttributeError, OSError):
        _fail("评测配置无效，请检查级别、资源清单、适配器 ID、所选题库及指标。")

    try:
        from contextlib import nullcontext

        if shared and resources is None:
            _fail("--shared 需要登记的 --resources，禁止默认样例写入共用库")
        shared = shared or options.get("shared_db")

        from openkb_eval.judge.client import fixed_sampling

        with fixed_sampling() if recipes else nullcontext():
            result = run_batch(
                scoped_plan,
                client,
                trigger_level=level,
                execution_registry=registry,
                result_store=ResultStore(store, shared_db=shared),
                **options,
            )
    except ProbeError as exc:
        _fail(
            f"评测未能启动（探针错误码 {exc.code}）。",
            3 if exc.code in {PROBE_TIMEOUT, RETRIEVAL_FAILED, INTERNAL_ERROR} else 2,
        )
    except (ValueError, TypeError, OSError, SQLiteError):
        _fail("评测未能启动或归档，请检查隔离配置、执行参数和 SQLite 路径。")
    gate = (
        ci_gate(
            result.results,
            required_codes=required_codes,
            gate_targets=gate_config,
            baseline=baseline_rows,
            max_regression=max_regression or 0,
        )
        if required_codes is not None
        else None
    )
    payload = {
        "batch_id": result.batch_id,
        "status": result.status,
        "results": result.results,
        "capability_error": result.capability_error,
        "ci_gate": gate,
    }
    from openkb_eval.report.center import on_batch

    try:
        attribution = on_batch(ResultStore(store, shared_db=shared), result.batch_id)
        if attribution:
            payload["attribution_report_id"] = attribution["id"]
    except (SQLiteError, ValueError, LookupError):
        typer.echo("R5 生成失败，可使用已保存的批次重试。", err=True)
    if gate is not None:
        import shlex

        from openkb_eval.report.center import gate_report

        args = [
            "openkb-eval",
            "run",
            "--adapter",
            adapter,
            "--datasets",
            datasets,
            "--report",
            "r1",
        ]
        for flag, argument in [
            ("--resources", resources),
            ("--metrics", metrics),
            ("--gate-targets", gate_targets),
            ("--gate-baseline", gate_baseline),
            ("--max-regression", max_regression),
            ("--diagnostic-id", diagnostic_id),
        ]:
            if argument is not None:
                args.extend([flag, str(argument)])
        saved_report = gate_report(
            ResultStore(store, shared_db=shared),
            result.batch_id,
            gate,
            _exit_code(result, gate),
            baseline_rows,
            os.getenv("CI_COMMIT_SHA"),
            shlex.join(args),
        )
        payload["report_id"] = saved_report["id"]
    if benchmark is not None:
        payload["benchmark_corpus"] = benchmark
    _output(payload, fmt, output)
    raise typer.Exit(_exit_code(result, gate))


@app.command()
def report(
    run_id: Annotated[str, typer.Option("--run", help="已归档的 batch_id")],
    store: Annotated[Path, typer.Option(help="批次归档 SQLite 路径")] = Path("runs/cli.sqlite3"),
    fmt: Annotated[str, typer.Option("--format", help="markdown 或 json")] = "markdown",
    output: Annotated[Path | None, typer.Option(help="新建输出文件")] = None,
) -> None:
    """从本地归档导出历史指标结果。

    \f
    Args: run_id, store, fmt, output
    Returns: 无返回值，结果写入指定输出或终端。
    Raises: 参数或执行失败通过命令行退出码反馈。
    Example: openkb-eval report --run BATCH_ID
    """
    if fmt not in {"markdown", "json", "pdf"} or not store.is_file():
        _fail("请选择 markdown、json 或 pdf，并指定已存在的 SQLite 档案。")
    try:
        payload = ResultStore(store).load_run(run_id)
    except (OSError, ValueError, SQLiteError):
        _fail("无法读取 SQLite 档案。")
    if payload is None:
        _fail("归档中未找到此 batch_id。")
    _output(payload, fmt, output)


@adapter_app.command("register")
def register_adapter(
    adapter_id: Annotated[str, typer.Option("--adapter-id", help="新适配器的 ID")],
    tested_system: Annotated[str, typer.Option(help="被测系统标识")],
    factory: Annotated[str, typer.Option(help="受信任的 client factory，格式为模块:名称")],
    options_factory: Annotated[str, typer.Option(help="受信任的执行配置 factory")],
    resources: Annotated[Path, typer.Option(help="已有的本地资源清单")] = Path("resources.json"),
) -> None:
    """登记适配器并保存到 run 可以读取的资源清单。

    \f
    Args: adapter_id, tested_system, factory, options_factory, resources
    Returns: 无返回值，结果写入指定输出或终端。
    Raises: 参数或执行失败通过命令行退出码反馈。
    Example: openkb-eval adapter register --help
    """
    entry = {
        "adapter_id": adapter_id.strip(),
        "tested_system": tested_system.strip(),
        "factory": factory.strip(),
        "options_factory": options_factory.strip(),
    }
    if not all(entry.values()):
        _fail("适配器 ID、被测系统及两个 factory 均不能为空。")

    resources = resources.resolve()
    lock = resources.with_name(resources.name + ".register.lock")
    try:
        lock_file = lock.open("x", encoding="utf-8")
    except FileExistsError:
        _fail("该资源清单正在登记适配器，请稍后重试。")
    except OSError:
        _fail("无法写入资源清单所在目录。")

    pending: Path | None = None
    try:
        config = json.loads(resources.read_text(encoding="utf-8"))
        adapters = config["adapters"]
        if not isinstance(adapters, list):
            raise ValueError("adapters 必须为列表")
        if any(row["adapter_id"] == entry["adapter_id"] for row in adapters):
            _fail("该适配器 ID 已登记，资源清单未修改。")
        adapters.append(entry)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json", dir=resources.parent, delete=False
        ) as handle:
            pending = Path(handle.name)
            json.dump(config, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        ResourceCatalog.from_manifest(pending)
        if os.name != "nt":
            pending.chmod(resources.stat().st_mode & 0o777)
        pending.replace(resources)
    except (ValueError, TypeError, KeyError, ImportError, AttributeError, OSError):
        _fail("登记失败，请检查资源清单及 factory，原清单未修改。")
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
        lock_file.close()
        lock.unlink(missing_ok=True)
    typer.echo(
        json.dumps({"adapter_id": entry["adapter_id"], "registered": True}, ensure_ascii=False)
    )


@app.command("inject-poisoning-simulation")
def simulate_gold_leak(
    inject_mode: Annotated[Literal["gold-leak"], typer.Option()] = "gold-leak",
    expect: Annotated[Literal["abort"], typer.Option()] = "abort",
    adapter: Annotated[Literal["fake-kb"], typer.Option(help="本地合成适配器")] = "fake-kb",
) -> None:
    """用本地合成索引快照验证装载防泄漏门。

    \f
    Args: inject_mode, expect, adapter
    Returns: 无返回值，结果写入指定输出或终端。
    Raises: 参数或执行失败通过命令行退出码反馈。
    Example: openkb-eval inject-poisoning-simulation --inject-mode=gold-leak --expect=abort
    """
    from hashlib import sha256

    from openkb_eval.engine.isolation import (
        EvaluationArtifact,
        IndexInventory,
        IndexLeakDetected,
        make_isolation_check,
    )
    from openkb_eval.testing.pipeline_fixture import fixture_catalog

    plan, client, _ = fixture_catalog().setup_request(
        "cli-isolation-check",
        {
            "adapter_id": "full-fixture",
            "dataset_ids": ["QA-D1"],
            "metric_ids": ["recall_in_domain"],
        },
    )
    dataset = plan.datasets[0]
    artifact = EvaluationArtifact(
        document_id="synthetic-evaluation-artifact",
        content_sha256=sha256(b"synthetic evaluation artifact").hexdigest(),
    )
    inventory = IndexInventory(
        document_ids=frozenset({"synthetic-index-entry"}),
        content_sha256=frozenset({artifact.content_sha256}),
        complete=True,
        source_ref="cli:synthetic-index-snapshot",
    )
    check = make_isolation_check(
        {(dataset.dataset_id, case.case_id): (artifact,) for case in dataset.cases},
        lambda: inventory,
    )

    try:
        run_batch(plan, client, check_isolation=check)
    except IndexLeakDetected as error:
        typer.echo(f"防泄漏告警：{error}", err=True)
        typer.echo(
            json.dumps(
                {
                    "adapter": adapter,
                    "mode": inject_mode,
                    "expected": expect,
                    "observed": "abort",
                    "code": "INDEX_LEAK_DETECTED",
                }
            )
        )
        return
    except ValueError:
        _fail("模拟执行遇到配置错误，未验证到预期的防泄漏中止。")
    _fail("防泄漏门未触发预期中止。", code=1)


@app.command()
def validate(
    resources: Annotated[Path, typer.Argument(help="受信任的本地资源清单 JSON")],
    document_ids: Annotated[
        Path | None,
        typer.Option(
            help="可选的本地 JSON 文档 ID 数组，用于检索用例预检",
        ),
    ] = None,
) -> None:
    """检查执行资源清单和题目装载格式。

    \f
    Args: resources, document_ids
    Returns: 无返回值，结果写入指定输出或终端。
    Raises: 参数或执行失败通过命令行退出码反馈。
    Example: openkb-eval validate --help
    """
    try:
        catalog = ResourceCatalog.from_manifest(resources)
        if not catalog.adapters or not catalog.datasets:
            raise ValueError("缺适配器或题库")
        for dataset in catalog.datasets.values():
            identifiers = [case.case_id for case in dataset.cases]
            if dataset.source_kind == "cases" and not identifiers:
                raise ValueError("题库为空")
            if any(not isinstance(i, str) or not i.strip() for i in identifiers) or len(
                set(identifiers)
            ) != len(identifiers):
                raise ValueError("题号为空或重复")
            if dataset.dataset_id.startswith("SEC-") and dataset.track != "PRIVATE":
                raise ValueError("安全题库只允许 PRIVATE 轨")
    except (ValueError, TypeError, KeyError, ImportError, AttributeError, OSError):
        _fail("资源清单或题目装载格式无效，请检查适配器入口、文件、题号和轨道。")
    result = {"adapters": sorted(catalog.adapters), "datasets": sorted(catalog.datasets)}
    if document_ids is not None:
        from openkb_eval.cli.commands.validate import validate_retrieval_preflight

        try:
            inventory = json.loads(document_ids.read_text(encoding="utf-8"))
            issues = validate_retrieval_preflight(catalog.datasets.values(), inventory)
        except (OSError, ValueError, TypeError):
            _fail("文档 ID 清单须为有效的 JSON 字符串数组。")
        typer.echo(
            json.dumps(
                {**result, "scope": "retrieval_preflight", "issues": issues}, ensure_ascii=False
            )
        )
        raise typer.Exit(1 if issues else 0)
    typer.echo(json.dumps(result, ensure_ascii=False))


@app.command()
def check() -> None:
    """通过随包附带的本地参考适配器运行 15 条 L1 自检。

    \f
    Args: 无需显式参数。
    Returns: 无返回值，结果写入指定输出或终端。
    Raises: 参数或执行失败通过命令行退出码反馈。
    Example: openkb-eval check
    """
    from importlib.util import find_spec

    if find_spec("pytest") is None:
        _fail("请安装 openkb-eval[check] 以运行协议自检。")
    from openkb_eval.testing import l1

    assert l1.__file__ is not None
    env = os.environ.copy()
    for name in ("OPENKB_EVAL_L1_FIXTURE", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        env.pop(name, None)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    with TemporaryDirectory() as directory:
        config = Path(directory) / "pytest.ini"
        config.write_text("[pytest]\n", encoding="utf-8")
        status = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-c",
                str(config),
                "-q",
                str(Path(l1.__file__).parent),
            ],
            env=env,
            check=False,
        ).returncode
    raise typer.Exit(0 if status == 0 else 1 if status == 1 else 2)


@app.command("init")
def initialize(
    directory: Annotated[Path, typer.Argument(help="尚不存在的输出目录")],
    adapter: Annotated[str, typer.Option(help="资源清单中的适配器 ID")] = "demo-adapter",
) -> None:
    """生成可直接试跑的资源清单、适配器模板和合成题。

    \f
    Args: directory, adapter
    Returns: 无返回值，结果写入指定输出或终端。
    Raises: 参数或执行失败通过命令行退出码反馈。
    Example: openkb-eval init --help
    """
    from dataclasses import asdict

    from openkb_eval.testing.pipeline_fixture import fixture_datasets

    if not adapter.strip():
        _fail("适配器 ID 不能为空。")
    sample = fixture_datasets()[0]
    case = {key: value for key, value in asdict(sample.cases[0]).items() if value is not None}
    files = {
        "adapter_template.py": (
            '"""Local synthetic adapter template. Replace only with authorized adapters."""\n'
            "from openkb_eval.testing.pipeline_fixture import FixtureProbe, fixture_options\n\n"
            "class ExampleAdapter(FixtureProbe):\n"
            '    """Implements the probe methods using synthetic responses."""\n\n'
            "def make_options():\n"
            f"    return fixture_options(adapter_id={adapter!r})\n"
        ),
        "resources.json": json.dumps(
            {
                "adapters": [
                    {
                        "adapter_id": adapter,
                        "tested_system": "synthetic-full",
                        "factory": "./adapter_template.py:ExampleAdapter",
                        "options_factory": "./adapter_template.py:make_options",
                    }
                ],
                "datasets": [
                    {
                        "dataset_id": sample.dataset_id,
                        "version": sample.version,
                        "track": sample.track,
                        "path": "cases.jsonl",
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        "cases.jsonl": json.dumps(case, ensure_ascii=False) + "\n",
    }
    try:
        directory.mkdir()
        for filename, content in files.items():
            (directory / filename).write_text(content, encoding="utf-8")
    except OSError:
        _fail("生成模板失败，请指定父目录存在且尚未创建的新目录。")
    typer.echo(
        f"模板已生成。进入目录运行 openkb-eval run --resources=resources.json --adapter={adapter}"
    )


@app.command()
def bench(
    corpus: Annotated[str, typer.Option(help="synthetic 或本地公共检索资源标识")] = "synthetic",
    resources: Annotated[Path | None, typer.Option(help="已装载公共基准题的本地资源清单")] = None,
    adapter: Annotated[str, typer.Option(help="资源清单中的适配器 ID")] = "mock",
    datasets: Annotated[str | None, typer.Option(help="公共检索题库 ID，逗号分隔")] = None,
    output: Annotated[Path | None, typer.Option(help="新建基准 JSON 输出文件")] = None,
    store: Annotated[Path, typer.Option(help="批次归档 SQLite 路径")] = Path("runs/cli.sqlite3"),
) -> None:
    """复用检索执行器跑合成基准或已准备好的公共资源。

    \f
    Args: corpus, resources, adapter, datasets, output, store
    Returns: 无返回值，结果写入指定输出或终端。
    Raises: 参数或执行失败通过命令行退出码反馈。
    Example: openkb-eval bench --help
    """
    if corpus == "synthetic":
        if resources is not None or adapter != "mock" or datasets is not None:
            _fail("synthetic 使用内置适配器和题库。")
        datasets = "QA-D1,QA-D2,QA-D3"
    else:
        if resources is None or datasets is None:
            _fail("公共基准需提供本地执行资源清单和 --datasets。")
        try:
            catalog = ResourceCatalog.from_manifest(resources)
            ids = _ids(datasets)
            if any(
                identifier not in {"QA-D1", "QA-D2", "QA-D3", "QA-D7"}
                or catalog.datasets[identifier].track != "PUBLIC"
                for identifier in ids
            ):
                raise ValueError("基准须使用 PUBLIC 检索题库")
        except (OSError, ValueError, TypeError, KeyError, ImportError, AttributeError):
            _fail("需提供已登记的 PUBLIC 检索题库。")
    run(
        adapter=adapter,
        datasets=datasets,
        metrics=None,
        resources=resources,
        level="T0",
        report=None,
        fmt="json",
        output=output,
        store=store,
        diagnostic_id=None,
        benchmark=corpus,
    )


if __name__ == "__main__":
    app()
