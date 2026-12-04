"""User table model."""

from typing import Optional
from uuid import UUID, uuid4
from datetime import datetime

from sqlalchemy import DateTime
from sqlmodel import Field, SQLModel

from models.mixins import TimestampMixin, SoftDeleteMixin


class User(TimestampMixin, SoftDeleteMixin, SQLModel, table=True):
    """Record local identity, display profile, and login status."""
    __tablename__ = "t_user"

    id: UUID = Field(primary_key=True, default_factory=uuid4)
    auth0_sub: Optional[str] = Field(default=None, unique=True, index=True)
    nickname: Optional[str] = Field(default=None)
    email: Optional[str] = Field(default=None)
    avatar: Optional[str] = Field(default=None)
    is_active: bool = Field(default=True)
    role: str = Field(default="user")
    last_login_at: Optional[datetime] = Field(
        default=None, sa_type=DateTime(timezone=True)
    )
