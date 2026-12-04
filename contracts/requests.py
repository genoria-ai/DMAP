"""Request structures passed between services through the Redis `Run` queue."""

from typing import Any, Dict, Optional
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from contracts.code_design import RunCodeDesignMetadata


# Resume spans a committed DB state transition and a Redis queue write. The
# worker uses this explicit intent only when it must recover a pending resume;
# it must never synthesize a resume payload from a run row.
RESUME_INTENT_KEY_PREFIX = "run:resume_intent:"
PENDING_RESUME_RECOVERY_CLAIM_PREFIX = "run:pending_resume_recovery:"


def resume_intent_key(run_id: UUID | str) -> str:
    """Return the Redis key carrying one replayable resume request."""

    return f"{RESUME_INTENT_KEY_PREFIX}{run_id}"


class RunRequest(BaseModel):
    """Queue payload consumed by a worker to create or resume a `Run`.

    For a new `Run`, `goal` contains the original user message. A resume
    request may leave it empty because the worker restores graph state from
    the checkpoint and needs only `resume_value` to continue execution.
    """

    run_id: UUID
    # Stable identity for one fresh/resume queue segment. The API serializes
    # this value into Redis, so duplicate delivery of the same queue payload is
    # idempotent while a later human resume receives a new identity.
    execution_segment_id: UUID = Field(default_factory=uuid4)
    session_id: UUID
    user_id: UUID
    tenant_id: Optional[UUID] = None
    goal: str
    code_design: Optional[RunCodeDesignMetadata] = None
    artifact_context: Optional[Dict[str, Any]] = None
    is_resume: bool = False
    resume_value: Optional[str] = None  # "approved" or user feedback text
    recursion_limit: int = 10000
    # Frontend UI language hint ("zh"/"en") + whether the user manually toggled it.
    # The worker's router uses these to resolve response_language (manual override
    # wins over auto-detection from the message).
    ui_locale: Optional[str] = None
    locale_is_manual: Optional[bool] = None
