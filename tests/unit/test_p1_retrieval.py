"""公开输入核验及候选周规则的边界。"""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

import pytest

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import TriggerLevel, TriggerType
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.public_benchmark import verify_public_d1
from openkb_eval.evolve.rules import FileRuleRepository, MetricSample, evaluate_rule, load_ruleset
from openkb_eval.evolve.stages.perception import PerceptionInput, PerceptionStage

REVIEW = Path(__file__).parents[2] / "config/rules/retrieval_weekly_review.yaml"
CROSS = "recall_cross_domain"


def series(values, *, days=(0, 7, 14, 21), n=200):
    start = datetime(2026, 11, 1, 16, tzinfo=timezone.utc)  # 北京时间周一
    return MetricSample(
        metric_id=CROSS, dataset_version="QA-D2@v1", periods=tuple(f"p{i}" for i in range(len(values))),
        point_computed_ats=tuple(start + timedelta(days=d) for d in days[:len(values)]),
        values=values, sample_sizes=(n,) * len(values), is_mock=False,
    )


def test_review_rules_not_automatically_enabled():
    with pytest.raises(ConfigError) as fail:
        FileRuleRepository(REVIEW).load_active()
    assert fail.value.error_code == "RULE_REVIEW_PENDING"


@pytest.mark.parametrize(("values", "count", "status", "triggered"), [
    ((.55, .51, .48), 200, "INSUFFICIENT_BASELINE", False),
    ((.55, .51, .48, .45), 99, "INSUFFICIENT_SAMPLE", False),
    ((.55, .51, .48, .45001), 200, "NOT_MATCHED", False),
    ((.55, .51, .51, .40), 200, "NOT_MATCHED", False),
    ((.55, .51, .52, .40), 200, "NOT_MATCHED", False),
    ((.70, .65, .61, .60), 100, "MATCHED", True),
    ((.55, .51, .48, .44), 200, "MATCHED", True),
])
def test_three_week_decline(values, count, status, triggered):
    rule, = load_ruleset(REVIEW, preview=True).active_for(CROSS)
    result = evaluate_rule(rule, series(values, n=count))
    assert (result.status, result.matched) == (status, triggered)


@pytest.mark.parametrize("days", [(), (0, 1, 2, 3), (0, 7, 21, 28), (0, 7, 14, 13)])
def test_comparison_requires_adjacent_calendar_weeks(days):
    rules = load_ruleset(REVIEW, preview=True)
    sample = series((.90, .85, .80, .75), days=days)
    ctx = RunContext("review", "test", TriggerLevel.T2, "unit", utcnow(), BudgetLedger(), is_mock=False)
    data = PerceptionInput("test", (sample,), TriggerType.METRIC_DROP, is_mock=False)
    result = PerceptionStage(rules, data).run(ctx)
    assert result.status == "COMPARISON_INVALID" and ctx.incident is None
    assert ctx.perception.detail["metric_id"] == CROSS and not ctx.budget.llm_calls


@pytest.mark.parametrize("code", ["recall_in_domain", "recall_multi_hop", "recall_summary", "ndcg"])
def test_two_week_rule_uses_only_current_window(code):
    rules = load_ruleset(REVIEW, preview=True)
    assert rules.file_sha256 == sha256(REVIEW.read_bytes()).hexdigest()
    rule, = rules.active_for(code)
    sample = replace(series((.9, .8, .7, .6)), metric_id=code, sample_sizes=(1, 100, 100, 100))
    assert rule.window_periods == 3 and evaluate_rule(rule, sample).matched
    small = replace(sample, sample_sizes=(200, 99, 200, 200))
    assert evaluate_rule(rule, small).status == "INSUFFICIENT_SAMPLE"
    assert evaluate_rule(rule, replace(sample, values=(.9, .8, .8, .6))).status == "NOT_MATCHED"


def test_preview_cannot_issue_real_incident():
    rules = load_ruleset(REVIEW, preview=True)
    ctx = RunContext("preview", "test", TriggerLevel.T2, "unit", utcnow(), BudgetLedger(), is_mock=False)
    data = PerceptionInput("test", (series((.9, .8, .7, .6)),), TriggerType.METRIC_DROP, is_mock=False)
    result = PerceptionStage(rules, data).run(ctx)
    assert result.status == "RULE_CONFIG_ERROR"
    assert ctx.perception.detail["error_kind"] == "RULE_REVIEW_PENDING"
    assert ctx.incident is None and not ctx.budget.llm_calls


@pytest.mark.parametrize(("field", "bad"), [
    ("periods: 3", "periods: 3.5"), ("min_sample_size: 100", "min_sample_size: true"),
    ("value: 10", "value: false"), ("[recall_cross_domain]", "recall_cross_domain"),
])
def test_weekly_config_rejects_ambiguous_types(tmp_path, field, bad):
    path = tmp_path / "invalid.yaml"
    path.write_text(REVIEW.read_text(encoding="utf-8").replace(field, bad), encoding="utf-8")
    with pytest.raises(ConfigError) as fail:
        load_ruleset(path, preview=True)
    assert fail.value.error_code == "RULE_CONFIG_INVALID"


def test_china_weeks_do_not_use_utc_week_boundaries():
    rule, = load_ruleset(REVIEW, preview=True).active_for("ndcg")
    sample = replace(series((.9, .8, .7), days=(6, 7, 16)), metric_id="ndcg")
    assert evaluate_rule(rule, sample).matched
    with pytest.raises(ConfigError):
        evaluate_rule(replace(rule, window_periods=1), sample)


def _benchmark(folder, *, grade=2):
    def save(name, value):
        raw = json.dumps(value).encode()
        (folder / name).write_bytes(raw)
        return sha256(raw).hexdigest()

    digests = {key + ".jsonl": save(key + ".jsonl", item) for key, item in {
        "corpus": {"doc_id": "doc", "text": "test"},
        "queries": {"query_id": "q", "question": "test?"},
        "qrels": {"query_id": "q", "doc_id": "doc", "grade": 2},
    }.items()}
    save("manifest.json", {"name": "pub-zh-wiki-v1", "version": "1.0.0", "doc_count": 1, "query_count": 1,
                           "qrel_count": 1, "sha256": digests, "license": "test"})
    qa = folder / "QA-D1"
    qa.mkdir()
    digest = save("QA-D1/cases.jsonl", {"case_id": "c", "dataset_id": "QA-D1", "evaluation_k": 5,
        "question": "test?", "gold_doc_ids": ["doc"], "relevance_grades": {"doc": grade}})
    save("QA-D1/manifest.json", {"name": "QA-D1", "n_cases": 1, "sha256": digest})
    return qa


def test_benchmark_with_distinct_case_and_query_ids(tmp_path):
    qa = _benchmark(tmp_path)
    data = verify_public_d1(tmp_path, qa)
    assert data["matched"] == 1 and data["catalog_item"]["version"].startswith("sha256:")
    assert not any(key in json.dumps(data) for key in ("test?", "gold_doc_ids", "relevance_grades"))
    (qa / "cases.jsonl").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        verify_public_d1(tmp_path, qa)


def test_manifest_alone_does_not_establish_grade_correctness(tmp_path):
    with pytest.raises(ValueError, match="相关文档"):
        verify_public_d1(tmp_path, _benchmark(tmp_path, grade=3))
