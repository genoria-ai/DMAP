"""Schemas used by conversation CRUD endpoints."""

from uuid import UUID
from datetime import datetime
from pydantic import BaseModel, Field, ConfigDict

from api_service.schema.limits import MAX_USER_TEXT_LENGTH


class SessionCreateReq(BaseModel):
    """Request body for creating a conversation."""

    goal: str = Field(
        ...,
        min_length=1,
        max_length=MAX_USER_TEXT_LENGTH,
        description="Conversation goal or summary of the first message",
    )


class SessionUpdateReq(BaseModel):
    """Request body for renaming a conversation."""

    title: str = Field(
        ..., min_length=1, max_length=100, description="New session title"
    )


class SessionResp(BaseModel):
    """Serialized conversation object."""

    id: UUID
    title: str
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class SessionListItem(BaseModel):
    """Conversation-list item displayed in the sidebar."""

    id: UUID
    title: str
    updated_at: datetime
    active_run_id: UUID | None = None
    active_run_status: str | None = None
    activity_state: str | None = None
    activity_label: str | None = None
    status_message: str | None = None
    last_event_at: datetime | None = None
    last_activity_at: datetime | None = None
    seconds_since_activity: int | None = None
    is_stalled: bool = False
    stale_after_seconds: int | None = None


class SessionTitleGenReq(BaseModel):
    """Request body for AI-generated conversation titles."""

    message: str = Field(
        ...,
        min_length=1,
        max_length=MAX_USER_TEXT_LENGTH,
        description="User's first message",
    )


class SessionTitleGenResp(BaseModel):
    """Response containing a generated conversation title."""

    id: UUID
    title: str
    model_config = ConfigDict(from_attributes=True)


class SessionActivityResp(BaseModel):
    """Derived view of a conversation's current runtime state."""

    session_id: UUID
    active_run_id: UUID | None = None
    active_run_status: str | None = None
    activity_state: str | None = None
    activity_label: str | None = None
    status_message: str | None = None
    last_event_at: datetime | None = None
    last_activity_at: datetime | None = None
    seconds_since_activity: int | None = None
    is_stalled: bool = False
    stale_after_seconds: int | None = None
