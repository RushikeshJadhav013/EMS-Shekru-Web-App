
"""add_expense_notifications

Revision ID: 5fdcae5d9cda
Revises: add_user_alternate_phone
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "5fdcae5d9cda"
down_revision: Union[str, Sequence[str], None] = "add_user_alternate_phone"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Update existing user foreign key to CASCADE
    op.drop_constraint(
        "expense_notifications_ibfk_1",
        "expense_notifications",
        type_="foreignkey",
    )

    op.create_foreign_key(
        "expense_notifications_ibfk_1",
        "expense_notifications",
        "users",
        ["user_id"],
        ["user_id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint(
        "expense_notifications_ibfk_1",
        "expense_notifications",
        type_="foreignkey",
    )

    op.create_foreign_key(
        "expense_notifications_ibfk_1",
        "expense_notifications",
        "users",
        ["user_id"],
        ["user_id"],
    )
