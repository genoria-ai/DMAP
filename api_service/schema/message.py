"""Request schemas used by browser conversation streaming endpoints."""

from typing import Any, Dict, Optional
from pydantic import BaseModel, Field

from api_service.schema.limits import MAX_USER_TEXT_LENGTH


class AgentMessageStreamReq(BaseModel):
    """Request body for starting a new streaming `Run`."""

    message: str = Field(
        ...,
        min_length=1,
        max_length=MAX_USER_TEXT_LENGTH,
        description="User input for this run",
    )
    recursion_limit: int = Field(
        10000, ge=1, le=10000, description="LangGraph recursion limit"
    )
    locale: Optional[str] = Field(
        None,
        description="Frontend locale code (zh/en); retained for API compatibility",
    )
    locale_is_manual: Optional[bool] = Field(
        None,
        description="Whether the user explicitly selected the frontend locale",
    )
    run_id: Optional[str] = Field(
        None,
        description="Optional frontend-generated run identifier for reconnection",
    )
    artifact_context: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "Current Artifact Workspace context used by the agent to produce "
            "reviewable change proposals"
        ),
    )


class RunStopReq(BaseModel):
    """Request body for sending a stop signal to a `Run`."""

    reason: str = Field("user_stop", min_length=1, max_length=100)
    client_ts: Optional[str] = Field(
        None, description="Optional client-local timestamp for the stop request"
    )
