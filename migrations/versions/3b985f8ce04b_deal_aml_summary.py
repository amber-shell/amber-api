"""deal aml summary (SEC-15)

Revision ID: 3b985f8ce04b
Revises: 729cf38e7a2b
Create Date: 2026-11-20 12:00:00.000000

Extension only: deals.aml - deal AML results by context (accept / deposit / payout), see app/aml_flow.py.
Written by hand (one column): the dev database was not at head yet, and autogenerate needs an up-to-date database.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '3b985f8ce04b'
down_revision: Union[str, Sequence[str], None] = '729cf38e7a2b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('deals', sa.Column('aml', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('deals', 'aml')
