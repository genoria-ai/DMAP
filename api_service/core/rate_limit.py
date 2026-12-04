"""Redis sliding-window rate limits.

Two limits are supported: per-tenant requests per minute over a 60-second
window, and concurrent active runs managed through orchestrator
acquire/release calls. Redis Lua scripts preserve atomicity. Request windows
use a timestamped ZSET; concurrency uses expiring per-run SET slots. Tenant
quotas are read from the database without a v1 cache.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

from loguru import logger

from infra.redis import global_redis
from infra.run_concurrency import (
    acquire_concurrent_run,
    current_concurrent_run,
    release_concurrent_run,
)


# -- Lua: sliding-window QPM --
# KEYS[1] = zset key
# ARGV[1] = now_ms, current timestamp in milliseconds
# ARGV[2] = window_ms, window size
# ARGV[3] = limit, maximum requests in the window
# ARGV[4] = member, unique request token
# Returns: (allowed, remaining, retry_after_ms)
_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
if count >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_after = window
    if oldest and #oldest >= 2 then
        retry_after = (tonumber(oldest[2]) + window) - now
        if retry_after < 0 then retry_after = 0 end
    end
    return {0, 0, retry_after}
end

redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, window + 1000)
return {1, limit - count - 1, 0}
"""


@dataclass
class RateLimitResult:
    allowed: bool
    remaining: int
    retry_after_seconds: int


def _qpm_key(tenant_id: str) -> str:
    return f"ratelimit:qpm:{tenant_id}"


async def check_qpm(
    tenant_id: str, limit: int, window_seconds: int = 60
) -> RateLimitResult:
    """
    Check and record one request. Increment the count when allowed; otherwise
    return allowed=False.
    """
    if limit <= 0:
        return RateLimitResult(allowed=True, remaining=0, retry_after_seconds=0)

    now_ms = int(time.time() * 1000)
    window_ms = window_seconds * 1000
    member = f"{now_ms}:{uuid.uuid4().hex[:8]}"

    try:
        result = await global_redis.eval(
            _SLIDING_WINDOW_LUA,
            1,
            _qpm_key(tenant_id),
            str(now_ms),
            str(window_ms),
            str(limit),
            member,
        )
    except Exception as e:
        # Fail open so a Redis outage does not take down the entire gateway.
        logger.warning(f"[rate_limit] QPM check failed, fail-open: {e}")
        return RateLimitResult(allowed=True, remaining=limit, retry_after_seconds=0)

    allowed = bool(result[0])
    remaining = int(result[1])
    retry_after_ms = int(result[2])
    retry_after = max(1, (retry_after_ms + 999) // 1000)  # ceil to seconds
    return RateLimitResult(
        allowed=allowed, remaining=remaining, retry_after_seconds=retry_after
    )
