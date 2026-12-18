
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
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    if "expense_notifications" not in inspector.get_table_names():
        op.create_table(
            "expense_notifications",
            sa.Column("notification_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("expense_id", sa.Integer(), nullable=True),
            sa.Column("notification_type", sa.String(100), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["user_id"], ["users.user_id"], ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(
                ["expense_id"], ["expenses.expense_id"], ondelete="SET NULL"
            ),
        )

        op.create_index(
            "ix_expense_notifications_user_id",
            "expense_notifications",
            ["user_id"],
        )
        op.create_index(
            "ix_expense_notifications_expense_id",
            "expense_notifications",
            ["expense_id"],
        )
        return

    foreign_keys = inspector.get_foreign_keys("expense_notifications")

    existing_fk = next(
        (fk for fk in foreign_keys
         if fk.get("constrained_columns") == ["user_id"]),
        None,
    )

    if existing_fk:
        if existing_fk.get("options", {}).get("ondelete", "").upper() == "CASCADE":
            return

        op.drop_constraint(
            existing_fk["name"],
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
    pass
