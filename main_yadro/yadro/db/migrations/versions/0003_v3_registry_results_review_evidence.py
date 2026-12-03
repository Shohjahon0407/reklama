"""v3 registry results review evidence

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-02 01:14:48.944405
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('evidence_index',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('analysis_id', sa.Integer(), nullable=False),
    sa.Column('gate', sa.String(length=32), nullable=False),
    sa.Column('item_id', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('path', sa.Text(), nullable=False),
    sa.Column('zip_path', sa.Text(), nullable=False),
    sa.Column('zip_sha256', sa.String(length=64), nullable=False),
    sa.Column('manifest_sha256', sa.String(length=64), nullable=False),
    sa.Column('size_bytes', sa.Integer(), nullable=False),
    sa.Column('files', sa.Integer(), nullable=False),
    sa.Column('risk_level', sa.String(length=8), nullable=True),
    sa.Column('post_deleted', sa.Boolean(), nullable=True),
    sa.ForeignKeyConstraint(['analysis_id'], ['analyses.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('evidence_index', schema=None) as batch_op:
        batch_op.create_index('ix_evidence_index_analysis', ['analysis_id'], unique=False)

    with op.batch_alter_table('analyses', schema=None) as batch_op:
        batch_op.add_column(sa.Column('needs_review', sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column('review_reasons', sa.JSON(none_as_null=True), nullable=True))
        batch_op.add_column(sa.Column('advertiser', sa.JSON(none_as_null=True), nullable=True))

    with op.batch_alter_table('registry_checks', schema=None) as batch_op:
        batch_op.add_column(sa.Column('result', sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column('key_type', sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column('confidence', sa.Float(), nullable=True))
        batch_op.add_column(sa.Column('needs_review', sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column('service', sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column('matched_row', sa.JSON(none_as_null=True), nullable=True))
        batch_op.add_column(sa.Column('registry_fetched_at', sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column('registry_sha256', sa.String(length=64), nullable=True))

    with op.batch_alter_table('violations', schema=None) as batch_op:
        batch_op.add_column(sa.Column('needs_review', sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column('confirmed', sa.Boolean(), nullable=True))



# Columns are dropped with plain ALTER TABLE ... DROP COLUMN (SQLite >= 3.35): a batch rebuild would
# DROP TABLE, and with PRAGMA foreign_keys=ON that cascades into the child rows.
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
    for table, columns in (
        ('violations', ('confirmed', 'needs_review')),
        ('registry_checks', ('registry_sha256', 'registry_fetched_at', 'matched_row', 'service', 'needs_review',
                             'confidence', 'key_type', 'result')),
        ('analyses', ('advertiser', 'review_reasons', 'needs_review')),
    ):
        for column in columns:
            op.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    op.execute(CURRENT_ANALYSES_VIEW)
    op.drop_index('ix_evidence_index_analysis', table_name='evidence_index')
    op.drop_table('evidence_index')
