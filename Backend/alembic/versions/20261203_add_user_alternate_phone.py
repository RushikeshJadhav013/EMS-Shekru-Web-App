"""Add alternate_phone column to users table.

Revision ID: add_user_alternate_phone
Revises: 4b5f251b4b98
Create Date: 2026-12-03
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "add_user_alternate_phone"
down_revision: Union[str, Sequence[str], None] = "4b5f251b4b98"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _column_exists(table: str, column: str) -> bool:
    inspector = inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return column in {col["name"] for col in inspector.get_columns(table)}


def upgrade() -> None:
    if not _column_exists("users", "alternate_phone"):
        op.add_column("users", sa.Column("alternate_phone", sa.String(length=20), nullable=True))


def downgrade() -> None:
    if _column_exists("users", "alternate_phone"):
        op.drop_column("users", "alternate_phone")
