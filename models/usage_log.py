"""Detailed usage-log model for LLM calls, tool calls, and sandbox compute.

This append-only table has created_at without updated_at or soft deletion.
High-volume runtime writes are batched asynchronously to avoid blocking the main
event loop.
"""

from typing import Optional
from uuid import UUID, uuid4
from datetime import datetime

from sqlalchemy import Column, DateTime, Index, Integer
from sqlmodel import Field, SQLModel


class UsageLog(SQLModel, table=True):
    """Record detailed LLM and tool usage events."""

    __tablename__ = "t_usage_log"
    __table_args__ = (
        Index("idx_usage_log_run_id", "run_id"),
        Index("idx_usage_log_created_at", "created_at"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True)
    run_id: UUID = Field(foreign_key="t_run.id", nullable=False)
    # event_type: llm_call | tool_call | sandbox_compute | ...
    event_type: str = Field(max_length=50, nullable=False)
    model: Optional[str] = Field(default=None, max_length=100)
    node_name: Optional[str] = Field(default=None, max_length=100)
    tool_name: Optional[str] = Field(default=None, max_length=100)

    input_tokens: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, default=0)
    )
    output_tokens: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, default=0)
    )
    duration_ms: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, default=0)
    )

    created_at: datetime = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default="now()",
        ),
    )
