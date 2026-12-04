from enum import Enum

class ErrorCode(Enum):
    """Application error-code enumeration."""

    # Success
    SUCCESS = 0

    # General errors (-1 through -99)
    UNKNOWN_ERROR = -1
    INVALID_PARAMS = -2
    RESOURCE_NOT_FOUND = -3
    PERMISSION_DENIED = -4
    OPERATION_FAILED = -5

    # Authentication errors (-100 through -199)
    AUTH_FAILED = -100              # Authentication failed
    INVALID_TOKEN = -101            # Invalid token
    TOKEN_EXPIRED = -102            # Token expired
    USER_NOT_FOUND = -103           # User does not exist
    USER_DISABLED = -104            # User is disabled
    INVALID_CREDENTIALS = -105      # Invalid username or password
    EMAIL_ALREADY_EXISTS = -106     # Email address already exists
    WEAK_PASSWORD = -107            # Password is too weak
    INVALID_EMAIL = -108            # Invalid email-address format
    REFRESH_TOKEN_INVALID = -109    # Invalid refresh token

    # Rate-limit errors (-200 through -299)
    RATE_LIMITED = -200             # Rate limit exceeded
    CONCURRENCY_LIMITED = -201      # Concurrency limit exceeded
