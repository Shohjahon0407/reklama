"""items deleted_at

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-02 01:15:12.440528
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0002'
down_revision: Union[str, None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('items', schema=None) as batch_op:
        batch_op.add_column(sa.Column('deleted_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('deleted_checked_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    # Plain DROP COLUMN (SQLite >= 3.35): a batch rebuild would DROP TABLE items, and with
    # PRAGMA foreign_keys=ON that cascades into media, entities and snapshots.
    op.execute("ALTER TABLE items DROP COLUMN deleted_checked_at")
    op.execute("ALTER TABLE items DROP COLUMN deleted_at")
