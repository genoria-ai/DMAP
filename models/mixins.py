"""Timestamp and soft-delete mixins shared by table models."""

from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime
from sqlalchemy.sql import func, text
from sqlmodel import Field, SQLModel


class TimestampMixin(SQLModel, table=False):
    """Add `created_at` and `updated_at` fields to a model."""

    created_at: datetime = Field(
        default=None,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now(), "nullable": False},
    )
    updated_at: datetime = Field(
        default=None,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={
            "server_default": func.now(),
            "onupdate": func.now(),
            "nullable": False,
        },
    )


class SoftDeleteMixin(SQLModel, table=False):
    """Add soft-delete fields to a model."""

    is_deleted: bool = Field(
        default=False,
        sa_type=Boolean,
        sa_column_kwargs={"nullable": False, "server_default": text("false")},
    )
    deleted_at: Optional[datetime] = Field(
        default=None,
        sa_type=DateTime(timezone=True),
    )
