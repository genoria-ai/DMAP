"""Tenant-level API key table model.

Only the SHA-256 hash is stored; the plaintext key is returned once at creation.
`key_prefix` stores the first eight plaintext characters for fast lookup and is
insufficient to reconstruct the full key.
"""

from typing import Optional
from uuid import UUID, uuid4
from datetime import datetime

from sqlalchemy import Column, DateTime, Index
from sqlmodel import Field, SQLModel

from models.mixins import TimestampMixin, SoftDeleteMixin


class ApiKey(TimestampMixin, SoftDeleteMixin, SQLModel, table=True):
    """Tenant-level API key metadata table."""

    __tablename__ = "t_api_key"
    __table_args__ = (
        Index("ix_t_api_key_prefix", "key_prefix"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True)
    tenant_id: UUID = Field(foreign_key="t_tenant.id", index=True, nullable=False)
    # sha256(key) as hex; key_prefix is the first eight plaintext characters,
    # allowing database lookup before the full hash comparison.
    key_hash: str = Field(nullable=False, unique=True, index=True)
    key_prefix: str = Field(nullable=False, max_length=16)
    name: Optional[str] = Field(default=None, max_length=100)
    is_active: bool = Field(default=True, nullable=False)
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    last_used_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
