"""GROW-03: first source of a user (ref label, deal link, invite link, direct)

Extension only: five optional columns in users and two indexes. Existing users - NULL
("came before GROW-03"), data is not touched.

Revision ID: a7c3e91d2b40
Revises: 3b985f8ce04b
Create Date: 2026-11-22 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7c3e91d2b40'
down_revision: Union[str, Sequence[str], None] = '3b985f8ce04b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('source', sa.String(length=16), nullable=True))
    op.add_column('users', sa.Column('source_label', sa.String(length=64), nullable=True))
    op.add_column('users', sa.Column('source_deal_id', sa.String(length=36), nullable=True))
    op.add_column('users', sa.Column('referred_by', sa.String(), nullable=True))
    op.add_column('users', sa.Column('source_at', sa.DateTime(), nullable=True))
    op.create_index(op.f('ix_users_source'), 'users', ['source'], unique=False)
    op.create_index(op.f('ix_users_referred_by'), 'users', ['referred_by'], unique=False)
    op.create_foreign_key('users_referred_by_fkey', 'users', 'users', ['referred_by'], ['telegram_id'])


def downgrade() -> None:
    op.drop_constraint('users_referred_by_fkey', 'users', type_='foreignkey')
    op.drop_index(op.f('ix_users_referred_by'), table_name='users')
    op.drop_index(op.f('ix_users_source'), table_name='users')
    op.drop_column('users', 'source_at')
    op.drop_column('users', 'referred_by')
    op.drop_column('users', 'source_deal_id')
    op.drop_column('users', 'source_label')
    op.drop_column('users', 'source')
