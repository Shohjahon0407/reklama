"""Track collection cycles and store local channel avatars."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("sources", sa.Column("avatar_path", sa.Text(), nullable=True))
    op.add_column("sources", sa.Column("avatar_url", sa.Text(), nullable=True))
    op.create_table(
        "scan_cycles",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("request_key", sa.String(16), unique=True),
        sa.Column("requested_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime()),
        sa.Column("finished_at", sa.DateTime()),
        sa.Column("channel", sa.String(64)),
        sa.Column("total_channels", sa.Integer(), nullable=False),
        sa.Column("checked_channels", sa.Integer(), nullable=False),
        sa.Column("active_posts", sa.Integer(), nullable=False),
        sa.Column("new_posts", sa.Integer(), nullable=False),
        sa.Column("failed_channels", sa.Integer(), nullable=False),
    )
    op.create_index("ix_scan_cycles_requested_at", "scan_cycles", ["requested_at"])


def downgrade():
    op.drop_table("scan_cycles")
    op.drop_column("sources", "avatar_url")
    op.drop_column("sources", "avatar_path")
