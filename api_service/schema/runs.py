"""Schemas for the API-key-authenticated external `/v1/runs` API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from contracts.code_design import RunCodeDesignMetadata
from api_service.schema.limits import MAX_USER_TEXT_LENGTH


class CreateRunRequest(BaseModel):
    """Request body for creating a `Run` through the external API."""

    message: str = Field(
        ...,
        min_length=1,
        max_length=MAX_USER_TEXT_LENGTH,
        description="User input for this run",
    )
    session_id: Optional[UUID] = Field(
        default=None,
        description="Created automatically when omitted; goal=message[:200]",
    )
    recursion_limit: int = Field(
        10000, ge=1, le=10000, description="LangGraph recursion limit"
    )
    code_design: Optional[RunCodeDesignMetadata] = Field(
        default=None,
        description=(
            "Read-only compatibility field. Public callers may not provide "
            "code-design workflow metadata; the server derives it from trusted "
            "session artifacts."
        ),
    )


class RunActionRequest(BaseModel):
    """Request body for external resume and stop actions."""

    action: Literal["resume", "stop"] = Field(..., description="Action type")
    value: Optional[str] = Field(
        default=None,
        description=(
            "For resume, use 'approved' or user feedback; for stop, use the reason"
        ),
    )
    last_event_id: str = Field(
        default="0-0", description="Redis Stream cursor used when resuming"
    )


class RunUsage(BaseModel):
    """Aggregate usage statistics persisted on a `Run` row."""

    llm_input_tokens: int = 0
    llm_output_tokens: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    sandbox_compute_ms: int = 0
    duration_ms: int = 0


class RunResponse(BaseModel):
    """Serialized `Run` returned by the external API."""

    run_id: UUID
    session_id: UUID
    status: str
    stop_reason: Optional[str] = None
    error_message: Optional[str] = None
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    code_design: Optional[RunCodeDesignMetadata] = None
    release_attestation: Optional[dict[str, Any]] = None
    usage: RunUsage

    model_config = ConfigDict(from_attributes=True)


class RunFileItem(BaseModel):
    """Artifact item returned by `GET /v1/runs/{run_id}/files`."""

    artifact_id: UUID
    file_name: str
    key: str  # User-visible relative key with the session prefix removed.
    storage_key: str  # Public session-relative key; downloads use artifact_id.
    size_bytes: Optional[int] = None
    public_size_bytes: Optional[int] = None
    content_type: Optional[str] = None
    public_checksum: Optional[str] = None
    source_tool: Optional[str] = None
    created_at: datetime
