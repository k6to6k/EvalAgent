"""Eval-harness domain per 2026-12-01 ER diagram: 23 additive tables, no legacy changes."""
import sqlalchemy as sa

from alembic import op

revision = "0008_eval_harness"
down_revision = "0007_v13_profiles"
branch_labels = None
depends_on = None

BI = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
TS = sa.DateTime(timezone=True)


def _cols(*cols):
    return list(cols)


def upgrade() -> None:
    # 接入管理
    op.create_table("tested_system",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("status", sa.String(32)))
    op.create_table("app_user",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("password", sa.String(128), nullable=False),
        sa.Column("role", sa.String(32)))
    op.create_table("adapter",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("system_id", BI, sa.ForeignKey("tested_system.id"), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("version", sa.String(64)),
        sa.Column("description", sa.Text()))
    op.create_index("ix_adapter_system_id", "adapter", ["system_id"])
    op.create_table("adapter_probe",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("adapter_id", BI, sa.ForeignKey("adapter.id"), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("status", sa.String(16)),
        sa.Column("detail", sa.Text()))
    op.create_index("ix_adapter_probe_adapter_id", "adapter_probe", ["adapter_id"])

    # 数据集管理
    op.create_table("corpus",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("type", sa.String(16)),
        sa.Column("status", sa.String(16)),
        sa.Column("file_ref", sa.String(512)),
        sa.Column("doc_count", sa.Integer()))
    op.create_table("dataset",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("corpus_id", BI, sa.ForeignKey("corpus.id")),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("status", sa.String(16)))
    op.create_index("ix_dataset_corpus_id", "dataset", ["corpus_id"])
    op.create_table("dataset_version",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("dataset_id", BI, sa.ForeignKey("dataset.id"), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16)))
    op.create_index("ix_dataset_version_dataset_id", "dataset_version", ["dataset_id"])
    op.create_table("question_source",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("status", sa.String(16)))
    op.create_table("dataset_version_question",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("dataset_version_id", BI, sa.ForeignKey("dataset_version.id"), nullable=False),
        sa.Column("question_id", BI, sa.ForeignKey("question_source.id"), nullable=False),
        sa.Column("membership_status", sa.String(16)))
    op.create_index("ix_dataset_version_question_dataset_version_id", "dataset_version_question", ["dataset_version_id"])
    op.create_index("ix_dataset_version_question_question_id", "dataset_version_question", ["question_id"])

    # 测评执行
    op.create_table("eval_task",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("status", sa.String(16)))
    op.create_table("eval_run",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("task_id", BI, sa.ForeignKey("eval_task.id"), nullable=False),
        sa.Column("system_id", BI, sa.ForeignKey("tested_system.id"), nullable=False),
        sa.Column("adapter_id", BI, sa.ForeignKey("adapter.id"), nullable=False),
        sa.Column("batch_no", sa.String(64)),
        sa.Column("status", sa.String(16)))
    for col in ("task_id", "system_id", "adapter_id"):
        op.create_index(f"ix_eval_run_{col}", "eval_run", [col])
    op.create_table("eval_run_dataset",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("run_id", BI, sa.ForeignKey("eval_run.id"), nullable=False),
        sa.Column("dataset_version_id", BI, sa.ForeignKey("dataset_version.id"), nullable=False))
    op.create_index("ix_eval_run_dataset_run_id", "eval_run_dataset", ["run_id"])
    op.create_index("ix_eval_run_dataset_dataset_version_id", "eval_run_dataset", ["dataset_version_id"])
    op.create_table("run_log",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("run_id", BI, sa.ForeignKey("eval_run.id"), nullable=False),
        sa.Column("ts", TS),
        sa.Column("level", sa.String(8)),
        sa.Column("message", sa.Text()))
    op.create_index("ix_run_log_run_id", "run_log", ["run_id"])

    # 结果与分析
    op.create_table("metric_definition",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("unit", sa.String(32)),
        sa.Column("target_value", sa.Numeric(10, 4)),
        sa.Column("higher_is_better", sa.Boolean()),
        sa.Column("status", sa.String(16)))
    op.create_table("run_metric",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("run_id", BI, sa.ForeignKey("eval_run.id"), nullable=False),
        sa.Column("metric_id", BI, sa.ForeignKey("metric_definition.id"), nullable=False),
        sa.Column("value", sa.Numeric(10, 4)),
        sa.Column("status", sa.String(16)))
    op.create_index("ix_run_metric_run_id", "run_metric", ["run_id"])
    op.create_index("ix_run_metric_metric_id", "run_metric", ["metric_id"])
    op.create_table("question_result",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("run_id", BI, sa.ForeignKey("eval_run.id"), nullable=False),
        sa.Column("question_id", BI, sa.ForeignKey("question_source.id"), nullable=False),
        sa.Column("dataset_version_id", BI, sa.ForeignKey("dataset_version.id"), nullable=False),
        sa.Column("score", sa.Numeric(10, 4)),
        sa.Column("confidence", sa.Numeric(10, 4)),
        sa.Column("latency_ms", sa.Integer()),
        sa.Column("error_message", sa.Text()),
        sa.Column("request_payload", sa.JSON()),
        sa.Column("response_payload", sa.JSON()),
        sa.Column("retrieved_evidence", sa.JSON()),
        sa.Column("judge_detail", sa.JSON()))
    for col in ("run_id", "question_id", "dataset_version_id"):
        op.create_index(f"ix_question_result_{col}", "question_result", [col])

    # 报告
    op.create_table("report",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("status", sa.String(16)))
    op.create_table("report_run",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("report_id", BI, sa.ForeignKey("report.id"), nullable=False),
        sa.Column("run_id", BI, sa.ForeignKey("eval_run.id"), nullable=False))
    op.create_index("ix_report_run_report_id", "report_run", ["report_id"])
    op.create_index("ix_report_run_run_id", "report_run", ["run_id"])
    op.create_table("anomaly_event",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("run_id", BI, sa.ForeignKey("eval_run.id"), nullable=False),
        sa.Column("metric_id", BI, sa.ForeignKey("metric_definition.id")),
        sa.Column("system_id", BI, sa.ForeignKey("tested_system.id")),
        sa.Column("detected_at", TS),
        sa.Column("severity", sa.String(16)),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("related_change", sa.Text()),
        sa.Column("attribution_class", sa.String(64)))
    for col in ("run_id", "metric_id", "system_id"):
        op.create_index(f"ix_anomaly_event_{col}", "anomaly_event", [col])

    # EvalAgent
    op.create_table("evalagent_loop",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("loop_no", sa.Integer()),
        sa.Column("status", sa.String(16)),
        sa.Column("problem_title", sa.String(256)),
        sa.Column("problem_description", sa.Text()),
        sa.Column("benefit_pp", sa.Numeric(6, 2)),
        sa.Column("conclusion", sa.Text()))
    op.create_table("evalagent_change_order",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("loop_id", BI, sa.ForeignKey("evalagent_loop.id"), nullable=False),
        sa.Column("change_no", sa.String(64)),
        sa.Column("change_target", sa.String(256)),
        sa.Column("summary", sa.Text()),
        sa.Column("content", sa.Text()),
        sa.Column("rationale", sa.Text()),
        sa.Column("expected_benefit", sa.Text()),
        sa.Column("rollback_plan", sa.Text()),
        sa.Column("status", sa.String(16)))
    op.create_index("ix_evalagent_change_order_loop_id", "evalagent_change_order", ["loop_id"])
    op.create_table("evalagent_activity",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("loop_id", BI, sa.ForeignKey("evalagent_loop.id"), nullable=False),
        sa.Column("ts", TS),
        sa.Column("stage", sa.String(32)),
        sa.Column("task_type", sa.String(32)),
        sa.Column("description", sa.Text()))
    op.create_index("ix_evalagent_activity_loop_id", "evalagent_activity", ["loop_id"])
    op.create_table("evalagent_archive",
        sa.Column("id", BI, primary_key=True, autoincrement=True),
        sa.Column("loop_id", BI, sa.ForeignKey("evalagent_loop.id"), nullable=False),
        sa.Column("archived_at", TS),
        sa.Column("benefit_pp", sa.Numeric(6, 2)),
        sa.Column("conclusion", sa.Text()),
        sa.Column("status", sa.String(16)))
    op.create_index("ix_evalagent_archive_loop_id", "evalagent_archive", ["loop_id"])


def downgrade() -> None:
    # Additive eval-harness tables only; safe to drop before any production data lands.
    for table in (
        "evalagent_archive", "evalagent_activity", "evalagent_change_order", "evalagent_loop",
        "anomaly_event", "report_run", "report",
        "question_result", "run_metric", "metric_definition", "run_log",
        "eval_run_dataset", "eval_run", "eval_task",
        "dataset_version_question", "question_source", "dataset_version", "dataset", "corpus",
        "adapter_probe", "adapter", "app_user", "tested_system",
    ):
        op.drop_table(table)
