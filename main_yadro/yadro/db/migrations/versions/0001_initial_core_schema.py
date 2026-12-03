"""initial core schema

Revision ID: 0001
Revises: 
Create Date: 2026-12-01 19:34:48.573058
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0001'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


CURRENT_ANALYSES_VIEW = """
CREATE VIEW current_analyses AS
SELECT a.* FROM analyses a
JOIN (
    SELECT gate, item_id, MAX(id) AS id FROM analyses
    WHERE status = 'done' AND "trigger" NOT IN ('eval', 'dry')
    GROUP BY gate, item_id
) latest ON latest.id = a.id
"""


def upgrade() -> None:
    op.create_table('eval_runs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('labels_sha256', sa.String(length=64), nullable=True),
    sa.Column('split', sa.String(length=16), nullable=True),
    sa.Column('n_items', sa.Integer(), nullable=False),
    sa.Column('rules_version', sa.String(length=32), nullable=True),
    sa.Column('pipeline_version', sa.String(length=32), nullable=True),
    sa.Column('models', sa.JSON(), nullable=False),
    sa.Column('metrics', sa.JSON(), nullable=False),
    sa.Column('report_path', sa.Text(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('extractions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('media_sha256', sa.String(length=64), nullable=False),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('frame_index', sa.Integer(), nullable=False),
    sa.Column('extractor_version', sa.String(length=32), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('visual_description', sa.Text(), nullable=True),
    sa.Column('language', sa.String(length=16), nullable=True),
    sa.Column('provider', sa.String(length=32), nullable=True),
    sa.Column('model', sa.String(length=64), nullable=True),
    sa.Column('meta', sa.JSON(), nullable=False),
    sa.Column('tokens_in', sa.Integer(), nullable=False),
    sa.Column('tokens_out', sa.Integer(), nullable=False),
    sa.Column('cost_usd', sa.Float(), nullable=False),
    sa.Column('duration_ms', sa.Integer(), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('media_sha256', 'kind', 'frame_index', 'extractor_version', name='uq_extractions_key')
    )
    op.create_table('queue_state',
    sa.Column('gate', sa.String(length=32), nullable=False),
    sa.Column('item_id', sa.String(length=64), nullable=False),
    sa.Column('snapshot_id', sa.String(length=32), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('claimed_at', sa.DateTime(), nullable=True),
    sa.Column('next_attempt_at', sa.DateTime(), nullable=True),
    sa.Column('last_analysis_id', sa.Integer(), nullable=True),
    sa.PrimaryKeyConstraint('gate', 'item_id', name='pk_queue_state')
    )
    op.create_table('analyses',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('item_id', sa.String(length=64), nullable=False),
    sa.Column('gate', sa.String(length=32), nullable=False),
    sa.Column('evidence_snapshot_id', sa.String(length=32), nullable=True),
    sa.Column('trigger', sa.String(length=16), nullable=False),
    sa.Column('eval_run_id', sa.Integer(), nullable=True),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('is_ad', sa.Boolean(), nullable=True),
    sa.Column('ad_confidence', sa.Float(), nullable=True),
    sa.Column('categories', sa.JSON(), nullable=False),
    sa.Column('advertiser_guess', sa.Text(), nullable=True),
    sa.Column('risk_level', sa.String(length=8), nullable=True),
    sa.Column('risk_score', sa.Float(), nullable=True),
    sa.Column('summary_uz', sa.Text(), nullable=True),
    sa.Column('combined_text', sa.Text(), nullable=True),
    sa.Column('language_stats', sa.JSON(), nullable=False),
    sa.Column('media_not_analyzed', sa.Boolean(), nullable=False),
    sa.Column('media_gaps', sa.JSON(), nullable=False),
    sa.Column('prefilter', sa.JSON(), nullable=False),
    sa.Column('candidate_rules', sa.JSON(), nullable=False),
    sa.Column('dropped_violations', sa.JSON(), nullable=False),
    sa.Column('stages', sa.JSON(), nullable=False),
    sa.Column('rules_version', sa.String(length=32), nullable=True),
    sa.Column('pipeline_version', sa.String(length=32), nullable=True),
    sa.Column('models', sa.JSON(), nullable=False),
    sa.Column('cost_usd', sa.Float(), nullable=False),
    sa.Column('tokens_in', sa.Integer(), nullable=False),
    sa.Column('tokens_out', sa.Integer(), nullable=False),
    sa.Column('cache_read_tokens', sa.Integer(), nullable=False),
    sa.Column('duration_ms', sa.Integer(), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['eval_run_id'], ['eval_runs.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('analyses', schema=None) as batch_op:
        batch_op.create_index('ix_analyses_item', ['gate', 'item_id', 'id'], unique=False)
        batch_op.create_index('ix_analyses_rules_version', ['rules_version'], unique=False)
        batch_op.create_index('ix_analyses_status', ['status'], unique=False)

    op.create_table('api_calls',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('analysis_id', sa.Integer(), nullable=True),
    sa.Column('stage', sa.String(length=32), nullable=False),
    sa.Column('provider', sa.String(length=32), nullable=False),
    sa.Column('model', sa.String(length=64), nullable=False),
    sa.Column('request_hash', sa.String(length=64), nullable=False),
    sa.Column('from_cache', sa.Boolean(), nullable=False),
    sa.Column('tokens_in', sa.Integer(), nullable=False),
    sa.Column('tokens_out', sa.Integer(), nullable=False),
    sa.Column('thinking_tokens', sa.Integer(), nullable=False),
    sa.Column('cached_tokens', sa.Integer(), nullable=False),
    sa.Column('audio_seconds', sa.Float(), nullable=True),
    sa.Column('cost_usd', sa.Float(), nullable=False),
    sa.Column('duration_ms', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('response_json', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['analysis_id'], ['analyses.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('api_calls', schema=None) as batch_op:
        batch_op.create_index('ix_api_calls_analysis', ['analysis_id'], unique=False)
        batch_op.create_index('ix_api_calls_request_hash', ['request_hash'], unique=False)

    op.create_table('chunks',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('analysis_id', sa.Integer(), nullable=False),
    sa.Column('ord', sa.Integer(), nullable=False),
    sa.Column('source_id', sa.String(length=128), nullable=False),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('media_sha256', sa.String(length=64), nullable=True),
    sa.Column('frame_index', sa.Integer(), nullable=True),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('text_latin', sa.Text(), nullable=True),
    sa.Column('visual_description', sa.Text(), nullable=True),
    sa.Column('language', sa.String(length=16), nullable=True),
    sa.Column('extraction_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['analysis_id'], ['analyses.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['extraction_id'], ['extractions.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('analysis_id', 'source_id', name='uq_chunks_analysis_source')
    )
    op.create_table('registry_checks',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('analysis_id', sa.Integer(), nullable=False),
    sa.Column('entity_type', sa.String(length=32), nullable=False),
    sa.Column('entity_value', sa.Text(), nullable=False),
    sa.Column('registry', sa.String(length=32), nullable=False),
    sa.Column('matched', sa.Boolean(), nullable=False),
    sa.Column('match_method', sa.String(length=16), nullable=True),
    sa.Column('score', sa.Float(), nullable=True),
    sa.Column('match_details', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['analysis_id'], ['analyses.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('registry_checks', schema=None) as batch_op:
        batch_op.create_index('ix_registry_checks_analysis', ['analysis_id'], unique=False)

    op.create_table('violations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('analysis_id', sa.Integer(), nullable=False),
    sa.Column('rule_id', sa.String(length=64), nullable=False),
    sa.Column('category', sa.String(length=32), nullable=False),
    sa.Column('severity', sa.String(length=8), nullable=False),
    sa.Column('severity_base', sa.String(length=8), nullable=True),
    sa.Column('evidence_quote', sa.Text(), nullable=False),
    sa.Column('evidence_source', sa.String(length=128), nullable=True),
    sa.Column('matched_source', sa.String(length=128), nullable=True),
    sa.Column('verified_evidence', sa.Boolean(), nullable=False),
    sa.Column('match_score', sa.Float(), nullable=True),
    sa.Column('match_method', sa.String(length=16), nullable=True),
    sa.Column('match_start', sa.Integer(), nullable=True),
    sa.Column('match_end', sa.Integer(), nullable=True),
    sa.Column('matched_text', sa.Text(), nullable=True),
    sa.Column('explanation', sa.Text(), nullable=True),
    sa.Column('confidence', sa.Float(), nullable=False),
    sa.Column('source_refs', sa.JSON(), nullable=False),
    sa.Column('source_verified', sa.Boolean(), nullable=False),
    sa.Column('fine_ref', sa.String(length=128), nullable=True),
    sa.Column('registry_check_ids', sa.JSON(), nullable=False),
    sa.ForeignKeyConstraint(['analysis_id'], ['analyses.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('violations', schema=None) as batch_op:
        batch_op.create_index('ix_violations_analysis', ['analysis_id'], unique=False)
        batch_op.create_index('ix_violations_rule', ['rule_id'], unique=False)

    op.create_table('reviews',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('violation_id', sa.Integer(), nullable=False),
    sa.Column('reviewer', sa.String(length=128), nullable=False),
    sa.Column('decision', sa.String(length=16), nullable=False),
    sa.Column('comment', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("decision IN ('confirmed', 'rejected', 'needs_expert')", name='ck_reviews_decision'),
    sa.ForeignKeyConstraint(['violation_id'], ['violations.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.execute(CURRENT_ANALYSES_VIEW)


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS current_analyses")
    op.drop_table('reviews')
    with op.batch_alter_table('violations', schema=None) as batch_op:
        batch_op.drop_index('ix_violations_rule')
        batch_op.drop_index('ix_violations_analysis')

    op.drop_table('violations')
    with op.batch_alter_table('registry_checks', schema=None) as batch_op:
        batch_op.drop_index('ix_registry_checks_analysis')

    op.drop_table('registry_checks')
    op.drop_table('chunks')
    with op.batch_alter_table('api_calls', schema=None) as batch_op:
        batch_op.drop_index('ix_api_calls_request_hash')
        batch_op.drop_index('ix_api_calls_analysis')

    op.drop_table('api_calls')
    with op.batch_alter_table('analyses', schema=None) as batch_op:
        batch_op.drop_index('ix_analyses_status')
        batch_op.drop_index('ix_analyses_rules_version')
        batch_op.drop_index('ix_analyses_item')

    op.drop_table('analyses')
    op.drop_table('queue_state')
    op.drop_table('extractions')
    op.drop_table('eval_runs')
