"""
Auth service for Auth0 user management.

Replaces the old register/login/refresh/logout logic.
All authentication is now handled by Auth0; this module only manages
the local user record linked via auth0_sub.
"""

from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.user import User


async def get_user_by_auth0_sub(db: AsyncSession, auth0_sub: str) -> Optional[User]:
    """Find a local user by Auth0 subject identifier."""
    result = await db.execute(select(User).where(User.auth0_sub == auth0_sub))
    return result.scalar_one_or_none()


async def get_user_by_id(db: AsyncSession, user_id: UUID) -> Optional[User]:
    """Find a local user by primary key."""
    result = await db.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def get_or_create_user_by_auth0_sub(
    db: AsyncSession,
    auth0_sub: str,
    claims: dict,
) -> User:
    """Find or create the local user record for an Auth0 identity."""
    user = await get_user_by_auth0_sub(db, auth0_sub)

    if user:
        # Do not touch `last_login_at` on every authenticated request.
        #
        # Browser chat routes include long-lived SSE/streaming endpoints.
        # Updating the same user row for each request keeps a write lock open
        # for the whole request transaction, which can serialize unrelated
        # sidebar/history requests behind the lock and make `/app` appear
        # permanently loading. We only stamp `last_login_at` when the user is
        # first created, or when a dedicated profile/login sync flow decides to
        # update it explicitly.
        return user

    user = User(
        auth0_sub=auth0_sub,
        email=claims.get("email") or claims.get(f"{_namespace}/email"),
        nickname=claims.get("nickname") or claims.get("name"),
        avatar=claims.get("picture"),
        is_active=True,
        last_login_at=datetime.now(timezone.utc),
    )

    db.add(user)
    await db.flush()
    await db.refresh(user)

    logger.info(f"New user created from Auth0: {user.id} (sub={auth0_sub})")
    return user


async def sync_user_profile(
    db: AsyncSession,
    user: User,
    email: Optional[str] = None,
    nickname: Optional[str] = None,
    avatar: Optional[str] = None,
) -> User:
    """Fill missing local profile fields from Auth0 claims."""
    changed = False

    if email and not user.email:
        user.email = email
        changed = True

    if nickname and not user.nickname:
        user.nickname = nickname
        changed = True

    if avatar and not user.avatar:
        user.avatar = avatar
        changed = True

    if changed:
        await db.flush()
        logger.info(
            f"Synced profile for user {user.id}: email={email}, nickname={nickname}, avatar={'set' if avatar else 'none'}"
        )

    return user


# Auth0 requires custom claims to use a namespace.
_namespace = "https://bio-agent.com"
