"""Persist attempt history and human decisions.

Revision ID: 0002_lab4_reliability
"""
from alembic import op
import sqlalchemy as sa

revision = "0002_lab4_reliability"
down_revision = "0001_lab3_persistence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("analysis_jobs", sa.Column("correlation_id", sa.String(64), nullable=True))
    op.add_column("analysis_jobs", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("analysis_jobs", sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"))
    op.create_table(
        "analysis_attempts",
        sa.Column("attempt_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("analysis_jobs.job_id", ondelete="CASCADE"), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("analyzer_version", sa.String(100), nullable=True),
        sa.UniqueConstraint("job_id", "attempt_no", name="uq_attempt_job_number"),
    )
    op.create_index("ix_analysis_attempts_job_id", "analysis_attempts", ["job_id"])
    op.create_table(
        "teacher_decisions",
        sa.Column("decision_id", sa.String(36), primary_key=True),
        sa.Column("report_id", sa.Integer(), sa.ForeignKey("analysis_reports.report_id"), nullable=False),
        sa.Column("teacher_id", sa.String(200), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("outcome IN ('no_issue', 'needs_clarification', 'policy_violation')", name="ck_decision_outcome"),
        sa.CheckConstraint("outcome != 'policy_violation' OR (rationale IS NOT NULL AND length(trim(rationale)) > 0)", name="ck_decision_rationale"),
    )
    op.create_index("ix_teacher_decisions_report_id", "teacher_decisions", ["report_id"])


def downgrade() -> None:
    op.drop_index("ix_teacher_decisions_report_id", table_name="teacher_decisions")
    op.drop_table("teacher_decisions")
    op.drop_index("ix_analysis_attempts_job_id", table_name="analysis_attempts")
    op.drop_table("analysis_attempts")
    op.drop_column("analysis_jobs", "max_attempts")
    op.drop_column("analysis_jobs", "next_attempt_at")
    op.drop_column("analysis_jobs", "correlation_id")
