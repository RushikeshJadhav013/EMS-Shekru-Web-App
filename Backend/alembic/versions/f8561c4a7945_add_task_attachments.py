
"""add task attachments

Revision ID: f8561c4a7945
Revises: 477166a3a808
Create Date: 2026-12-20
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers
revision: str = "f8561c4a7945"
down_revision: Union[str, Sequence[str], None] = "477166a3a808"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "task_attachments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("uploaded_by", sa.Integer(), nullable=True),
        sa.Column("file_name", sa.String(length=255), nullable=False),
        sa.Column("stored_name", sa.String(length=255), nullable=False),
        sa.Column("file_path", sa.String(length=1000), nullable=False),
        sa.Column("file_type", sa.String(length=150), nullable=True),
        sa.Column("file_size", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),

        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.task_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["company_id"],
            ["companies.company_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["uploaded_by"],
            ["users.user_id"],
            ondelete="SET NULL",
        ),

        sa.PrimaryKeyConstraint("id"),
    )

    op.create_index(
        "ix_task_attachments_id",
        "task_attachments",
        ["id"],
        unique=False,
    )

    op.create_index(
        "ix_task_attachments_task_id",
        "task_attachments",
        ["task_id"],
        unique=False,
    )

    op.create_index(
        "ix_task_attachments_company_id",
        "task_attachments",
        ["company_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_task_attachments_company_id",
        table_name="task_attachments",
    )

    op.drop_index(
        "ix_task_attachments_task_id",
        table_name="task_attachments",
    )

    op.drop_index(
        "ix_task_attachments_id",
        table_name="task_attachments",
    )

    op.drop_table("task_attachments")
