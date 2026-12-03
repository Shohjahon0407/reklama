"""v2 triage scope funnel costs

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-02 00:28:48.047959
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0002'
down_revision: Union[str, None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('costs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('trigger', sa.String(length=16), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('items', sa.Integer(), nullable=False),
    sa.Column('api_calls', sa.Integer(), nullable=False),
    sa.Column('tokens_in', sa.Integer(), nullable=False),
    sa.Column('tokens_out', sa.Integer(), nullable=False),
    sa.Column('cached_tokens', sa.Integer(), nullable=False),
    sa.Column('cost_usd', sa.Float(), nullable=False),
    sa.Column('by_stage', sa.JSON(), nullable=False),
    sa.Column('by_model', sa.JSON(), nullable=False),
    sa.Column('note', sa.Text(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('funnel_edges',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('src_source_id', sa.Integer(), nullable=False),
    sa.Column('src_username', sa.String(length=64), nullable=False),
    sa.Column('dst_ref', sa.String(length=128), nullable=False),
    sa.Column('kind', sa.String(length=24), nullable=False),
    sa.Column('count', sa.Integer(), nullable=False),
    sa.Column('first_seen', sa.DateTime(), nullable=True),
    sa.Column('last_seen', sa.DateTime(), nullable=True),
    sa.Column('evidence', sa.JSON(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('src_source_id', 'dst_ref', 'kind', name='uq_funnel_edges')
    )
    with op.batch_alter_table('funnel_edges', schema=None) as batch_op:
        batch_op.create_index('ix_funnel_edges_dst', ['dst_ref'], unique=False)

    op.create_table('funnel_nodes',
    sa.Column('ref', sa.String(length=128), nullable=False),
    sa.Column('display_name', sa.String(length=128), nullable=True),
    sa.Column('node_type', sa.String(length=16), nullable=False),
    sa.Column('probe_status', sa.String(length=24), nullable=True),
    sa.Column('title', sa.Text(), nullable=True),
    sa.Column('counter', sa.Integer(), nullable=True),
    sa.Column('counter_kind', sa.String(length=24), nullable=True),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('scope', sa.String(length=16), nullable=True),
    sa.Column('probed_at', sa.DateTime(), nullable=True),
    sa.Column('tracked', sa.Boolean(), nullable=False),
    sa.PrimaryKeyConstraint('ref')
    )
    op.create_table('source_scope',
    sa.Column('gate', sa.String(length=32), nullable=False),
    sa.Column('username', sa.String(length=64), nullable=False),
    sa.Column('scope', sa.String(length=16), nullable=False),
    sa.Column('uz_score', sa.Float(), nullable=True),
    sa.Column('foreign_score', sa.Float(), nullable=True),
    sa.Column('reasons', sa.JSON(), nullable=False),
    sa.Column('posts_considered', sa.Integer(), nullable=False),
    sa.Column('computed_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('gate', 'username', name='pk_source_scope')
    )
    with op.batch_alter_table('analyses', schema=None) as batch_op:
        batch_op.add_column(sa.Column('triage_tier', sa.String(length=8), nullable=True))
        batch_op.add_column(sa.Column('triage_score', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('triage_reasons', sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column('triage_control', sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column('scope', sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column('precedent_hits', sa.JSON(), nullable=True))



# Columns are dropped with plain ALTER TABLE ... DROP COLUMN (SQLite >= 3.35): a batch rebuild would
# DROP TABLE analyses, and with PRAGMA foreign_keys=ON that cascades into chunks/violations/... rows.
# The view that selects from analyses is dropped first and recreated afterwards.
CURRENT_ANALYSES_VIEW = """
CREATE VIEW current_analyses AS
SELECT a.* FROM analyses a
JOIN (
    SELECT gate, item_id, MAX(id) AS id FROM analyses
    WHERE status = 'done' AND "trigger" NOT IN ('eval', 'dry')
    GROUP BY gate, item_id
) latest ON latest.id = a.id
"""


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS current_analyses")
    for column in ('precedent_hits', 'scope', 'triage_control', 'triage_reasons', 'triage_score', 'triage_tier'):
        op.execute(f"ALTER TABLE analyses DROP COLUMN {column}")

    op.drop_table('source_scope')
    op.drop_table('funnel_nodes')
    with op.batch_alter_table('funnel_edges', schema=None) as batch_op:
        batch_op.drop_index('ix_funnel_edges_dst')

    op.drop_table('funnel_edges')
    op.drop_table('costs')
    op.execute(CURRENT_ANALYSES_VIEW)
