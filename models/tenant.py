"""API tenant model bound to a virtual `t_user` for resource ownership.

Creating a tenant also creates a virtual User with nickname `<name> (API)` and
role `api_user`. Runs, sessions, and artifacts initiated by tenant API keys belong
to that virtual user, reusing existing user_id isolation without changing session
or artifact table structures.
"""

from typing import Optional
from uuid import UUID, uuid4

from sqlalchemy import Column, Text
from sqlmodel import Field, SQLModel

from models.mixins import TimestampMixin, SoftDeleteMixin


class Tenant(TimestampMixin, SoftDeleteMixin, SQLModel, table=True):
    """API tenant principal that owns rate limits and resources."""

    __tablename__ = "t_tenant"

    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True)
    name: str = Field(nullable=False, index=True)
    contact_email: Optional[str] = Field(default=None, sa_column=Column(Text))
    # Virtual User ownership: all tenant runs and sessions use this user_id.
    user_id: UUID = Field(foreign_key="t_user.id", index=True, unique=True)
    is_active: bool = Field(default=True, nullable=False)
    # Rate-limit quota (module L).
    requests_per_minute: int = Field(default=60, nullable=False)
    max_concurrent_runs: int = Field(default=5, nullable=False)
