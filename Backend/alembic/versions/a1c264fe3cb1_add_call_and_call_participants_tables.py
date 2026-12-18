
"""add call and call participants tables

Revision ID: a1c264fe3cb1
Revises: 51ad60eedfcc
"""

from alembic import op
import sqlalchemy as sa


revision = "a1c264fe3cb1"
down_revision = "51ad60eedfcc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "calls",
        sa.Column("call_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.String(255), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=True),
        sa.Column("initiated_by", sa.Integer(), nullable=False),
        sa.Column("call_type", sa.String(10), nullable=False),
        sa.Column("room_name", sa.String(255), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["chat_id"], ["chat_sessions.chat_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["company_id"], ["companies.company_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["branch_id"], ["company_branches.branch_id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["initiated_by"], ["users.user_id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("call_id"),
        sa.UniqueConstraint("room_name"),
    )

    op.create_index("ix_calls_call_id", "calls", ["call_id"])
    op.create_index("ix_calls_chat_id", "calls", ["chat_id"])
    op.create_index("ix_calls_company_id", "calls", ["company_id"])
    op.create_index("ix_calls_branch_id", "calls", ["branch_id"])

    op.create_table(
        "call_participants",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("call_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("joined_at", sa.DateTime(), nullable=True),
        sa.Column("left_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["call_id"], ["calls.call_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.user_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("call_id", "user_id", name="uq_call_participant"),
    )

    op.create_index("ix_call_participants_id", "call_participants", ["id"])
    op.create_index(
        "ix_call_participants_user_id", "call_participants", ["user_id"]
    )


def downgrade() -> None:
    op.drop_index(
        "ix_call_participants_user_id", table_name="call_participants"
    )
    op.drop_index("ix_call_participants_id", table_name="call_participants")
    op.drop_table("call_participants")

    op.drop_index("ix_calls_branch_id", table_name="calls")
    op.drop_index("ix_calls_company_id", table_name="calls")
    op.drop_index("ix_calls_chat_id", table_name="calls")
    op.drop_index("ix_calls_call_id", table_name="calls")
    op.drop_table("calls")
