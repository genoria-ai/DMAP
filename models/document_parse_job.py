"""Document parse job metadata.

The actual parsed files live in object storage. This table tracks lifecycle,
ownership, source file, and the parse bundle manifest for session-scoped access.
"""

from datetime import datetime
from typing import Optional
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, Column, DateTime, Index, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from contracts.enums import DocumentParseJobStatus
from models.mixins import SoftDeleteMixin, TimestampMixin


class DocumentParseJob(TimestampMixin, SoftDeleteMixin, SQLModel, table=True):
    """Tracks one PDF/document parsing job and its output bundle."""

    __tablename__ = "t_document_parse_job"
    __table_args__ = (
        Index("ix_t_document_parse_job_session_status", "session_id", "status"),
        Index("ix_t_document_parse_job_user_session", "user_id", "session_id"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True)
    user_id: UUID = Field(foreign_key="t_user.id", index=True)
    session_id: UUID = Field(foreign_key="t_session.id", index=True)
    source_artifact_id: Optional[UUID] = Field(
        default=None,
        foreign_key="t_artifact.id",
        index=True,
    )
    source_storage_key: str = Field(sa_column=Column(Text, nullable=False))
    source_file_name: str = Field(nullable=False)
    source_content_type: Optional[str] = Field(default=None)
    source_size_bytes: Optional[int] = Field(default=None, sa_column=Column(BigInteger))

    status: str = Field(
        default=DocumentParseJobStatus.QUEUED.value,
        nullable=False,
        index=True,
    )
    storage_prefix: str = Field(sa_column=Column(Text, nullable=False))
    output_manifest: Optional[dict] = Field(
        default=None,
        sa_column=Column(JSONB, nullable=True),
    )
    error_message: Optional[str] = Field(default=None, sa_column=Column(Text))

    provider: str = Field(default="mineru", nullable=False)
    provider_job_id: Optional[str] = Field(default=None, index=True)
    retry_of_job_id: Optional[UUID] = Field(
        default=None,
        foreign_key="t_document_parse_job.id",
        index=True,
    )

    started_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True)),
    )
    completed_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True)),
    )
