"""`SandboxSession` model replacing legacy `session.sandbox_id/bucket_name`.

Tracks lifecycle and recovery metadata for each session sandbox.
"""

from typing import Optional
from uuid import UUID, uuid4
from datetime import datetime

from sqlalchemy import Column, DateTime
from sqlmodel import Field, SQLModel

from models.mixins import TimestampMixin


class SandboxSession(TimestampMixin, SQLModel, table=True):
    """Record session-level sandbox allocation and recovery state."""

    __tablename__ = "t_sandbox_session"

    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True)
    session_id: UUID = Field(
        foreign_key="t_session.id",
        unique=True,  # Each session may bind at most one sandbox.
        index=True,
    )
    sandbox_id: Optional[str] = Field(default=None)
    sandbox_state: str = Field(default="idle", nullable=False)
    # Object-storage prefix under the single-bucket, prefix-isolation strategy.
    storage_prefix: Optional[str] = Field(default=None)
    paused_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    resume_deadline: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    last_active_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
