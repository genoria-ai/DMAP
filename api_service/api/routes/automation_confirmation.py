"""Authenticated confirmation endpoint for an installed automation profile."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.api.deps import get_current_user
from api_service.common.response import success
from infra.automation_confirmation import (
    AutomationConfirmationError,
    confirm_automation_profile as persist_automation_profile_confirmation,
)
from infra.database import get_db
from models.user import User


router = APIRouter(prefix="/conversation", tags=["Session Conversation"])


class AutomationProfileConfirmationRequest(BaseModel):
    """A profile choice bound to the exact installed capability artifact."""

    profile_id: str
    profile_capability_sha256: str
    confirmation_fields: dict[str, bool]


@router.post("/{session_id}/automation-confirmation")
async def confirm_automation_profile(
    session_id: UUID,
    payload: AutomationProfileConfirmationRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Bind reviewed bytes to an authenticated installed AlphaTool profile.

    The caller cannot upload trusted hardware bindings or action manifests. The
    server creates those immutable artifacts from the latest approved Stage 1
    bundle after validating the selected profile and capability hash.
    """

    try:
        result = await persist_automation_profile_confirmation(
            db,
            session_id=session_id,
            user_id=current_user.id,
            profile_id=payload.profile_id,
            profile_capability_sha256=payload.profile_capability_sha256,
            confirmation_fields=payload.confirmation_fields,
        )
    except AutomationConfirmationError as exc:
        detail = str(exc)
        status_code = 404 if detail == "session not found" else 409
        raise HTTPException(status_code=status_code, detail=detail) from exc
    return success(data=result)


__all__ = [
    "AutomationProfileConfirmationRequest",
    "confirm_automation_profile",
    "router",
]
