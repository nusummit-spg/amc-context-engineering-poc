"""Durable correction patches (feedback repair survives restarts and is shared by every worker).

Revision ID: 018_correction_patches_durable
Revises: 017_query_evidence_feedback_v40

Mirrors app/schemas/correction_patches_table.py. Before this table the serving copy of a promoted patch lived only
in process memory when Redis was absent, so it stopped serving after a restart while the issue stayed RESOLVED.
"""
from alembic import op
import sqlalchemy as sa

revision = '018_correction_patches_durable'
down_revision = '017_query_evidence_feedback_v40'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'correction_patches',
        sa.Column('patch_id', sa.String(64), primary_key=True),
        sa.Column('entity_id', sa.String(256), nullable=False),
        sa.Column('attribute', sa.String(64), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('payload_json', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.String(40), nullable=False),
    )
    op.create_index('idx_correction_patches_entity_attr', 'correction_patches', ['entity_id', 'attribute'])
    op.create_index('idx_correction_patches_updated', 'correction_patches', ['updated_at'])


def downgrade():
    op.drop_index('idx_correction_patches_updated', table_name='correction_patches')
    op.drop_index('idx_correction_patches_entity_attr', table_name='correction_patches')
    op.drop_table('correction_patches')
