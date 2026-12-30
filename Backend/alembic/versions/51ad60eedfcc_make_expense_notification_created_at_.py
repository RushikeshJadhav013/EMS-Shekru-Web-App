
"""make_expense_notification_created_at_not_null

Revision ID: 51ad60eedfcc
Revises: 5fdcae5d9cda
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "51ad60eedfcc"
down_revision: Union[str, Sequence[str], None] = "5fdcae5d9cda"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "expense_notifications",
        "created_at",
        existing_type=sa.DateTime(),
        nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "expense_notifications",
        "created_at",
        existing_type=sa.DateTime(),
        nullable=True,
    )
