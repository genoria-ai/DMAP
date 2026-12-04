"""
FastAPI dependencies for authentication.

Supports Auth0 (production) and bypass mode (local deployment).
Set AUTH_ENABLED=false to skip all auth checks.
"""

import os
from typing import Optional

from fastapi import Depends, Header
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.user import User
from models.tenant import Tenant
from models.api_key import ApiKey
from infra.database import get_db
from api_service.core.security import (
    verify_access_token,
    verify_api_key,
    AUTH_ENABLED,
)
from api_service.service.auth import get_or_create_user_by_auth0_sub
from api_service.common.exceptions import ResponseError
from api_service.common.error_codes import ErrorCode


async def get_current_user(
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
) -> User:
    """
    Get current authenticated user.

    AUTH_ENABLED=false: return/create a dev user without token check.
    AUTH_ENABLED=true: full Auth0 JWT verification.
    """
    if not AUTH_ENABLED:
        # Bypass mode — return dev user
        dev_claims = {"sub": "dev-user", "email": "dev@local"}
        user = await get_or_create_user_by_auth0_sub(db, "dev-user", dev_claims)
        return user

    # --- Auth0 mode ---
    if not authorization:
        raise ResponseError(
            error_code=ErrorCode.AUTH_FAILED.value,
            message="Missing authorization header",
            status_code=401,
        )

    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise ResponseError(
            error_code=ErrorCode.AUTH_FAILED.value,
            message="Invalid authorization header format",
            status_code=401,
        )

    token = parts[1]

    try:
        claims = await verify_access_token(token)
    except Exception:
        raise ResponseError(
            error_code=ErrorCode.INVALID_TOKEN.value,
            message="Invalid or expired token",
            status_code=401,
        )

    auth0_sub = claims.get("sub")
    if not auth0_sub:
        raise ResponseError(
            error_code=ErrorCode.INVALID_TOKEN.value,
            message="Token missing sub claim",
            status_code=401,
        )

    user = await get_or_create_user_by_auth0_sub(db, auth0_sub, claims)

    if not user.is_active:
        raise ResponseError(
            error_code=ErrorCode.USER_DISABLED.value,
            message="User account is disabled",
            status_code=401,
        )

    return user


async def get_current_tenant(
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    db: AsyncSession = Depends(get_db),
) -> tuple[Tenant, User]:
    """Validate X-API-Key and return the associated tenant and virtual user.

    Every API-key request maps to the tenant's bound virtual user, reusing the
    existing user_id isolation path for sessions, runs, and artifacts.
    """
    if not x_api_key:
        raise ResponseError(
            error_code=ErrorCode.AUTH_FAILED.value,
            message="Missing X-API-Key header",
            status_code=401,
        )

    result = await verify_api_key(db, x_api_key)
    if result is None:
        raise ResponseError(
            error_code=ErrorCode.INVALID_TOKEN.value,
            message="Invalid or revoked API key",
            status_code=401,
        )

    _api_key, tenant = result

    stmt = select(User).where(User.id == tenant.user_id)
    virtual_user = (await db.execute(stmt)).scalars().first()
    if virtual_user is None or not virtual_user.is_active:
        raise ResponseError(
            error_code=ErrorCode.USER_DISABLED.value,
            message="Tenant virtual user disabled",
            status_code=401,
        )

    return tenant, virtual_user
