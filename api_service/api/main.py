"""Assemble the FastAPI application's top-level routes.

This module collects feature routers and exposes a lightweight health check.
Import order matters for `message` because its import side effect registers
subroutes on `session.router`.
"""

import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from loguru import logger

from api_service.common.response import success
from api_service.api.routes import session
from api_service.api.routes import files
from api_service.api.routes import artifacts
from api_service.api.routes import auth
from api_service.api.routes import scripts
from api_service.api.routes import runs
from api_service.api.routes import policies
from api_service.api.routes import document_parse
from api_service.api.routes import api_docs
from api_service.api.routes import automation_confirmation
from infra.database import check_db_health
from infra.redis import check_redis_health
from infra.r2_client import check_r2_health
from infra.release_fingerprint import (
    ReleaseFingerprintError,
    load_release_fingerprint,
    public_release_fingerprint,
)

# Import for the side effect that attaches `message` subroutes to `session.router`.
import api_service.api.routes.message  # noqa: F401

api_router = APIRouter()

_NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


@api_router.get("/release-fingerprint", tags=["health"])
async def release_fingerprint():
    """Expose the exact non-secret release identity baked into this API image."""

    try:
        payload = public_release_fingerprint(load_release_fingerprint())
    except ReleaseFingerprintError:
        return JSONResponse(
            status_code=503,
            headers=_NO_CACHE_HEADERS,
            content={
                "schema_version": "aio_dna_release_fingerprint_unavailable.v1",
                "status": "unavailable",
            },
        )
    return JSONResponse(content=payload, headers=_NO_CACHE_HEADERS)


@api_router.get("/health", tags=["health"])
async def health_check():
    """Return health status for the API process and critical dependencies.

    Returns:
        A success response when the API, database, Redis, and object storage
        are all reachable. If any dependency is degraded, returns HTTP 503 so
        probes and load balancers can mark the instance unhealthy.
    """
    logger.debug("API health check")
    db_ok, redis_ok, storage_ok = await asyncio.gather(
        check_db_health(),
        check_redis_health(),
        check_r2_health(),
    )
    deps = {"db": db_ok, "redis": redis_ok, "storage": storage_ok}
    all_ok = all(deps.values())
    if all_ok:
        return success(data={"status": "ok", "dependencies": deps})
    return JSONResponse(
        status_code=503,
        content={
            "code": 503,
            "msg": "dependency degraded",
            "data": {"status": "unhealthy", "dependencies": deps},
        },
    )


# Register feature routers.
api_router.include_router(session.router)
api_router.include_router(files.router)
api_router.include_router(artifacts.router)
api_router.include_router(auth.router)
api_router.include_router(scripts.router)
api_router.include_router(runs.router)
api_router.include_router(policies.router)
api_router.include_router(document_parse.router)
api_router.include_router(api_docs.router)
api_router.include_router(automation_confirmation.router)
