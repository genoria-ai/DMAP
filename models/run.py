"""`Run` table model.

Each user-message execution corresponds to one `Run`; sandbox state lives in a
separate table.
"""

from typing import Optional
from uuid import UUID, uuid4
from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from models.mixins import TimestampMixin, SoftDeleteMixin


class Run(TimestampMixin, SoftDeleteMixin, SQLModel, table=True):
    """Record lifecycle, errors, and aggregate usage for one execution."""

    __tablename__ = "t_run"

    # `id` is the run_id; no separate string run_id field is retained.
    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True)
    session_id: UUID = Field(foreign_key="t_session.id", index=True)
    user_id: UUID = Field(foreign_key="t_user.id", index=True)
    status: str = Field(default="pending", nullable=False, index=True)

    stop_reason: Optional[str] = Field(default=None, sa_column=Column(Text))
    stopped_by: Optional[UUID] = Field(default=None, foreign_key="t_user.id")
    error_message: Optional[str] = Field(default=None, sa_column=Column(Text))

    started_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    ended_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )

    # Worker claim metadata for crash recovery and stale-run handling.
    worker_id: Optional[str] = Field(default=None)
    claimed_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    # Identity of the fresh/resume queue segment currently authorized to claim
    # this run. A stale queue payload cannot claim a later pending segment.
    execution_segment_id: Optional[UUID] = Field(default=None)
    # sandbox_policy, sandbox_paused_at, and sandbox_resume_deadline were removed.

    # Phase 5 code-design workflow linkage. These nullable fields let multiple
    # isolated build/review/repair runs belong to the same v9 workflow while
    # leaving ordinary chat runs unchanged.
    code_design_workflow_id: Optional[str] = Field(default=None, index=True)
    code_design_stage: Optional[str] = Field(default=None, index=True)
    code_design_run_kind: Optional[str] = Field(default=None, index=True)
    code_design_parent_run_id: Optional[UUID] = Field(
        default=None,
        foreign_key="t_run.id",
        index=True,
    )
    code_design_input_manifest: Optional[dict] = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    code_design_output_bundle: Optional[dict] = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )

    # Aggregate usage fields persisted by RunUsageAccumulator at termination.
    llm_input_tokens: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, default=0)
    )
    llm_output_tokens: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, default=0)
    )
    llm_calls: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, default=0)
    )
    tool_calls: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, default=0)
    )
    sandbox_compute_ms: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, default=0)
    )
    duration_ms: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, default=0)
    )

    # Biosafety governance: persist the complete state.biosafety snapshot at
    # termination for audit replay.
    biosafety_snapshot: Optional[dict] = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )

    # Immutable evidence tying the executing worker/sandbox to the built
    # release. This is populated at each fresh/resumed execution segment and
    # retained for browser-gate replay.
    release_attestation: Optional[dict] = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
