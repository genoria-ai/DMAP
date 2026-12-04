"""User-profile routes related to authentication.

Auth0 handles login, refresh, and token issuance. The backend retains only
lightweight profile endpoints for reading the local user record and syncing
Auth0 claims back to the database.
"""

from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.api.deps import get_current_user
from api_service.common.response import success
from api_service.schema.auth import UserResponse
from api_service.service.auth import sync_user_profile
from infra.database import get_db
from models.user import User

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/me")
async def get_me(
    current_user: User = Depends(get_current_user),
):
    """Return the current authenticated user's local profile."""
    return success(
        data=UserResponse(
            id=current_user.id,
            email=current_user.email,
            nickname=current_user.nickname,
            avatar=current_user.avatar,
            role=current_user.role,
        )
    )


class SyncProfileRequest(BaseModel):
    """Subset of Auth0 profile fields synchronized to the local user table."""

    email: Optional[str] = None
    nickname: Optional[str] = None
    name: Optional[str] = None
    picture: Optional[str] = None


@router.post("/me/sync")
async def sync_me(
    body: SyncProfileRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Persist the current user's latest Auth0 profile fields locally.

    The frontend calls this endpoint after authentication so the nickname,
    email address, avatar, and related fields remain aligned with the upstream
    identity provider without recreating the local user record.
    """
    updated_user = await sync_user_profile(
        db,
        user=current_user,
        email=body.email,
        nickname=body.nickname or body.name,
        avatar=body.picture,
    )

    return success(
        data=UserResponse(
            id=updated_user.id,
            email=updated_user.email,
            nickname=updated_user.nickname,
            avatar=updated_user.avatar,
            role=updated_user.role,
        )
    )
