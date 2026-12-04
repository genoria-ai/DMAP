"""`Session` table model.

Stores session-level metadata; runtime resources live in `t_sandbox_session`.
"""

from typing import Optional
from uuid import UUID, uuid4

from sqlalchemy import Column, Text
from sqlmodel import Field, SQLModel

from models.mixins import TimestampMixin, SoftDeleteMixin


class Session(TimestampMixin, SoftDeleteMixin, SQLModel, table=True):
    """Record the session title, goal, owning user, and overall status."""

    __tablename__ = "t_session"

    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True)
    title: Optional[str] = Field(default="New Chat")
    goal: str = Field(sa_column=Column(Text))
    user_id: UUID = Field(foreign_key="t_user.id", index=True)
    status: str = Field(nullable=False, default="planning")
    # sandbox_id and bucket_name have moved to `t_sandbox_session`.
