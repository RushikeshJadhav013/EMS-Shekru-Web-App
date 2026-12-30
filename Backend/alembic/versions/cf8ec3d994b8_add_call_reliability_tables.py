
"""add call reliability tables

Revision ID: cf8ec3d994b8
Revises: a1c264fe3cb1
Create Date: 2026-12-17 18:23:35.765762
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "cf8ec3d994b8"
down_revision: Union[str, Sequence[str], None] = "a1c264fe3cb1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "livekit_webhook_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_id", sa.String(length=255), nullable=False),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column("room_name", sa.String(length=255), nullable=True),
        sa.Column("processed_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_id"),
    )

    op.create_table(
        "call_cleanup_jobs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("job_type", sa.String(length=50), nullable=False),
        sa.Column("room_name", sa.String(length=255), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_retry_at", sa.DateTime(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_index(
        "ix_call_cleanup_status_retry",
        "call_cleanup_jobs",
        ["status", "next_retry_at"],
    )


def downgrade():
    op.drop_index(
        "ix_call_cleanup_status_retry",
        table_name="call_cleanup_jobs",
    )
    op.drop_table("call_cleanup_jobs")
    op.drop_table("livekit_webhook_events")
