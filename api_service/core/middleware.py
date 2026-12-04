"""API middleware for request logging and external API rate limiting."""

import time
from uuid import uuid4
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from loguru import logger

from infra.database import async_session
from infra.config import settings
from api_service.core.rate_limit import check_qpm
from api_service.core.security import verify_api_key
from api_service.common.exceptions import RateLimitError


class LoggingMiddleware(BaseHTTPMiddleware):
    """Inject a `request_id` into each request and record access logs."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        start_time = time.perf_counter()
        request_id = str(uuid4())

        # Bind request_id to the logging context for the complete request path.
        with logger.contextualize(request_id=request_id):
            try:
                response = await call_next(request)
                process_time = time.perf_counter() - start_time

                # Record the access log after a successful request.
                logger.bind(
                    method=request.method,
                    path=request.url.path,
                    status_code=response.status_code,
                    client_ip=request.client.host if request.client else "unknown",
                    user_agent=request.headers.get("user-agent", "unknown"),
                    duration=round(process_time, 6),
                ).info("Request processed")

                # Return request_id so clients can correlate troubleshooting.
                response.headers["X-Request-ID"] = request_id
                return response
            except Exception as e:
                # The global handler consumes most errors; log any exception
                # that still escapes through the middleware layer.
                process_time = time.perf_counter() - start_time
                logger.bind(
                    method=request.method,
                    path=request.url.path,
                    client_ip=request.client.host if request.client else "unknown",
                    duration=round(process_time, 6),
                ).error(f"Request failed: {str(e)}")
                raise e


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach conservative browser-facing security headers."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=()",
        )
        if settings.APP_ENV == "production":
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
            )
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        return response


class RequestSizeLimitMiddleware(BaseHTTPMiddleware):
    """Reject oversized direct API requests based on Content-Length."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                length = int(content_length)
            except ValueError:
                length = 0
            max_bytes = settings.MAX_API_REQUEST_SIZE_MB * 1024 * 1024
            if length > max_bytes:
                return JSONResponse(
                    status_code=413,
                    content={
                        "code": 413,
                        "msg": (
                            "Request body too large. Use multipart object "
                            "storage upload for large files."
                        ),
                        "data": None,
                    },
                )
        return await call_next(request)


# ── Rate Limit Middleware ─────────────────────────────────────────────

# Apply rate limiting only to the external runs API, not the browser path.
_RATE_LIMIT_PATH_PREFIXES = (f"{settings.ROUTER_PREFIX}/runs", "/v1/runs")


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Enforce per-tenant QPM; RunOrchestrator manages run concurrency.

    - Resolve the tenant from X-API-Key and apply its sliding-window QPM limit.
    - Pass requests without X-API-Key to the existing Auth0 path.
    - Fail open on Redis errors, as implemented by check_qpm.
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        path = request.url.path
        api_key = request.headers.get("X-API-Key")

        if not path.startswith(_RATE_LIMIT_PATH_PREFIXES):
            return await call_next(request)
        if not api_key:
            # Routes ultimately reject missing API keys; middleware passes on.
            return await call_next(request)

        # Resolve tenant identity and rate-limit quota first.
        try:
            async with async_session() as db:
                result = await verify_api_key(db, api_key)
                if result is None:
                    # Let the route layer return the standard authentication error.
                    return await call_next(request)
                _key, tenant = result
                limit_qpm = tenant.requests_per_minute
                tenant_id = str(tenant.id)
        except Exception as e:
            logger.warning(f"[rate_limit_mw] tenant lookup failed: {e}")
            return await call_next(request)

        rl = await check_qpm(tenant_id, limit=limit_qpm, window_seconds=60)
        if not rl.allowed:
            logger.info(
                f"[rate_limit_mw] QPM exceeded tenant={tenant_id} "
                f"limit={limit_qpm} retry_after={rl.retry_after_seconds}s"
            )
            raise RateLimitError(
                message=f"QPM limit {limit_qpm} exceeded",
                retry_after=rl.retry_after_seconds,
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(limit_qpm)
        response.headers["X-RateLimit-Remaining"] = str(rl.remaining)
        return response
