
"""add_created_by_to_vendors

Revision ID: 477166a3a808
Revises: cf8ec3d994b8
Create Date: 2026-12-19 12:33:42.252427

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '477166a3a808'
down_revision: Union[str, Sequence[str], None] = 'cf8ec3d994b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""

    op.add_column(
        'vendors',
        sa.Column('created_by', sa.Integer(), nullable=True)
    )

    op.create_index(
        'ix_vendors_created_by',
        'vendors',
        ['created_by'],
        unique=False
    )

    op.create_foreign_key(
        'fk_vendors_created_by_users',
        'vendors',
        'users',
        ['created_by'],
        ['user_id']
    )


def downgrade() -> None:
    """Downgrade schema."""

    op.drop_constraint(
        'fk_vendors_created_by_users',
        'vendors',
        type_='foreignkey'
    )

    op.drop_index(
        'ix_vendors_created_by',
        table_name='vendors'
    )

    op.drop_column(
        'vendors',
        'created_by'
    )
