"""Public schemas for document parse jobs."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

class DocumentParseCreateReq(BaseModel):
    """Create a parse job for a session-scoped uploaded document."""

    session_id: UUID
    source_key: str = Field(
        ...,
        min_length=1,
        description="Session-relative source file key, e.g. uploads/protocol.pdf",
    )
    language_mode: str | None = Field(default="auto")


class DocumentParseJobResp(BaseModel):
    """Browser-safe document parse job response.

    Object-storage coordinates and parser-provider request metadata remain
    server-side.  The browser needs only session-relative keys and lifecycle
    information to render, preview, and retry a parse job.
    """

    id: UUID
    session_id: UUID
    source_artifact_id: UUID | None = None
    source_key: str
    source_file_name: str
    source_content_type: str | None = None
    source_size_bytes: int | None = None
    status: str
    output_manifest: dict[str, Any] | None = None
    error_message: str | None = None
    retry_of_job_id: UUID | None = None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None


class DocumentParseRetryResp(BaseModel):
    """Retry response containing the newly queued job."""

    job: DocumentParseJobResp
