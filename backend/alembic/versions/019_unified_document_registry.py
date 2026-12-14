"""Unified document registry, document versions, and ingest jobs tables.

Revision ID: 019_unified_document_registry
Revises: 018_correction_patches_durable
Create Date: 2026-12-11 17:15:00
"""

from alembic import op
import sqlalchemy as sa


revision = "019_unified_document_registry"
down_revision = "018_correction_patches_durable"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())

    if "documents" not in existing:
        op.create_table(
            "documents",
            sa.Column("document_id", sa.String(length=64), primary_key=True),
            sa.Column("source_id", sa.String(length=64), nullable=False),
            sa.Column("document_version_id", sa.String(length=64), nullable=False),
            sa.Column("source_type", sa.String(length=32), nullable=False, server_default="manual_upload"),
            sa.Column("canonical_path", sa.Text(), nullable=False),
            sa.Column("filename", sa.String(length=256), nullable=False),
            sa.Column("ext", sa.String(length=16), nullable=False),
            sa.Column("source_url", sa.Text(), nullable=True),
            sa.Column("content_sha256", sa.String(length=64), nullable=False),
            sa.Column("file_size_bytes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("corpus_version", sa.String(length=64), nullable=False, server_default="v2_baseline_20260814"),
            sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("vector_synced", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            sa.Column("graph_synced", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="active"),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("uploaded_by", sa.String(length=120), nullable=True),
            sa.Column("metadata_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.String(length=40), nullable=False),
            sa.Column("updated_at", sa.String(length=40), nullable=False),
            sa.Column("deleted_at", sa.String(length=40), nullable=True),
        )
        op.create_index("ix_documents_source_id", "documents", ["source_id"], unique=True)
        op.create_index("ix_documents_document_version_id", "documents", ["document_version_id"])
        op.create_index("ix_documents_content_sha256", "documents", ["content_sha256"])
        op.create_index("ix_documents_corpus_version", "documents", ["corpus_version"])
        op.create_index("ix_documents_status", "documents", ["status"])
        op.create_index("ix_documents_status_corpus", "documents", ["status", "corpus_version"])

    if "document_versions" not in existing:
        op.create_table(
            "document_versions",
            sa.Column("document_version_id", sa.String(length=64), primary_key=True),
            sa.Column("document_id", sa.String(length=64), nullable=False),
            sa.Column("source_id", sa.String(length=64), nullable=False),
            sa.Column("content_sha256", sa.String(length=64), nullable=False),
            sa.Column("canonical_path", sa.Text(), nullable=False),
            sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
            sa.Column("created_at", sa.String(length=40), nullable=False),
            sa.Column("superseded_at", sa.String(length=40), nullable=True),
        )
        op.create_index("ix_document_versions_document_id", "document_versions", ["document_id"])
        op.create_index("ix_document_versions_source_id", "document_versions", ["source_id"])
        op.create_index("ix_document_versions_status", "document_versions", ["status"])

    if "ingest_jobs" not in existing:
        op.create_table(
            "ingest_jobs",
            sa.Column("job_id", sa.String(length=64), primary_key=True),
            sa.Column("source", sa.String(length=64), nullable=False, server_default="manual_upload"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="queued"),
            sa.Column("stage", sa.String(length=64), nullable=False, server_default="queued"),
            sa.Column("docs_total", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("docs_done", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("chunks_added", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("errors_json", sa.Text(), nullable=True),
            sa.Column("file_paths_json", sa.Text(), nullable=True),
            sa.Column("triggered_by", sa.String(length=120), nullable=True),
            sa.Column("started_at", sa.String(length=40), nullable=True),
            sa.Column("finished_at", sa.String(length=40), nullable=True),
            sa.Column("created_at", sa.String(length=40), nullable=False),
        )
        op.create_index("ix_ingest_jobs_status", "ingest_jobs", ["status"])


def downgrade() -> None:
    op.drop_table("ingest_jobs")
    op.drop_table("document_versions")
    op.drop_table("documents")
