"""add document parse jobs

Revision ID: 9a1d6c2f5b77
Revises: 4f1c2b3a9d88
Create Date: 2026-05-08 13:30:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "9a1d6c2f5b77"
down_revision: Union[str, Sequence[str], None] = "4f1c2b3a9d88"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "t_document_parse_job",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("source_artifact_id", sa.UUID(), nullable=True),
        sa.Column("source_storage_key", sa.Text(), nullable=False),
        sa.Column("source_file_name", sa.String(), nullable=False),
        sa.Column("source_content_type", sa.String(), nullable=True),
        sa.Column("source_size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("storage_prefix", sa.Text(), nullable=False),
        sa.Column(
            "output_manifest",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("provider_job_id", sa.String(), nullable=True),
        sa.Column("retry_of_job_id", sa.UUID(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "is_deleted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["retry_of_job_id"], ["t_document_parse_job.id"]),
        sa.ForeignKeyConstraint(["session_id"], ["t_session.id"]),
        sa.ForeignKeyConstraint(["source_artifact_id"], ["t_artifact.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["t_user.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_t_document_parse_job_id"),
        "t_document_parse_job",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_t_document_parse_job_user_id"),
        "t_document_parse_job",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_t_document_parse_job_session_id"),
        "t_document_parse_job",
        ["session_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_t_document_parse_job_source_artifact_id"),
        "t_document_parse_job",
        ["source_artifact_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_t_document_parse_job_status"),
        "t_document_parse_job",
        ["status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_t_document_parse_job_provider_job_id"),
        "t_document_parse_job",
        ["provider_job_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_t_document_parse_job_retry_of_job_id"),
        "t_document_parse_job",
        ["retry_of_job_id"],
        unique=False,
    )
    op.create_index(
        "ix_t_document_parse_job_session_status",
        "t_document_parse_job",
        ["session_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_t_document_parse_job_user_session",
        "t_document_parse_job",
        ["user_id", "session_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_t_document_parse_job_user_session", table_name="t_document_parse_job")
    op.drop_index("ix_t_document_parse_job_session_status", table_name="t_document_parse_job")
    op.drop_index(op.f("ix_t_document_parse_job_retry_of_job_id"), table_name="t_document_parse_job")
    op.drop_index(op.f("ix_t_document_parse_job_provider_job_id"), table_name="t_document_parse_job")
    op.drop_index(op.f("ix_t_document_parse_job_status"), table_name="t_document_parse_job")
    op.drop_index(op.f("ix_t_document_parse_job_source_artifact_id"), table_name="t_document_parse_job")
    op.drop_index(op.f("ix_t_document_parse_job_session_id"), table_name="t_document_parse_job")
    op.drop_index(op.f("ix_t_document_parse_job_user_id"), table_name="t_document_parse_job")
    op.drop_index(op.f("ix_t_document_parse_job_id"), table_name="t_document_parse_job")
    op.drop_table("t_document_parse_job")
