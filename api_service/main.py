"""FastAPI application entry point for the API service process.

The process remains stateless and does not initialize LangGraph or Agent
Worker components.
"""

import sys
from pathlib import Path

from loguru import logger
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

# Keep project-root imports working when launched as a script.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from infra.config import settings
from api_service.core.log import setup_logging
from api_service.api.main import api_router
from api_service.common.exceptions import (
    ResponseError,
    RateLimitError,
    exception_handler,
    rate_limit_exception_handler,
)
from api_service.core.middleware import (
    LoggingMiddleware,
    RateLimitMiddleware,
    RequestSizeLimitMiddleware,
    SecurityHeadersMiddleware,
)
import models  # Ensure models are registered with SQLAlchemy

setup_logging()


def is_dev() -> bool:
    import os

    return os.getenv("APP_ENV", "development") == "development"


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _cors_origins() -> list[str]:
    dev_origins = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:4173",
    ]
    configured = _split_csv(settings.PUBLIC_WEB_ORIGINS)
    if is_dev():
        return [*dev_origins, *configured]
    if "*" in configured:
        logger.warning("Ignoring wildcard PUBLIC_WEB_ORIGINS in production")
        configured = [origin for origin in configured if origin != "*"]
    return configured


def _trusted_hosts() -> list[str]:
    hosts = _split_csv(settings.TRUSTED_HOSTS)
    if is_dev():
        return hosts
    if "*" in hosts:
        logger.warning("Ignoring wildcard TRUSTED_HOSTS in production")
        hosts = [host for host in hosts if host != "*"]
    return hosts


async def lifespan(_: FastAPI):
    """Keep the API lifespan hook lightweight without initializing the Agent."""
    logger.info("API Service starting up...")
    yield
    logger.info("API Service shutting down...")


app = FastAPI(
    title="Bio Agent API",
    version="2.0.0",
    lifespan=lifespan,
    openapi_url=None if not is_dev() else f"{settings.ROUTER_PREFIX}/openapi.json",
    docs_url=None if not is_dev() else f"{settings.ROUTER_PREFIX}/docs",
    redoc_url=None if not is_dev() else f"{settings.ROUTER_PREFIX}/redoc",
)

trusted_hosts = _trusted_hosts()
if trusted_hosts:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_hosts)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestSizeLimitMiddleware)
app.add_middleware(LoggingMiddleware)
app.add_middleware(RateLimitMiddleware)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception(
        f"Unhandled exception: {type(exc).__name__} | "
        f"Path: {request.url.path} | "
        f"Method: {request.method}"
    )
    return JSONResponse(
        status_code=500,
        content={
            "code": -1,
            "msg": "Internal server error",
            "data": None,
        },
    )


app.include_router(api_router, prefix=settings.ROUTER_PREFIX)
# Register the more specific RateLimitError before ResponseError.
app.add_exception_handler(RateLimitError, rate_limit_exception_handler)
app.add_exception_handler(ResponseError, exception_handler)
