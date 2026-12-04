from typing import Optional

from fastapi import Request
from fastapi.responses import JSONResponse
from .error_codes import ErrorCode

class ResponseError(Exception):
    """
    Custom API response exception.
    """
    def __init__(
        self,
        error_code: int = ErrorCode.UNKNOWN_ERROR.value,
        message: str = None,
        status_code: int = 200,
    ):
        self.status_code = status_code
        self.error_code = error_code
        # Prefer an explicitly supplied message; otherwise use the default.
        self.message = message if message is not None else "Operation failed"

async def exception_handler(request: Request, exc: ResponseError): # noqa:  # pylint: disable=unused-argument
    """
    Handle custom API response exceptions.
    """
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": exc.error_code, "msg": exc.message, "data": None},
    )


class RateLimitError(ResponseError):
    """
    HTTP 429 rate-limit error with a Retry-After delay in seconds.
    """

    def __init__(
        self,
        message: str = "Rate limit exceeded",
        retry_after: int = 60,
        error_code: int = ErrorCode.RATE_LIMITED.value,
    ):
        super().__init__(
            error_code=error_code, message=message, status_code=429
        )
        self.retry_after = retry_after


async def rate_limit_exception_handler(request: Request, exc: RateLimitError):
    """Handle RateLimitError and include the Retry-After response header."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": exc.error_code, "msg": exc.message, "data": None},
        headers={"Retry-After": str(exc.retry_after)},
    )
