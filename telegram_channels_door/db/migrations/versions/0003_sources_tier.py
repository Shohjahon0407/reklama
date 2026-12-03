"""sources tier

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-02 10:42:20.462919
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('sources', schema=None) as batch_op:
        batch_op.add_column(sa.Column('tier', sa.String(length=16), nullable=True))


def downgrade() -> None:
    # Plain DROP COLUMN (SQLite >= 3.35): a batch rebuild would DROP TABLE sources, and with
    # PRAGMA foreign_keys=ON that would hit items and fetch_runs, which reference it.
    op.execute("ALTER TABLE sources DROP COLUMN tier")
