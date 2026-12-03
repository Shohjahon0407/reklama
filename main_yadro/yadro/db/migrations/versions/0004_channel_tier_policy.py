"""channel tier policy override and probe signal posts

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-02 10:43:29.437086
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('funnel_nodes', schema=None) as batch_op:
        batch_op.add_column(sa.Column('signal_posts', sa.Integer(), nullable=True))

    with op.batch_alter_table('queue_state', schema=None) as batch_op:
        batch_op.add_column(sa.Column('policy_override', sa.Boolean(), nullable=True))


# Plain ALTER TABLE ... DROP COLUMN (SQLite >= 3.35), not a batch rebuild: see 0003. Neither table is
# referenced by the current_analyses view, so it stays as it is.
def downgrade() -> None:
    op.execute("ALTER TABLE queue_state DROP COLUMN policy_override")
    op.execute("ALTER TABLE funnel_nodes DROP COLUMN signal_posts")
