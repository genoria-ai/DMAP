"""Artifact table model replacing the legacy `t_session_file`.

This table centralizes file-artifact management at `Run` granularity.
"""

from typing import Optional
from uuid import UUID, uuid4
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Integer, Text, BigInteger, Index, UniqueConstraint
from sqlmodel import Field, SQLModel

from models.mixins import TimestampMixin, SoftDeleteMixin


class Artifact(TimestampMixin, SoftDeleteMixin, SQLModel, table=True):
    """Persist file metadata produced by a session or run."""

    __tablename__ = "t_artifact"
    __table_args__ = (
        UniqueConstraint("run_id", "storage_key", name="uq_t_artifact_run_storage_key"),
        Index("ix_t_artifact_session_run", "session_id", "run_id"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True)
    session_id: UUID = Field(foreign_key="t_session.id", index=True)
    run_id: Optional[UUID] = Field(default=None, foreign_key="t_run.id", index=True)
    # Object-storage location metadata.
    storage_key: str = Field(sa_column=Column(Text, nullable=False))
    file_name: str = Field(nullable=False)
    content_type: Optional[str] = Field(default=None)
    size_bytes: Optional[int] = Field(default=None, sa_column=Column(BigInteger))
    checksum: Optional[str] = Field(default=None)
    source_tool: Optional[str] = Field(default=None)
    # Artifact Workspace revision metadata. Existing rows are treated as v1 roots
    # by runtime compatibility patches and the Alembic backfill.
    root_artifact_id: Optional[UUID] = Field(
        default=None, foreign_key="t_artifact.id", index=True
    )
    parent_artifact_id: Optional[UUID] = Field(
        default=None, foreign_key="t_artifact.id", index=True
    )
    revision: int = Field(default=1, sa_column=Column(Integer, nullable=False, server_default="1"))
    is_current: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default="true"))
    editable: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default="true"))
    artifact_role: Optional[str] = Field(default=None)
    artifact_stage: Optional[str] = Field(default=None)
    validation_status: Optional[str] = Field(default=None)
    validation_findings: Optional[str] = Field(default=None, sa_column=Column(Text))
    # Access-control fields.
    visibility: str = Field(default="private", nullable=False)
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
