
"""add_employee_email_history

Revision ID: 8f52a03074ce
Revises: f8561c4a7945
Create Date: 2026-12-28 22:36:30.586461
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8f52a03074ce'
down_revision: Union[str, Sequence[str], None] = 'f8561c4a7945'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create employee email history table."""

    op.create_table(
        'employee_email_history',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('company_id', sa.Integer(), nullable=False),
        sa.Column('sender_id', sa.Integer(), nullable=False),
        sa.Column('recipient_id', sa.Integer(), nullable=True),
        sa.Column('recipient_email', sa.String(length=255), nullable=False),
        sa.Column('subject', sa.String(length=500), nullable=False),
        sa.Column('message', sa.Text(), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('batch_id', sa.String(length=36), nullable=False),
        sa.Column('sent_at', sa.DateTime(), nullable=False),

        sa.ForeignKeyConstraint(
            ['company_id'],
            ['companies.company_id'],
            ondelete='CASCADE'
        ),
        sa.ForeignKeyConstraint(
            ['sender_id'],
            ['users.user_id'],
            ondelete='CASCADE'
        ),
        sa.ForeignKeyConstraint(
            ['recipient_id'],
            ['users.user_id'],
            ondelete='SET NULL'
        ),

        sa.PrimaryKeyConstraint('id')
    )

    op.create_index(
        'ix_email_history_sender_company',
        'employee_email_history',
        ['sender_id', 'company_id'],
        unique=False
    )

    op.create_index(
        op.f('ix_employee_email_history_batch_id'),
        'employee_email_history',
        ['batch_id'],
        unique=False
    )

    op.create_index(
        op.f('ix_employee_email_history_company_id'),
        'employee_email_history',
        ['company_id'],
        unique=False
    )

    op.create_index(
        op.f('ix_employee_email_history_id'),
        'employee_email_history',
        ['id'],
        unique=False
    )

    op.create_index(
        op.f('ix_employee_email_history_recipient_id'),
        'employee_email_history',
        ['recipient_id'],
        unique=False
    )

    op.create_index(
        op.f('ix_employee_email_history_sender_id'),
        'employee_email_history',
        ['sender_id'],
        unique=False
    )


def downgrade() -> None:
    """Drop employee email history table."""

    op.drop_index(
        op.f('ix_employee_email_history_sender_id'),
        table_name='employee_email_history'
    )

    op.drop_index(
        op.f('ix_employee_email_history_recipient_id'),
        table_name='employee_email_history'
    )

    op.drop_index(
        op.f('ix_employee_email_history_id'),
        table_name='employee_email_history'
    )

    op.drop_index(
        op.f('ix_employee_email_history_company_id'),
        table_name='employee_email_history'
    )

    op.drop_index(
        op.f('ix_employee_email_history_batch_id'),
        table_name='employee_email_history'
    )

    op.drop_index(
        'ix_email_history_sender_company',
        table_name='employee_email_history'
    )

    op.drop_table('employee_email_history')
