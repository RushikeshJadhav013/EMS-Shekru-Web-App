"""Add performance_report_email_logs table."""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "20261130_perf_report_email_logs"
down_revision: Union[str, Sequence[str], None] = "4b5f251b4b98"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if "performance_report_email_logs" in inspect(bind).get_table_names():
        return

    op.create_table(
        "performance_report_email_logs",
        sa.Column("log_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("report_year", sa.Integer(), nullable=False),
        sa.Column("report_month", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="sent"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["company_id"], ["companies.company_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], ondelete="CASCADE"),
        sa.UniqueConstraint(
            "company_id",
            "user_id",
            "report_year",
            "report_month",
            name="uq_perf_report_email_company_user_month",
        ),
    )
    op.create_index(
        "ix_performance_report_email_logs_company_id",
        "performance_report_email_logs",
        ["company_id"],
    )
    op.create_index(
        "ix_performance_report_email_logs_user_id",
        "performance_report_email_logs",
        ["user_id"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    if "performance_report_email_logs" not in inspect(bind).get_table_names():
        return
    op.drop_index(
        "ix_performance_report_email_logs_user_id",
        table_name="performance_report_email_logs",
    )
    op.drop_index(
        "ix_performance_report_email_logs_company_id",
        table_name="performance_report_email_logs",
    )
    op.drop_table("performance_report_email_logs")
