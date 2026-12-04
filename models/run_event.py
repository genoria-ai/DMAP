"""`RunEvent` table model replacing the legacy `t_agent_event`.

This is an append-only immutable event log without `updated_at` or soft deletion.
"""

from typing import Optional
from uuid import UUID, uuid4
from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import SQLModel, Field


class RunEvent(SQLModel, table=True):
    """Persist `Run`-level events for history replay and auditing."""

    __tablename__ = "t_run_event"

    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True)
    run_id: UUID = Field(foreign_key="t_run.id", index=True)
    # Do not duplicate `session_id`; join through `run_id` when needed.
    event_type: str = Field(nullable=False)
    seq: int = Field(sa_column=Column(Integer, nullable=False, default=0))
    payload: dict = Field(default_factory=dict, sa_column=Column(JSONB))

    # Indexed fields used to filter tool events.
    tool_name: Optional[str] = Field(default=None, index=True)
    tool_status: Optional[str] = Field(default=None)
    started_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    finished_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    duration_ms: Optional[int] = Field(default=None, sa_column=Column(Integer))

    # Append-only: retain created_at without update or soft-delete semantics.
    created_at: datetime = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=func.now(),
        ),
    )
