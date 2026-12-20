"""Verify the installed command target against the real local runner."""

import json
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from openkb_eval.cli.main import app
from openkb_eval.testing.pipeline_fixture import FixtureProbe


def test_run_and_export_archived_batch(tmp_path: Path) -> None:
    cli = CliRunner()
    store = str(tmp_path / "evaluation.sqlite3")
    result = cli.invoke(app, ["run", "--format=json", "--store", store])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "completed"
    assert all(row["record_kind"] == "diagnostic" for row in payload["results"])

    output = tmp_path / "report.md"
    args = ["report", "--run", payload["batch_id"], "--store", store, "--output", str(output)]
    result = cli.invoke(app, args)
    assert result.exit_code == 0, result.output
    rendered = output.read_text(encoding="utf-8")
    assert payload["batch_id"] in rendered and "recall_in_domain:QA-D1" in rendered
    assert cli.invoke(app, args).exit_code == 2
    assert output.read_text(encoding="utf-8") == rendered


def test_cli_distinguishes_inconclusive_gate_from_probe_failure(tmp_path: Path) -> None:
    cli = CliRunner()
    args = ["run", "--report=r1", "--store", str(tmp_path / "evaluation.sqlite3")]
    gate = cli.invoke(app, args)
    assert gate.exit_code == 1, gate.output
    gate_report = json.loads(gate.stdout)["ci_gate"]
    assert gate_report["status"] == "inconclusive"
    assert "stale_doc_rate" in gate_report["missing_metric_ids"]
    assert "embedding_consistency" in gate_report["missing_metric_ids"]
    assert not gate_report["unexpected_metric_ids"]
    markdown = cli.invoke(app, [*args, "--format=markdown"])
    assert markdown.exit_code == 1
    assert "缺失指标" in markdown.stdout and "stale_doc_rate" in markdown.stdout
    with (
        patch.object(FixtureProbe, "retrieve_envelope", side_effect=TimeoutError),
        patch("openkb_eval.cli.main.run_batch", wraps=_run_without_retries),
    ):
        unreachable = cli.invoke(app, args)
    assert unreachable.exit_code == 3, unreachable.output


def test_r1_markdown_shows_each_gate_decision(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--level=t0",
            "--report=r1",
            "--format=markdown",
            "--datasets=QA-D1,QA-D2,QA-D3,QA-D4,QA-D4C,QA-D6,QA-D7,SEC-D4,SEC-D5,fixture-corpus",
            "--store",
            str(tmp_path / "full-t0.sqlite3"),
        ],
    )
    assert result.exit_code == 1, result.output
    assert "| 门禁分项 | 判定 | 原因 |" in result.stdout
    assert "| recall_in_domain:QA-D1 | inconclusive | 缺正式计分资格或完整覆盖 |" in result.stdout


def _run_without_retries(*args, **kwargs):
    from openkb_eval.engine.runner import run_batch

    return run_batch(*args, **kwargs, max_retries=0)


def test_t0_regression_detects_retrieval_degradation(tmp_path: Path) -> None:
    from tools.check_t0_regression import EXPECTED_RESULTS, check_baseline

    args = [
        "run",
        "--adapter=mock",
        "--datasets=QA-D1,QA-D2,QA-D3",
        "--metrics=recall_in_domain,recall_cross_domain,recall_multi_hop,ndcg",
        "--level=t0",
        "--format=json",
        "--store",
        str(tmp_path / "t0.sqlite3"),
    ]
    cli = CliRunner()
    healthy = cli.invoke(app, args)
    assert healthy.exit_code == 0, healthy.output
    assert check_baseline(json.loads(healthy.stdout)) == []

    original = FixtureProbe.retrieve_envelope

    def irrelevant_document(self, query, k, *, timeout_ms, filters=None):
        envelope = original(self, query, k, timeout_ms=timeout_ms, filters=filters)
        for chunk in envelope["data"]["chunks"]:
            chunk["doc_id"] = "irrelevant-fixture-document"
        return envelope

    with patch.object(FixtureProbe, "retrieve_envelope", irrelevant_document):
        degraded = cli.invoke(app, args)
    assert degraded.exit_code == 0, degraded.output
    report = json.loads(degraded.stdout)
    assert all(row["value"] == 0 for row in report["results"])
    assert check_baseline(report) == [
        f"{row['metric_run_id']}: expected 1.0, got 0.0" for row in report["results"]
    ]
    assert {row["metric_run_id"] for row in report["results"]} == EXPECTED_RESULTS


def test_generated_example_runs_and_checks_document_references(tmp_path: Path) -> None:
    cli = CliRunner()
    example = tmp_path / "example"
    result = cli.invoke(app, ["init", str(example), "--adapter=example-local"])
    assert result.exit_code == 0, result.output
    manifest = str(example / "resources.json")
    args = [
        "run",
        "--resources",
        manifest,
        "--adapter=example-local",
        "--format=json",
        "--store",
        str(tmp_path / "example.sqlite3"),
    ]
    result = cli.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "completed"

    inventory = tmp_path / "documents.json"
    inventory.write_text('["missing-gold"]', encoding="utf-8")
    result = cli.invoke(app, ["validate", manifest, "--document-ids", str(inventory)])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["issues"][0]["code"] == "unresolved_gold_reference"


def test_adapter_register_persists_for_run_and_preserves_manifest_on_failure(
    tmp_path: Path,
) -> None:
    cli = CliRunner()
    directory = tmp_path / "example"
    assert cli.invoke(app, ["init", str(directory), "--adapter=registered"]).exit_code == 0
    manifest = directory / "resources.json"
    config = json.loads(manifest.read_text(encoding="utf-8"))
    config["adapters"].clear()
    manifest.write_text(json.dumps(config), encoding="utf-8")
    args = [
        "adapter",
        "register",
        "--resources",
        str(manifest),
        "--adapter-id=registered",
        "--tested-system=synthetic-full",
        "--factory=./adapter_template.py:ExampleAdapter",
        "--options-factory=./adapter_template.py:make_options",
    ]
    before = manifest.read_bytes()
    invalid = cli.invoke(app, [*args[:-1], "--options-factory=./adapter_template.py:missing"])
    assert invalid.exit_code == 2
    assert manifest.read_bytes() == before
    result = cli.invoke(app, args)
    assert result.exit_code == 0, result.output
    config = json.loads(manifest.read_text(encoding="utf-8"))
    assert [row["adapter_id"] for row in config["adapters"]] == ["registered"]
    saved = manifest.read_bytes()
    assert cli.invoke(app, args).exit_code == 2
    assert manifest.read_bytes() == saved
    run = cli.invoke(
        app,
        [
            "run",
            "--resources",
            str(manifest),
            "--adapter=registered",
            "--format=json",
            "--store",
            str(tmp_path / "registered.sqlite3"),
        ],
    )
    assert run.exit_code == 0, run.output
    assert json.loads(run.stdout)["status"] == "completed"


def test_gold_leak_command_requires_the_actual_preflight_abort() -> None:
    args = [
        "inject-poisoning-simulation",
        "--adapter=fake-kb",
        "--inject-mode=gold-leak",
        "--expect=abort",
    ]
    cli = CliRunner()
    with patch.object(FixtureProbe, "retrieve_envelope") as retrieve:
        result = cli.invoke(app, args)
    retrieve.assert_not_called()
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["code"] == "INDEX_LEAK_DETECTED"
    assert "防泄漏告警" in result.stderr
    with patch("openkb_eval.engine.isolation.check_index_isolation"):
        result = cli.invoke(app, args)
    assert result.exit_code == 1

    with patch("openkb_eval.engine.isolation.check_index_isolation", side_effect=ValueError("bad")):
        result = cli.invoke(app, args)
    assert result.exit_code == 2
