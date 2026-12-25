import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from benchmark_500 import benchmark, compare  # noqa: E402


def test_performance_thresholds():
    row = dict(
        input_sha256="same",
        scores={"a": 0.86},
        seconds=7200,
        rss_bytes=4 * 1024**3,
        write_bytes=2 * 1024**3,
    )
    assert all(compare([row, dict(row, scores={"a": 0.85})])[1].values())
    assert not any(
        compare(
            [
                row,
                dict(
                    row,
                    scores={"a": 0.84},
                    seconds=7201,
                    rss_bytes=5 * 1024**3,
                    write_bytes=3 * 1024**3,
                ),
            ]
        )[1].values()
    )
    with pytest.raises(ValueError):
        compare([row, dict(row, input_sha256="changed")])


def test_registered_synthetic_dataset(tmp_path):
    (tmp_path / "local.py").write_text(
        "from benchmark_500 import Synthetic,synthetic_only\ndef options():\n return dict(check_isolation=synthetic_only,material_origin='synthetic')\n",
        encoding="utf8",
    )
    manifest = tmp_path / "resources.json"
    manifest.write_text(
        json.dumps(
            dict(
                adapters=[
                    dict(
                        adapter_id="demo-adapter",
                        tested_system="synthetic",
                        factory="./local.py:Synthetic",
                        options_factory="./local.py:options",
                    )
                ],
                datasets=[
                    dict(
                        dataset_id="QA-D1",
                        version="registered-demo",
                        track="PUBLIC",
                        path="cases.jsonl",
                    )
                ],
            )
        ),
        encoding="utf8",
    )
    cases = tmp_path / "cases.jsonl"
    rows = [
        json.dumps(
            dict(
                case_id=f"case-{i}",
                question=f"test {i}",
                gold_doc_ids=[f"doc-{i}"],
                relevance_grades={f"doc-{i}": 3},
            )
        )
        for i in range(500)
    ]
    req = dict(
        adapter_id="demo-adapter",
        dataset_ids=["QA-D1"],
        dataset_versions={"QA-D1": "registered-demo"},
    )
    cases.write_text("\n".join(rows[:-1]), encoding="utf8")
    with pytest.raises(ValueError, match="500"):
        benchmark(tmp_path / "short", manifest, req)
    cases.write_text("\n".join(rows), encoding="utf8")
    folder = tmp_path / "full"
    with pytest.raises(ValueError, match="跳过"):
        benchmark(tmp_path / "subset", manifest, dict(req, metric_ids=["recall_in_domain"]))
    result = benchmark(folder, manifest, req)
    assert result["runs"][0]["scores"]["recall_in_domain"] == 0.9
    assert result["difference_pp"]["recall_in_domain"] == 0
    assert result["runs"][0]["batch_id"] != result["runs"][1]["batch_id"]
    assert (folder / "R2.md").stat().st_size > 0
    assert all(result["checks"].values())


def test_benchmark_samples_and_gateway_are_reproducible():
    from io import BytesIO
    from unittest.mock import patch

    from openkb_eval.judge.client import ChatCompletionsClient, fixed_sampling

    with patch("openkb_eval.judge.client.build_opener") as opener:
        call = opener.return_value.open
        call.side_effect = lambda *a, **kw: BytesIO(
            b'{"model":"fixed-v1","choices":[{"message":{"content":"ok"}}]}'
        )
        client = ChatCompletionsClient(
            base_url="https://example.invalid", api_key="fixture", model="alias"
        )
        with fixed_sampling() as trace:
            client.complete(system="test", user="sample")
        params = json.loads(call.call_args.args[0].data)
        assert params["temperature"] == 0 and params["seed"] == 42
        assert trace.requests == 1 and trace.models == {"fixed-v1"}
        client.complete(system="test", user="sample")
        assert "seed" not in json.loads(call.call_args.args[0].data)
    row = dict(input_sha256="same", scores={"m": 0.5}, judge={"models": ["a"]})
    with pytest.raises(ValueError, match="裁判"):
        compare([row, dict(row, judge={"models": ["b"]})])


def test_nfr_cli_full_recipe(tmp_path):
    from typer.testing import CliRunner

    from openkb_eval.cli.main import app

    cli = CliRunner()
    args = [
        "run",
        "--dataset=QA-D1",
        "--recipes=full",
        "--format=json",
        "--store",
        str(tmp_path / "db"),
    ]
    result = cli.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert {r["metric_id"] for r in json.loads(result.stdout)["results"]} == {
        "recall_in_domain",
        "ndcg",
    }
    assert cli.invoke(app, [*args, "--metrics=ndcg"]).exit_code == 2
    assert cli.invoke(app, [*args, "--recipes=typo"]).exit_code == 2
