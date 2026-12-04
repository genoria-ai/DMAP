"""
Auth0 JWT verification with explicit local-only bypass support.

Set AUTH_ENABLED=false only with APP_ENV=development to skip JWT verification
for single-user local mode. Production settings fail closed in infra.config.
"""

import hashlib
from datetime import datetime, timezone
from typing import Optional

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from infra.config import settings
from models.api_key import ApiKey
from models.tenant import Tenant

AUTH_ENABLED = bool(settings.AUTH_ENABLED)

API_KEY_PREFIX = "bx-live-"


def _build_auth0_client():
    if not settings.AUTH0_DOMAIN or not settings.AUTH0_AUDIENCE:
        raise RuntimeError(
            "AUTH_ENABLED=true requires AUTH0_DOMAIN and AUTH0_AUDIENCE"
        )
    try:
        from auth0_api_python import ApiClient, ApiClientOptions

        return ApiClient(
            ApiClientOptions(
                domain=settings.AUTH0_DOMAIN,
                audience=settings.AUTH0_AUDIENCE,
            )
        )
    except Exception as exc:
        logger.error(f"Auth0 client initialization failed: {type(exc).__name__}")
        raise RuntimeError("Auth0 client initialization failed") from exc


_auth0_client = _build_auth0_client() if AUTH_ENABLED else None


async def verify_access_token(token: str) -> dict:
    if not AUTH_ENABLED:
        return {"sub": "dev-user", "aud": "dev", "iss": "dev"}
    if _auth0_client is None:
        raise RuntimeError("Auth0 client is not initialized")
    return await _auth0_client.verify_access_token(access_token=token)


async def verify_api_key(
    db: AsyncSession, plain_key: str
) -> Optional[tuple[ApiKey, Tenant]]:
    """
    Validate an API key and return (api_key_row, tenant), or None.

    Validation steps:
    1. Require the "bx-live-" prefix.
    2. Locate candidates by key_prefix, then compare SHA-256 hashes in constant
       time to prevent timing attacks.
    3. Filter on is_active, is_deleted, and expires_at.
    4. Update last_used_at on a best-effort basis after a match.
    """
    if not plain_key or not plain_key.startswith(API_KEY_PREFIX):
        return None

    key_prefix = plain_key[:16]
    key_hash = hashlib.sha256(plain_key.encode()).hexdigest()

    stmt = select(ApiKey).where(
        ApiKey.key_prefix == key_prefix,
        ApiKey.is_active == True,  # noqa: E712
        ApiKey.is_deleted == False,  # noqa: E712
    )
    result = await db.execute(stmt)
    candidates = result.scalars().all()

    import hmac
    now = datetime.now(timezone.utc)
    matched: Optional[ApiKey] = None
    for row in candidates:
        if not hmac.compare_digest(row.key_hash, key_hash):
            continue
        if row.expires_at is not None and row.expires_at < now:
            continue
        matched = row
        break

    if matched is None:
        return None

    stmt_t = select(Tenant).where(
        Tenant.id == matched.tenant_id,
        Tenant.is_active == True,  # noqa: E712
        Tenant.is_deleted == False,  # noqa: E712
    )
    tenant = (await db.execute(stmt_t)).scalars().first()
    if tenant is None:
        return None

    try:
        matched.last_used_at = now
        await db.commit()
    except Exception as e:
        logger.warning(f"[verify_api_key] last_used_at update failed: {e}")
        await db.rollback()

    return matched, tenant
