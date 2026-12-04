"""Message table model.

Session messages are ordered by `session_id + seq` and may reference a `Run`.
"""

from typing import Optional
from uuid import UUID, uuid4

from sqlalchemy import Column, Integer, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from models.mixins import TimestampMixin, SoftDeleteMixin


class Message(TimestampMixin, SoftDeleteMixin, SQLModel, table=True):
    """Persist user, AI, and system messages."""
    __tablename__ = "t_message"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    session_id: UUID = Field(foreign_key="t_session.id", index=True)
    run_id: Optional[UUID] = Field(default=None, foreign_key="t_run.id", index=True)
    role: str = Field(nullable=False)
    content: dict = Field(sa_column=Column(JSONB))
    seq: int = Field(sa_column=Column(Integer, nullable=False))
    feedback: Optional[str] = Field(default=None)
